"""Stop hook: non-looping local doc-drift, test-run, UI-QA, and Tauri-freshness nudge."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

HOOKS_DIR = Path(__file__).resolve().parent
if str(HOOKS_DIR) not in sys.path:
    sys.path.insert(0, str(HOOKS_DIR))

from _hook_lib import (  # noqa: E402
    get_session,
    load_all_state,
    maybe_run_graph_adapter,
    read_stdin_json,
    resolve_repo_root,
    save_all_state,
    write_stdout_json,
)

UI_EXTS = frozenset({".tsx", ".jsx", ".vue", ".svelte", ".css", ".html"})
CARGO_NAME_RE = re.compile(r'(?m)^\s*name\s*=\s*"([^"]+)"')


def _changed_files(root: Path) -> list[str]:
    files: list[str] = []
    try:
        for cmd in (
            ["git", "diff", "--name-only"],
            ["git", "ls-files", "--others", "--exclude-standard"],
        ):
            proc = subprocess.run(
                cmd,
                cwd=root,
                capture_output=True,
                text=True,
                timeout=3,
                encoding="utf-8",
                errors="replace",
            )
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    cleaned = line.strip().replace("\\", "/")
                    if cleaned and cleaned not in files:
                        files.append(cleaned)
    except (OSError, subprocess.SubprocessError):
        return []
    return files


def _stale_tauri_binary(root: Path, changed_ui_paths: list[str]) -> str:
    """Fast mtime check (<10ms) comparing changed UI sources against compiled Tauri binaries."""
    if not changed_ui_paths:
        return ""
    latest_ui_mtime = 0.0
    for rel in changed_ui_paths:
        p = root / rel
        if p.is_file():
            try:
                latest_ui_mtime = max(latest_ui_mtime, p.stat().st_mtime)
            except OSError:
                continue
    if latest_ui_mtime <= 0.0:
        return ""

    for gui_root in (root, root / "gui"):
        tauri_dir = gui_root / "src-tauri"
        cargo_toml = tauri_dir / "Cargo.toml"
        if not cargo_toml.is_file():
            continue
        names: list[str] = []
        match = CARGO_NAME_RE.search(cargo_toml.read_text(encoding="utf-8", errors="ignore"))
        if match:
            names.append(match.group(1).strip())
        conf = tauri_dir / "tauri.conf.json"
        if conf.is_file():
            try:
                prod = str(json.loads(conf.read_text(encoding="utf-8")).get("productName") or "")
                if prod.strip() and prod.strip() not in names:
                    names.append(prod.strip())
            except (OSError, json.JSONDecodeError):
                pass
        bins: list[Path] = []
        for profile in ("release", "debug"):
            for name in names:
                for ext in (".exe", ""):
                    cand = tauri_dir / "target" / profile / f"{name}{ext}"
                    if cand.is_file() and cand not in bins:
                        bins.append(cand)
        if bins:
            newest_bin = max(bins, key=lambda p: p.stat().st_mtime)
            if latest_ui_mtime > newest_bin.stat().st_mtime + 2.0:
                return newest_bin.name
    return ""


def main() -> None:
    payload = read_stdin_json()
    if maybe_run_graph_adapter("Stop", payload):
        return
    root = resolve_repo_root()
    conversation_id = str(payload.get("conversationId") or "default")
    fully_idle = bool(payload.get("fullyIdle", True))
    continuation_active = bool(payload.get("continuationActive", False))
    execution_num = int(payload.get("executionNum", 0) or 0)

    if not fully_idle or continuation_active or execution_num > 0:
        write_stdout_json({"decision": "stop"})
        return

    all_state = load_all_state(root)
    session = get_session(all_state, conversation_id)
    if session.get("stop_nudged"):
        write_stdout_json({"decision": "stop"})
        return

    changed = _changed_files(root)
    src_changed = any(
        f.startswith("src/") and Path(f).suffix.lower() not in UI_EXTS for f in changed
    )
    docs_updated = any(
        f in {"AGENTS.md", "README.md", "HUMAN_HANDOFF.md"} or f.startswith(("library/", "docs/"))
        for f in changed
    )
    tests_ran = bool(session.get("tests_ran"))

    ui_changed = [f for f in changed if Path(f).suffix.lower() in UI_EXTS]
    missing_parts: list[str] = []
    if src_changed and (not tests_ran or not docs_updated):
        if not tests_ran:
            missing_parts.append("pytest noch nicht gelaufen")
        if not docs_updated:
            missing_parts.append("Doku/AGENTS.md unverändert")

    if ui_changed:
        if not session.get("walkthrough_completed"):
            missing_parts.append(
                "UI-QA noch offen (agent-forge qa --charter ui-clarity --no-video-audit)"
            )
        stale_bin = _stale_tauri_binary(root, ui_changed)
        if stale_bin:
            missing_parts.append(f"Desktop-Binary veraltet ({stale_bin}: npm run tauri build)")

    tool_calls = int(session.get("tool_calls") or 0)
    max_streak = int(session.get("max_retry_streak") or 0)
    if tool_calls >= 35 or max_streak >= 4:
        missing_parts.append(
            f"Budget/Retry-Hinweis (calls={tool_calls}, streak={max_streak}: "
            "agent-forge retro --mode session)"
        )

    if missing_parts:
        session["stop_nudged"] = True
        save_all_state(root, all_state)
        write_stdout_json(
            {
                "decision": "continue",
                "reason": (
                    "Qualitäts-Check: offene Verifikation ("
                    + ", ".join(missing_parts)
                    + "). Bitte kurz verifizieren oder Dokumentation synchron halten."
                ),
            }
        )
        return

    write_stdout_json({"decision": "stop"})


if __name__ == "__main__":
    main()
