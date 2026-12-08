"""Git worktree isolation, partial-failure recovery, and merge-tree integration manager."""

from __future__ import annotations

import os
import re
import time
from collections.abc import Sequence
from pathlib import Path

from forge.fs_safe import assert_contained, safe_rmtree, validate_single_segment
from forge.graphs.models import (
    IntegrationResult,
    MergeTreeResult,
    ReconcileResult,
    WaveNodeRecord,
    WorktreeHandle,
)
from forge.graphs.proc import ManagedProcessResult, run_managed_process
from forge.graphs.store import RunStateStore


def _parse_git_version(version_output: str) -> tuple[int, int]:
    match = re.search(r"(\d+)\.(\d+)", version_output)
    if not match:
        return (0, 0)
    return (int(match.group(1)), int(match.group(2)))


class WorktreeWaveManager:
    """Manages isolated Git worktrees, partial preservation, and merge-tree integration."""

    def __init__(self, target_repo: Path, store: RunStateStore) -> None:
        self.repo = target_repo.expanduser().resolve()
        self.store = store
        env_wt_root = os.environ.get("FORGE_WORKTREE_ROOT", "").strip()
        if env_wt_root:
            base_wt = Path(env_wt_root).expanduser().resolve()
            self.worktrees_root = (base_wt / self.store.run_id).resolve()
        else:
            self.worktrees_root = (self.store.run_dir / "worktrees").resolve()
        self.worktrees_root.mkdir(parents=True, exist_ok=True)

    def _run_git(
        self,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        timeout: int = 30,
    ) -> ManagedProcessResult:
        return run_managed_process(
            ["git", "-c", "core.fsmonitor=false", *args],
            cwd=cwd or self.repo,
            timeout=float(timeout),
        )

    def supports_relative_paths(self) -> bool:
        """Return True if installed Git supports `worktree add --relative-paths` (>= 2.48)."""
        proc = self._run_git(["--version"], timeout=10)
        if proc.returncode != 0:
            return False
        return _parse_git_version(proc.stdout) >= (2, 48)

    def _worktree_dir(self, wave_id: str, node_id: str, attempt: int) -> Path:
        safe_wave = validate_single_segment(wave_id, label="wave_id")
        safe_node = validate_single_segment(node_id, label="node_id")
        candidate = self.worktrees_root / f"{safe_wave}__{safe_node}__attempt-{attempt}"
        return assert_contained(candidate, self.worktrees_root, allow_equal=False)

    def _remove_worktree(self, wt_path: Path) -> None:
        if wt_path.exists():
            self._run_git(["worktree", "remove", "--force", str(wt_path)], timeout=30)
        if wt_path.exists():
            for delay in (0.1, 0.25, 0.5):
                try:
                    safe_rmtree(wt_path, allowed_root=self.worktrees_root, ignore_errors=False)
                    break
                except PermissionError:
                    time.sleep(delay)
            if wt_path.exists():
                safe_rmtree(wt_path, allowed_root=self.worktrees_root, ignore_errors=True)
        self._run_git(["worktree", "prune"], timeout=15)

    def create_node_worktree(
        self,
        wave_id: str,
        node_id: str,
        *,
        base_commit_sha: str | None = None,
        use_relative_paths: bool = True,
    ) -> WorktreeHandle:
        """Create an isolated detached worktree from committed `base_commit_sha`."""
        run_rec = self.store.get_run()
        node_rec = self.store.get_wave_node(node_id)
        if node_rec.wave_id != wave_id:
            raise ValueError(
                f"Node {node_id!r} belongs to wave {node_rec.wave_id!r}, not {wave_id!r}"
            )

        base_sha = base_commit_sha or run_rec.base_commit_sha
        next_attempt = node_rec.attempt + 1
        wt_path = self._worktree_dir(wave_id, node_id, next_attempt)
        if wt_path.exists():
            self._remove_worktree(wt_path)

        rel_used = bool(use_relative_paths and self.supports_relative_paths())
        cmd = ["worktree", "add", "--detach"]
        if rel_used:
            cmd.append("--relative-paths")
        cmd.extend([str(wt_path), base_sha])

        proc = self._run_git(cmd, timeout=30)
        if proc.returncode != 0:
            raise RuntimeError(
                f"git worktree add failed for {node_id}: "
                f"{proc.stderr.strip() or proc.stdout.strip()}"
            )

        idem = self.store.reserve_idempotency_key(wave_id, node_id, next_attempt)
        self.store.update_wave_node(
            node_id,
            status="RUNNING",
            attempt=next_attempt,
            idempotency_key=idem.idempotency_key,
            worktree_path=str(wt_path),
            worktree_cleaned=False,
            error_class="",
        )
        return WorktreeHandle(
            run_id=self.store.run_id,
            wave_id=wave_id,
            node_id=node_id,
            attempt=next_attempt,
            idempotency_key=idem.idempotency_key,
            worktree_path=str(wt_path),
            base_commit_sha=base_sha,
            relative_paths_used=rel_used,
        )

    def _commit_worktree_changes(self, wt_path: Path, message: str) -> str:
        """Stage and commit any dirty changes inside `wt_path` and return HEAD SHA."""
        status = self._run_git(["status", "--porcelain"], cwd=wt_path, timeout=15)
        if status.returncode != 0:
            raise RuntimeError(f"git status failed in {wt_path}: {status.stderr.strip()}")
        if status.stdout.strip():
            add_proc = self._run_git(["add", "-A"], cwd=wt_path, timeout=30)
            if add_proc.returncode != 0:
                raise RuntimeError(f"git add failed in {wt_path}: {add_proc.stderr.strip()}")
            staged_diff = self._run_git(["diff", "--cached", "--quiet"], cwd=wt_path, timeout=15)
            if staged_diff.returncode == 1:
                commit_proc = self._run_git(
                    [
                        "-c",
                        "user.name=agent-forge",
                        "-c",
                        "user.email=agent-forge@local",
                        "commit",
                        "-m",
                        message,
                    ],
                    cwd=wt_path,
                    timeout=30,
                )
                if commit_proc.returncode != 0:
                    raise RuntimeError(
                        f"git commit failed in {wt_path}: "
                        f"{commit_proc.stderr.strip() or commit_proc.stdout.strip()}"
                    )
        head_proc = self._run_git(["rev-parse", "HEAD"], cwd=wt_path, timeout=15)
        if head_proc.returncode != 0:
            raise RuntimeError(
                f"git rev-parse HEAD failed in {wt_path}: {head_proc.stderr.strip()}"
            )
        return head_proc.stdout.strip()

    def preserve_node_commit(
        self,
        wave_id: str,
        node_id: str,
        *,
        commit_message: str | None = None,
        staging_ref_pattern: str = "refs/harness/waves/{run_id}/{wave_id}/{node_id}",
    ) -> str:
        """Preserve an `ECT_VERIFIED` node's commit under `refs/harness/waves/...` and clean up."""
        node_rec = self.store.get_wave_node(node_id)
        if node_rec.status != "ECT_VERIFIED":
            raise RuntimeError(
                f"Cannot preserve commit for node {node_id!r} in status {node_rec.status!r}; "
                "must be 'ECT_VERIFIED'."
            )
        if not node_rec.worktree_path:
            raise RuntimeError(f"Node {node_id!r} has no recorded worktree_path.")
        wt_path = Path(node_rec.worktree_path)
        if not wt_path.is_dir():
            raise FileNotFoundError(f"Worktree directory missing for {node_id!r}: {wt_path}")

        msg = commit_message or (
            f"forge(wave): preserve {self.store.run_id}/{wave_id}/{node_id} "
            f"(attempt {node_rec.attempt})"
        )
        commit_sha = self._commit_worktree_changes(wt_path, msg)
        staging_ref = staging_ref_pattern.format(
            run_id=self.store.run_id,
            wave_id=wave_id,
            node_id=node_id,
        )
        ref_proc = self._run_git(["update-ref", staging_ref, commit_sha], timeout=15)
        if ref_proc.returncode != 0:
            raise RuntimeError(
                f"git update-ref failed for {staging_ref}: {ref_proc.stderr.strip()}"
            )

        if node_rec.idempotency_key:
            self.store.update_idempotency_status(node_rec.idempotency_key, "COMMITTED")

        self._remove_worktree(wt_path)
        self.store.update_wave_node(
            node_id,
            staging_ref=staging_ref,
            commit_sha=commit_sha,
            worktree_cleaned=True,
        )
        return staging_ref

    def mark_node_indeterminate_timeout(
        self,
        wave_id: str,
        node_id: str,
        *,
        error_class: str = "TIMEOUT",
    ) -> WaveNodeRecord:
        """Mark a timed-out node strictly as `INDETERMINATE_TIMEOUT` (never blind retry)."""
        node_rec = self.store.get_wave_node(node_id)
        if node_rec.wave_id != wave_id:
            raise ValueError(
                f"Node {node_id!r} belongs to wave {node_rec.wave_id!r}, not {wave_id!r}"
            )
        return self.store.update_wave_node(
            node_id,
            status="INDETERMINATE_TIMEOUT",
            error_class=error_class,
        )

    def _clear_stale_index_lock(self, target_dir: Path) -> str | None:
        proc = self._run_git(["rev-parse", "--git-path", "index.lock"], cwd=target_dir, timeout=15)
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        lock_path = Path(proc.stdout.strip())
        if not lock_path.is_absolute():
            lock_path = (target_dir / lock_path).resolve()
        if lock_path.is_file():
            lock_path.unlink(missing_ok=True)
            return str(lock_path)
        return None

    def reconcile_indeterminate_node(self, wave_id: str, node_id: str) -> ReconcileResult:
        """Reconcile stale locks, archive partial work, and compensate idempotency before retry."""
        node_rec = self.store.get_wave_node(node_id)
        if node_rec.wave_id != wave_id:
            raise ValueError(
                f"Node {node_id!r} belongs to wave {node_rec.wave_id!r}, not {wave_id!r}"
            )
        if node_rec.status != "INDETERMINATE_TIMEOUT":
            raise RuntimeError(
                f"Node {node_id!r} is {node_rec.status!r}, expected 'INDETERMINATE_TIMEOUT'."
            )

        stale_locks: list[str] = []
        abandoned_ref = ""
        wt_path = Path(node_rec.worktree_path) if node_rec.worktree_path else None

        if wt_path is not None and wt_path.is_dir():
            wt_lock = self._clear_stale_index_lock(wt_path)
            if wt_lock:
                stale_locks.append(wt_lock)
            abandoned_ref = (
                f"refs/harness/abandoned/{self.store.run_id}/{node_id}-attempt-{node_rec.attempt}"
            )
            abandoned_sha = self._commit_worktree_changes(
                wt_path,
                f"forge(abandoned): {self.store.run_id}/{wave_id}/{node_id} "
                f"attempt-{node_rec.attempt}",
            )
            upd = self._run_git(["update-ref", abandoned_ref, abandoned_sha], timeout=15)
            if upd.returncode != 0:
                raise RuntimeError(
                    f"git update-ref failed for {abandoned_ref}: {upd.stderr.strip()}"
                )
            self._remove_worktree(wt_path)

        # Also preserve any partial staging_ref into abandoned namespace without touching main
        if node_rec.staging_ref:
            check_ref = self._run_git(["rev-parse", "--verify", node_rec.staging_ref], timeout=15)
            if check_ref.returncode == 0:
                if not abandoned_ref:
                    abandoned_ref = (
                        f"refs/harness/abandoned/{self.store.run_id}/"
                        f"{node_id}-attempt-{node_rec.attempt}"
                    )
                    self._run_git(
                        ["update-ref", abandoned_ref, check_ref.stdout.strip()], timeout=15
                    )
                self._run_git(["update-ref", "-d", node_rec.staging_ref], timeout=15)

        compensated_key = ""
        if node_rec.idempotency_key:
            idem = self.store.get_idempotency_entry(node_rec.idempotency_key)
            if idem is not None and idem.status == "RELEASING":
                self.store.update_idempotency_status(idem.idempotency_key, "COMPENSATED")
                compensated_key = idem.idempotency_key

        action_summary = (
            f"reconciled attempt-{node_rec.attempt}; "
            f"locks_removed={len(stale_locks)}; abandoned_ref={abandoned_ref or 'none'}"
        )
        self.store.update_wave_node(
            node_id,
            status="PENDING",
            staging_ref="",
            commit_sha="",
            worktree_path="",
            worktree_cleaned=True,
            reconcile_action=action_summary,
        )
        return ReconcileResult(
            run_id=self.store.run_id,
            wave_id=wave_id,
            node_id=node_id,
            previous_attempt=node_rec.attempt,
            stale_locks_removed=stale_locks,
            abandoned_ref=abandoned_ref,
            idempotency_compensated=compensated_key,
            ready_for_retry=True,
        )

    def _parse_merge_tree_conflicts(self, output: str) -> list[str]:
        conflicts: list[str] = []
        for line in output.splitlines():
            if "CONFLICT" in line:
                m = re.search(r"Merge conflict in (.+)$", line)
                if m:
                    conflicts.append(m.group(1).strip())
                else:
                    conflicts.append(line.strip())
        return conflicts

    def check_merge_tree(
        self,
        base_commit_sha: str,
        staging_refs: Sequence[str],
    ) -> MergeTreeResult:
        """Run in-memory `git merge-tree --write-tree` across `staging_refs`."""
        if not staging_refs:
            tree_proc = self._run_git(["rev-parse", f"{base_commit_sha}^{{tree}}"], timeout=15)
            return MergeTreeResult(
                ok=(tree_proc.returncode == 0),
                tree_sha=tree_proc.stdout.strip() if tree_proc.returncode == 0 else "",
                detail="No staging refs to merge.",
            )

        if len(staging_refs) == 1:
            tree_proc = self._run_git(["rev-parse", f"{staging_refs[0]}^{{tree}}"], timeout=15)
            if tree_proc.returncode != 0:
                return MergeTreeResult(ok=False, detail=tree_proc.stderr.strip())
            return MergeTreeResult(ok=True, tree_sha=tree_proc.stdout.strip())

        current_commit = staging_refs[0]
        last_tree = ""
        for rhs in staging_refs[1:]:
            mt = self._run_git(
                [
                    "merge-tree",
                    "--write-tree",
                    f"--merge-base={base_commit_sha}",
                    current_commit,
                    rhs,
                ],
                timeout=30,
            )
            combined_out = (mt.stdout + "\n" + mt.stderr).strip()
            if mt.returncode != 0:
                conflicts = self._parse_merge_tree_conflicts(combined_out)
                return MergeTreeResult(
                    ok=False,
                    conflicts=conflicts,
                    detail=combined_out,
                )
            lines = [ln.strip() for ln in mt.stdout.splitlines() if ln.strip()]
            last_tree = lines[0] if lines else ""
            if not last_tree:
                return MergeTreeResult(ok=False, detail="git merge-tree returned empty tree SHA")

            if rhs != staging_refs[-1]:
                ct = self._run_git(
                    [
                        "-c",
                        "user.name=agent-forge",
                        "-c",
                        "user.email=agent-forge@local",
                        "commit-tree",
                        last_tree,
                        "-p",
                        base_commit_sha,
                        "-m",
                        "forge(merge-tree): intermediate fold",
                    ],
                    timeout=15,
                )
                if ct.returncode != 0:
                    return MergeTreeResult(ok=False, detail=ct.stderr.strip())
                current_commit = ct.stdout.strip()

        return MergeTreeResult(ok=True, tree_sha=last_tree)

    def integrate_verified_wave(
        self,
        wave_id: str,
        *,
        staging_refs: Sequence[str] | None = None,
        test_cmd: Sequence[str] | None = None,
        test_timeout_sec: int = 120,
    ) -> IntegrationResult:
        """Assemble disposable `refs/harness/integration/<run_id>` and optionally run tests."""
        run_rec = self.store.get_run()
        if staging_refs is None:
            nodes = self.store.list_wave_nodes(wave_id=wave_id)
            refs = [n.staging_ref for n in nodes if n.status == "ECT_VERIFIED" and n.staging_ref]
        else:
            refs = list(staging_refs)

        merge_res = self.check_merge_tree(run_rec.base_commit_sha, refs)
        if not merge_res.ok:
            return IntegrationResult(ok=False, merge_tree=merge_res)

        commit_proc = self._run_git(
            [
                "-c",
                "user.name=agent-forge",
                "-c",
                "user.email=agent-forge@local",
                "commit-tree",
                merge_res.tree_sha,
                "-p",
                run_rec.base_commit_sha,
                "-m",
                f"forge(integration): {self.store.run_id}/{wave_id}",
            ],
            timeout=15,
        )
        if commit_proc.returncode != 0:
            return IntegrationResult(
                ok=False,
                merge_tree=MergeTreeResult(
                    ok=False,
                    tree_sha=merge_res.tree_sha,
                    detail=commit_proc.stderr.strip(),
                ),
            )
        integration_sha = commit_proc.stdout.strip()
        integration_ref = f"refs/harness/integration/{self.store.run_id}"
        upd = self._run_git(["update-ref", integration_ref, integration_sha], timeout=15)
        if upd.returncode != 0:
            return IntegrationResult(
                ok=False,
                merge_tree=MergeTreeResult(
                    ok=False,
                    tree_sha=merge_res.tree_sha,
                    detail=upd.stderr.strip(),
                ),
            )

        if test_cmd is None:
            self.store.update_rollback_metadata(last_clean_git_ref=integration_ref)
            return IntegrationResult(
                ok=True,
                integration_ref=integration_ref,
                integration_commit_sha=integration_sha,
                merge_tree=merge_res,
            )

        wt_path = assert_contained(
            self.worktrees_root / f"integration__{validate_single_segment(wave_id)}",
            self.worktrees_root,
            allow_equal=False,
        )
        if wt_path.exists():
            self._remove_worktree(wt_path)

        add_cmd = ["worktree", "add", "--detach"]
        if self.supports_relative_paths():
            add_cmd.append("--relative-paths")
        add_cmd.extend([str(wt_path), integration_sha])
        add_proc = self._run_git(add_cmd, timeout=30)
        if add_proc.returncode != 0:
            return IntegrationResult(
                ok=False,
                integration_ref=integration_ref,
                integration_commit_sha=integration_sha,
                merge_tree=merge_res,
                test_returncode=add_proc.returncode,
                test_output=add_proc.stderr.strip() or add_proc.stdout.strip(),
            )

        try:
            test_proc = run_managed_process(
                list(test_cmd),
                cwd=wt_path,
                timeout=float(test_timeout_sec),
            )
            output = (test_proc.stdout + "\n" + test_proc.stderr).strip()
            passed = not test_proc.timed_out and test_proc.returncode == 0
            if passed:
                self.store.update_rollback_metadata(last_clean_git_ref=integration_ref)
            return IntegrationResult(
                ok=passed,
                integration_ref=integration_ref,
                integration_commit_sha=integration_sha,
                merge_tree=merge_res,
                test_returncode=test_proc.returncode,
                test_output=output,
            )
        finally:
            self._remove_worktree(wt_path)
