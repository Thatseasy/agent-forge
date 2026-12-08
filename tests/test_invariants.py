"""Deterministic architectural invariant guards for agent-forge.

Baseline counts lock current technical debt so no new unguarded calls can be added.
Sektion 2 will migrate FS calls to `forge.fs_safe` and shrink BASELINE_FS_CALLS to {}.
Sektion 4 will migrate subprocess calls to safe wrappers and shrink
BASELINE_SUBPROCESS_VIOLATIONS to {}.
"""

from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_FORGE_DIR = REPO_ROOT / "src" / "forge"

BASELINE_FS_CALLS: dict[str, int] = {}

BASELINE_SUBPROCESS_VIOLATIONS: dict[str, int] = {
    "benchmark/ablation.py": 1,
    "benchmark/adapters.py": 4,
    "benchmark/grader.py": 1,
    "benchmark/runner.py": 10,
    "discovery/radar.py": 1,
    "gate/security.py": 1,
    "gate/validator.py": 1,
    "init_wizard.py": 1,
    "plugin_pkg.py": 1,
    "qa/explorer.py": 2,
    "qa/video_audit.py": 1,
    "refine/autopatch.py": 1,
    "refine/retro.py": 1,
    "sync/cloud.py": 3,
    "units/manager.py": 1,
}

HOOK_FILES: tuple[str, ...] = (
    "_hook_lib.py",
    "post_tool_tracker.py",
    "pre_invocation_router.py",
    "pre_tool_guard.py",
    "stop_quality_nudge.py",
)


def _iter_src_forge_py() -> list[tuple[str, Path]]:
    items: list[tuple[str, Path]] = []
    for path in sorted(SRC_FORGE_DIR.rglob("*.py")):
        if "assets" in path.parts:
            continue
        items.append((path.relative_to(SRC_FORGE_DIR).as_posix(), path))
    return items


def test_no_new_unguarded_rmtree_or_copytree() -> None:
    """Prevent introducing new raw shutil.rmtree / shutil.copytree calls."""
    actual: dict[str, int] = {}
    for rel, path in _iter_src_forge_py():
        if rel == "fs_safe.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        count = 0
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "shutil"
                and node.func.attr in {"rmtree", "copytree"}
            ):
                count += 1
        if count:
            actual[rel] = count

    unexpected = sorted(set(actual) - set(BASELINE_FS_CALLS))
    assert not unexpected, f"New unguarded shutil.rmtree/copytree calls in: {unexpected}"
    for rel, count in actual.items():
        limit = BASELINE_FS_CALLS[rel]
        assert count <= limit, f"{rel} has {count} FS calls > baseline {limit}"


def test_no_new_subprocess_run_without_timeout_and_stdin() -> None:
    """Prevent introducing new subprocess.run calls without explicit timeout= and stdin=."""
    actual: dict[str, int] = {}
    for rel, path in _iter_src_forge_py():
        if rel == "fs_safe.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        count = 0
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "subprocess"
                and node.func.attr == "run"
            ):
                kws = {kw.arg for kw in node.keywords if kw.arg}
                if "timeout" not in kws or "stdin" not in kws:
                    count += 1
        if count:
            actual[rel] = count

    unexpected = sorted(set(actual) - set(BASELINE_SUBPROCESS_VIOLATIONS))
    assert not unexpected, f"New unguarded subprocess.run calls in: {unexpected}"
    for rel, count in actual.items():
        limit = BASELINE_SUBPROCESS_VIOLATIONS[rel]
        assert count <= limit, f"{rel} has {count} subprocess violations > baseline {limit}"


def test_repo_and_asset_hooks_byte_identical() -> None:
    """Ensure repo hooks and manifests match src/forge/assets/ byte-for-byte."""
    repo_hooks = REPO_ROOT / ".agents" / "hooks"
    asset_hooks = SRC_FORGE_DIR / "assets" / "hooks"
    for name in HOOK_FILES:
        repo_bytes = (repo_hooks / name).read_bytes()
        asset_bytes = (asset_hooks / name).read_bytes()
        assert repo_bytes == asset_bytes, f"Hook drift detected for {name}"
    assert (REPO_ROOT / ".agents" / "hooks.json").read_bytes() == (
        SRC_FORGE_DIR / "assets" / "hooks.json"
    ).read_bytes(), "Manifest drift detected for .agents/hooks.json"
    assert (REPO_ROOT / "hooks.json").read_bytes() == (
        SRC_FORGE_DIR / "assets" / "global_hooks.json"
    ).read_bytes(), "Manifest drift detected for hooks.json vs global_hooks.json"


def test_sprint_tracking_files_valid_utf8_lf() -> None:
    """Ensure tasks/todo.md and tasks/lessons.md exist as UTF-8 without BOM and LF."""
    for rel in ("tasks/todo.md", "tasks/lessons.md"):
        fpath = REPO_ROOT / rel
        assert fpath.is_file(), f"Missing sprint tracking file: {rel}"
        raw = fpath.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {rel}"
        assert b"\r\n" not in raw, f"CRLF found in {rel}"
        raw.decode("utf-8")
