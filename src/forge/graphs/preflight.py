"""Pre-Flight-Doctor for target Git repositories before Agent-Graph execution."""

from __future__ import annotations

import json
import platform
import subprocess
from pathlib import Path

from forge.config import write_json_utf8_lf
from forge.graphs.models import PreflightFinding, PreflightReport


def _run_git(
    repo: Path,
    args: list[str],
    *,
    timeout: int = 15,
) -> subprocess.CompletedProcess[str]:
    """Run a git command safely without executing repo `core.fsmonitor` hooks."""
    return subprocess.run(
        ["git", "-c", "core.fsmonitor=false", *args],
        cwd=repo,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _get_git_version(repo: Path) -> str:
    proc = _run_git(repo, ["--version"])
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def _detect_ref_backend(repo: Path) -> str:
    proc = _run_git(repo, ["rev-parse", "--show-ref-format"])
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip().lower()
    cfg = _run_git(repo, ["config", "--local", "--get", "extensions.refStorage"])
    if cfg.returncode == 0 and cfg.stdout.strip():
        return cfg.stdout.strip().lower()
    git_dir_proc = _run_git(repo, ["rev-parse", "--git-dir"])
    if git_dir_proc.returncode == 0:
        git_dir = Path(git_dir_proc.stdout.strip())
        if not git_dir.is_absolute():
            git_dir = (repo / git_dir).resolve()
        if (git_dir / "reftable").exists():
            return "reftable"
    return "files"


def _check_worktree_config(
    repo: Path,
    *,
    fix: bool,
    findings: list[PreflightFinding],
    fixes_applied: list[str],
) -> None:
    proc = _run_git(repo, ["config", "--local", "--get-all", "extensions.worktreeConfig"])
    values = [v.strip().lower() for v in proc.stdout.splitlines() if v.strip()]
    enabled = any(v in {"true", "1", "yes", "on"} for v in values)
    if not enabled:
        findings.append(
            PreflightFinding(
                check_id="git.worktree_config_ext",
                severity="ok",
                message="extensions.worktreeConfig is disabled.",
            )
        )
        return

    if fix:
        unset = _run_git(repo, ["config", "--local", "--unset-all", "extensions.worktreeConfig"])
        if unset.returncode == 0:
            fixes_applied.append("git config --local --unset-all extensions.worktreeConfig")
            findings.append(
                PreflightFinding(
                    check_id="git.worktree_config_ext",
                    severity="ok",
                    message="Removed extensions.worktreeConfig from local .git/config.",
                    fixed=True,
                )
            )
            return

    findings.append(
        PreflightFinding(
            check_id="git.worktree_config_ext",
            severity="error",
            message="extensions.worktreeConfig=true is enabled in .git/config.",
            remediation="Run: git config --local --unset-all extensions.worktreeConfig",
        )
    )


def _check_locking_hardening(
    repo: Path,
    *,
    fix: bool,
    findings: list[PreflightFinding],
    fixes_applied: list[str],
) -> None:
    desired: list[tuple[str, str, int | None]] = [
        ("core.lockfilePid", "true", None),
        ("core.filesRefLockTimeout", "2000", 2000),
        ("core.packedRefsTimeout", "5000", 5000),
    ]
    if platform.system() == "Windows":
        desired.append(("core.longpaths", "true", None))

    missing_or_weak: list[tuple[str, str]] = []
    for key, target_val, min_int in desired:
        proc = _run_git(repo, ["config", "--get", key])
        current = proc.stdout.strip() if proc.returncode == 0 else ""
        ok = False
        if min_int is not None:
            try:
                ok = int(current) >= min_int
            except ValueError:
                ok = False
        else:
            ok = current.lower() == target_val.lower()
        if not ok:
            missing_or_weak.append((key, target_val))

    if not missing_or_weak:
        findings.append(
            PreflightFinding(
                check_id="git.locking_hardening",
                severity="ok",
                message="Git locking and path hardening settings are configured.",
            )
        )
        return

    if fix:
        applied_all = True
        for key, target_val in missing_or_weak:
            set_proc = _run_git(repo, ["config", "--local", key, target_val])
            if set_proc.returncode == 0:
                fixes_applied.append(f"git config --local {key} {target_val}")
            else:
                applied_all = False
        if applied_all:
            findings.append(
                PreflightFinding(
                    check_id="git.locking_hardening",
                    severity="ok",
                    message="Applied recommended Git locking/path hardening settings.",
                    fixed=True,
                )
            )
            return

    remediation = "; ".join(f"git config --local {k} {v}" for k, v in missing_or_weak)
    findings.append(
        PreflightFinding(
            check_id="git.locking_hardening",
            severity="warning",
            message=(
                "Recommended Git locking/path hardening missing: "
                + ", ".join(k for k, _ in missing_or_weak)
            ),
            remediation=remediation,
        )
    )


def _check_repo_security_audit(repo: Path, findings: list[PreflightFinding]) -> None:
    """Inspect untrusted repo hooks, settings, fsmonitor, and .env without executing anything."""
    agents_hooks = repo / ".agents" / "hooks.json"
    if agents_hooks.is_file():
        findings.append(
            PreflightFinding(
                check_id="security.untrusted_agents_hooks",
                severity="warning",
                message="Untrusted .agents/hooks.json detected in target repository.",
                remediation="Review .agents/hooks.json before allowing hook execution.",
            )
        )

    claude_settings = repo / ".claude" / "settings.json"
    if claude_settings.is_file():
        findings.append(
            PreflightFinding(
                check_id="security.untrusted_claude_settings",
                severity="warning",
                message="Untrusted .claude/settings.json detected in target repository.",
                remediation="Review .claude/settings.json hooks/permissions before running.",
            )
        )

    fsmon = _run_git(repo, ["config", "--local", "--get", "core.fsmonitor"])
    fsmon_val = fsmon.stdout.strip() if fsmon.returncode == 0 else ""
    if fsmon_val and fsmon_val.lower() not in {"false", "0", "no", "off"}:
        findings.append(
            PreflightFinding(
                check_id="security.git_fsmonitor",
                severity="error",
                message=f"Untrusted local core.fsmonitor configured: {fsmon_val!r}",
                remediation="Run: git config --local --unset-all core.fsmonitor",
            )
        )

    dotenv_path = repo / ".env"
    if dotenv_path.is_file():
        findings.append(
            PreflightFinding(
                check_id="security.dotenv_present",
                severity="warning",
                message="Target repository contains a .env file; ensure secrets stay isolated.",
            )
        )


def _check_vscode_watcher_exclude(
    repo: Path,
    *,
    fix: bool,
    findings: list[PreflightFinding],
    fixes_applied: list[str],
) -> None:
    """Ensure `.vscode/settings.json` (if present) excludes `**/.git/**` from file watchers."""
    settings_path = repo / ".vscode" / "settings.json"
    if not settings_path.is_file():
        return

    try:
        data = json.loads(settings_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        findings.append(
            PreflightFinding(
                check_id="vscode.watcher_exclude_git",
                severity="warning",
                message=f".vscode/settings.json is not valid JSON ({exc}).",
                remediation='Add "files.watcherExclude": {"**/.git/**": true} manually.',
            )
        )
        return

    if not isinstance(data, dict):
        data = {}

    watcher_excl = data.get("files.watcherExclude")
    has_git_exclude = isinstance(watcher_excl, dict) and watcher_excl.get("**/.git/**") is True
    if has_git_exclude:
        findings.append(
            PreflightFinding(
                check_id="vscode.watcher_exclude_git",
                severity="ok",
                message='.vscode/settings.json excludes "**/.git/**" from file watchers.',
            )
        )
        return

    if fix:
        merged_excl = dict(watcher_excl) if isinstance(watcher_excl, dict) else {}
        merged_excl["**/.git/**"] = True
        data["files.watcherExclude"] = merged_excl
        write_json_utf8_lf(settings_path, data)
        fixes_applied.append('set .vscode/settings.json files.watcherExclude["**/.git/**"]=true')
        findings.append(
            PreflightFinding(
                check_id="vscode.watcher_exclude_git",
                severity="ok",
                message='Added "**/.git/**": true to .vscode/settings.json files.watcherExclude.',
                fixed=True,
            )
        )
        return

    findings.append(
        PreflightFinding(
            check_id="vscode.watcher_exclude_git",
            severity="warning",
            message='.vscode/settings.json is missing files.watcherExclude["**/.git/**"] = true.',
            remediation='Add "files.watcherExclude": {"**/.git/**": true} or run --fix.',
        )
    )


def run_graph_preflight(
    target_repo: Path,
    *,
    fix: bool = False,
    base_ref_mode: str = "committed_head_only",
) -> PreflightReport:
    """Inspect a target Git repository for worktree, locking, ref-backend, and security risks."""
    repo = target_repo.expanduser().resolve()
    findings: list[PreflightFinding] = []
    fixes_applied: list[str] = []

    if not repo.is_dir():
        err = f"Target repository directory does not exist: {repo}"
        return PreflightReport(
            target_repo=str(repo),
            ok=False,
            findings=[PreflightFinding(check_id="repo.exists", severity="error", message=err)],
            errors=[err],
        )

    git_check = _run_git(repo, ["rev-parse", "--git-dir"])
    if git_check.returncode != 0:
        err = f"Target directory is not a Git repository: {repo}"
        return PreflightReport(
            target_repo=str(repo),
            ok=False,
            findings=[PreflightFinding(check_id="repo.is_git", severity="error", message=err)],
            errors=[err],
        )

    git_version = _get_git_version(repo)
    ref_backend = _detect_ref_backend(repo)

    # 1. extensions.worktreeConfig
    _check_worktree_config(repo, fix=fix, findings=findings, fixes_applied=fixes_applied)

    # 2. Ref backend (files required; reftable rejected)
    if ref_backend != "files":
        findings.append(
            PreflightFinding(
                check_id="git.ref_backend",
                severity="error",
                message=f"Unsupported Git ref backend {ref_backend!r}; expected 'files'.",
                remediation="Migrate repository ref storage to 'files' backend.",
            )
        )
    else:
        findings.append(
            PreflightFinding(
                check_id="git.ref_backend",
                severity="ok",
                message="Git ref backend is 'files'.",
            )
        )

    # 3. Git locking & Windows longpaths hardening
    _check_locking_hardening(repo, fix=fix, findings=findings, fixes_applied=fixes_applied)

    # 4. Security audit of untrusted repo files & git config
    _check_repo_security_audit(repo, findings)

    # 5. VS Code / Antigravity `.git/index` watcher race guard
    _check_vscode_watcher_exclude(repo, fix=fix, findings=findings, fixes_applied=fixes_applied)

    # 6. Committed HEAD & clean main worktree check
    if base_ref_mode == "committed_head_only":
        head_proc = _run_git(repo, ["rev-parse", "--verify", "HEAD"])
        if head_proc.returncode != 0:
            findings.append(
                PreflightFinding(
                    check_id="git.committed_head",
                    severity="error",
                    message="Repository has no committed HEAD (committed_head_only mode).",
                    remediation="Create an initial commit on main before starting a graph run.",
                )
            )
        else:
            status_proc = _run_git(repo, ["status", "--porcelain"])
            dirty = [ln for ln in status_proc.stdout.splitlines() if ln.strip()]
            if dirty:
                findings.append(
                    PreflightFinding(
                        check_id="git.uncommitted_changes",
                        severity="error",
                        message=(
                            f"Main worktree has {len(dirty)} uncommitted change(s) "
                            "(committed_head_only)."
                        ),
                        remediation="Commit or stash working tree changes before launching waves.",
                    )
                )
            else:
                findings.append(
                    PreflightFinding(
                        check_id="git.uncommitted_changes",
                        severity="ok",
                        message="Main worktree is clean at committed HEAD.",
                    )
                )

    errors = [f.message for f in findings if f.severity == "error"]
    warnings = [f.message for f in findings if f.severity == "warning"]
    return PreflightReport(
        target_repo=str(repo),
        ok=(not errors),
        git_version=git_version,
        ref_backend=ref_backend,
        findings=findings,
        errors=errors,
        warnings=warnings,
        fixes_applied=fixes_applied,
    )
