"""Lossless Git-native raw trace archival (shadow GIT_INDEX_FILE) and `git bundle` export."""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from forge.config import write_json_utf8_lf, write_text_utf8_lf
from forge.graphs.otel import (
    DiagnosticCaseIndex,
    OtelGenAiSpan,
    build_diagnostic_case_index,
)
from forge.graphs.proc import run_managed_process
from forge.graphs.store import RunStateStore


class TraceCommitResult(BaseModel):
    """Result of committing a run trace into `refs/harness/runs/<run_id>` via shadow index."""

    run_id: str
    git_ref: str
    commit_sha: str
    tree_sha: str
    files_archived: list[str] = Field(default_factory=list)


class TraceBundleResult(BaseModel):
    """Result of creating and verifying a self-contained `git bundle` archive."""

    run_id: str
    git_ref: str
    bundle_path: str
    verified: bool
    size_bytes: int


def _run_git_env(
    repo_path: Path,
    args: Sequence[str],
    *,
    env: dict[str, str] | None = None,
    input_bytes: bytes | None = None,
    timeout: float = 30.0,
) -> str:
    res = run_managed_process(
        ["git", "-c", "core.fsmonitor=false", *args],
        cwd=repo_path,
        env=env,
        input_bytes=input_bytes,
        timeout=timeout,
    )
    if res.timed_out or res.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed ({res.returncode}): "
            f"{res.stderr.strip() or res.stdout.strip()}"
        )
    return res.stdout.strip()


def commit_run_trace_to_git(
    repo_path: Path,
    run_dir: Path,
    run_id: str,
    *,
    spans: Sequence[OtelGenAiSpan] | None = None,
    events: Sequence[dict[str, Any]] | None = None,
    diagnostic_index: DiagnosticCaseIndex | None = None,
    git_namespace: str = "refs/harness/runs",
) -> TraceCommitResult:
    """Archive run traces into `refs/harness/runs/<run_id>` via private `GIT_INDEX_FILE`.

    Guarantees zero mutations to the repository working tree or regular `.git/index`.
    """
    resolved_repo = repo_path.expanduser().resolve()
    resolved_run = run_dir.expanduser().resolve()
    resolved_run.mkdir(parents=True, exist_ok=True)

    spans_path = resolved_run / "spans.jsonl"
    spans_lines = [
        json.dumps(s.model_dump(mode="json"), ensure_ascii=False) for s in (spans or ())
    ]
    write_text_utf8_lf(spans_path, ("\n".join(spans_lines) + "\n") if spans_lines else "")

    events_path = resolved_run / "events.jsonl"
    events_lines = [json.dumps(ev, ensure_ascii=False) for ev in (events or ())]
    write_text_utf8_lf(events_path, ("\n".join(events_lines) + "\n") if events_lines else "")

    if diagnostic_index is not None:
        write_json_utf8_lf(
            resolved_run / "diagnostic_index.json",
            diagnostic_index.model_dump(mode="json"),
        )

    files_to_archive: list[tuple[str, Path]] = []
    for fixed_name in ("state.json", "spans.jsonl", "events.jsonl", "diagnostic_index.json"):
        cand = resolved_run / fixed_name
        if cand.is_file():
            files_to_archive.append((fixed_name, cand))
    for sub in ("blobs", "manifests"):
        sub_dir = resolved_run / sub
        if sub_dir.is_dir():
            for fpath in sorted(sub_dir.rglob("*")):
                if fpath.is_file() and not fpath.name.startswith("."):
                    rel = fpath.relative_to(resolved_run).as_posix()
                    files_to_archive.append((rel, fpath))

    shadow_index = resolved_run / f".shadow-index-{uuid.uuid4().hex[:8]}"
    git_env = {"GIT_INDEX_FILE": str(shadow_index)}
    try:
        if shadow_index.exists():
            shadow_index.unlink()
        archived_rels: list[str] = []
        for rel, fpath in files_to_archive:
            blob_oid = _run_git_env(
                resolved_repo,
                ["hash-object", "-w", "--stdin"],
                env=git_env,
                input_bytes=fpath.read_bytes(),
            )
            _run_git_env(
                resolved_repo,
                ["update-index", "--add", "--cacheinfo", f"100644,{blob_oid},{rel}"],
                env=git_env,
            )
            archived_rels.append(rel)

        tree_sha = _run_git_env(resolved_repo, ["write-tree"], env=git_env)
        commit_sha = _run_git_env(
            resolved_repo,
            [
                "-c",
                "user.name=agent-forge",
                "-c",
                "user.email=agent-forge@local",
                "commit-tree",
                tree_sha,
                "-m",
                f"forge(trace): {run_id}",
            ],
            env=git_env,
        )
        git_ref = f"{git_namespace.rstrip('/')}/{run_id}"
        _run_git_env(resolved_repo, ["update-ref", git_ref, commit_sha], env=git_env)
    finally:
        if shadow_index.exists():
            shadow_index.unlink(missing_ok=True)

    return TraceCommitResult(
        run_id=run_id,
        git_ref=git_ref,
        commit_sha=commit_sha,
        tree_sha=tree_sha,
        files_archived=archived_rels,
    )


def export_run_trace_bundle(
    repo_path: Path,
    store: RunStateStore,
    *,
    spans: Sequence[OtelGenAiSpan] | None = None,
    events: Sequence[dict[str, Any]] | None = None,
    git_namespace: str = "refs/harness/runs",
) -> TraceBundleResult:
    """Commit run traces to `refs/harness/runs/<run_id>` and export a verified `.bundle`."""
    resolved_repo = repo_path.expanduser().resolve()
    store.export_state_json()
    diag = build_diagnostic_case_index(store, spans=spans)
    commit_res = commit_run_trace_to_git(
        resolved_repo,
        store.run_dir,
        store.run_id,
        spans=spans,
        events=events,
        diagnostic_index=diag,
        git_namespace=git_namespace,
    )

    bundle_path = (store.run_dir / f"run-{store.run_id}.bundle").resolve()
    tmp_bundle = store.run_dir / f".run-{store.run_id}.tmp-{uuid.uuid4().hex[:8]}.bundle"
    try:
        _run_git_env(
            resolved_repo,
            ["bundle", "create", str(tmp_bundle), commit_res.git_ref],
            timeout=60.0,
        )
        _run_git_env(
            resolved_repo,
            ["bundle", "verify", str(tmp_bundle)],
            timeout=30.0,
        )
        os.replace(tmp_bundle, bundle_path)
    except Exception:
        if tmp_bundle.exists():
            tmp_bundle.unlink(missing_ok=True)
        raise

    store.update_rollback_metadata(trace_bundle_ref=str(bundle_path))
    store.export_state_json()
    return TraceBundleResult(
        run_id=store.run_id,
        git_ref=commit_res.git_ref,
        bundle_path=str(bundle_path),
        verified=True,
        size_bytes=bundle_path.stat().st_size,
    )
