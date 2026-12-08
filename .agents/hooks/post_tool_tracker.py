"""PostToolUse hook: tracks sensitive reads, skill activations, QA walkthroughs, and metrics."""

from __future__ import annotations

import re
import sys
from pathlib import Path

HOOKS_DIR = Path(__file__).resolve().parent
if str(HOOKS_DIR) not in sys.path:
    sys.path.insert(0, str(HOOKS_DIR))

from _hook_lib import (  # noqa: E402
    READ_TOOLS,
    SHELL_TOOLS,
    WRITE_TOOLS,
    append_metric,
    extract_tool_target,
    get_session,
    load_all_state,
    maybe_run_graph_adapter,
    normalize_rel_path,
    read_stdin_json,
    resolve_repo_root,
    save_all_state,
    write_stdout_json,
)

SENSITIVE_FILE_RE = re.compile(
    r"(?i)(^|[\\/])(\.env(\.[a-z0-9_-]+)?|secrets\.env|.*\.pem|.*\.key|id_rsa.*|"
    r"id_ed25519.*|.*secret.*|\.npmrc|\.pypirc|\.netrc|"
    r".*(?:auth|access|api|github|oauth)[_-]?token[^\\/]*|tokens?\.json|\.ssh[\\/].*)$"
)
SENSITIVE_SHELL_READ_RE = re.compile(
    r"(?i)(?:^|[;&|]\s*|\s)(?:cat|type|get-content|gc|head|tail|more|less)\s+"
    r"(?:[^\n]*[\\/\s\"'])?(?:\.env(?:\.[a-z0-9_.-]+)?|secrets\.env|[^\s]*\.(?:pem|key)|id_rsa)"
)
RAW_PII_FILE_RE = re.compile(
    r"(?i)(?:^|[\\/])(?:raw_sales|raw_corpus|raw_transcripts|"
    r"close_export|customer_data)[^\\/]*(?:$|[\\/])"
)
SAFE_EXAMPLE_RE = re.compile(
    r"(?i)(?:^|[\\/])(?:\.env\.example|skill-rules\.json|(?:tests|sanitized)[\\/])"
)


SKILL_RESOURCE_RE = re.compile(
    r"skills/([a-z0-9_.-]+)/(SKILL\.md|(?:references|scripts|assets)/[^\s\"']+)",
    re.I,
)


def _extract_skill_resource(text: str) -> tuple[str, str, str]:
    cleaned = text.strip().replace("\\", "/")
    m = SKILL_RESOURCE_RE.search(cleaned)
    if not m:
        return "", "", ""
    skill_name = m.group(1).lower()
    rel = m.group(2)
    low = rel.lower()
    if low == "skill.md":
        kind = "skill_md"
    elif low.startswith("references/"):
        kind = "reference"
    elif low.startswith("scripts/"):
        kind = "script"
    else:
        kind = "asset"
    return skill_name, kind, rel


def _is_sensitive_target(target: str) -> bool:
    if not target or SAFE_EXAMPLE_RE.search(target):
        return False
    return bool(SENSITIVE_FILE_RE.search(target.strip()))


def _is_raw_pii_target(target: str) -> bool:
    if not target or SAFE_EXAMPLE_RE.search(target):
        return False
    return bool(RAW_PII_FILE_RE.search(target.strip()))


def main() -> None:
    payload = read_stdin_json()
    if maybe_run_graph_adapter("PostToolUse", payload):
        return
    root = resolve_repo_root()
    conversation_id = str(payload.get("conversationId") or "default")
    tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    tool_name = str(tool_call.get("name") or "").lower()
    target = extract_tool_target(tool_call)
    norm_target = normalize_rel_path(target, root)
    error = str(payload.get("error") or "")

    all_state = load_all_state(root)
    session = get_session(all_state, conversation_id)
    changed = False
    skill_loaded = ""

    # Lightweight Freehand budget & retry-streak meter
    session["tool_calls"] = int(session.get("tool_calls") or 0) + 1
    streaks = session.get("retry_streaks")
    if not isinstance(streaks, dict):
        streaks = {}
        session["retry_streaks"] = streaks
    streak_key = f"{tool_name}:{(norm_target or target)[:64]}"
    if error:
        session["error_count"] = int(session.get("error_count") or 0) + 1
        cur_streak = int(streaks.get(streak_key) or 0) + 1
        streaks[streak_key] = cur_streak
        if cur_streak > int(session.get("max_retry_streak") or 0):
            session["max_retry_streak"] = cur_streak
    elif streak_key in streaks:
        streaks.pop(streak_key, None)
    changed = True

    res_skill, res_kind, res_rel = _extract_skill_resource(norm_target or target)

    # Track sensitive and raw PII reads
    is_sensitive_call = (
        tool_name in READ_TOOLS and _is_sensitive_target(target)
    ) or (
        tool_name in SHELL_TOOLS
        and (_is_sensitive_target(target) or bool(SENSITIVE_SHELL_READ_RE.search(target)))
        and not SAFE_EXAMPLE_RE.search(target)
    )
    if is_sensitive_call:
        if not session.get("sensitive_read"):
            session["sensitive_read"] = True
            changed = True
    if tool_name in (READ_TOOLS | SHELL_TOOLS) and _is_raw_pii_target(target):
        if not session.get("pii_read"):
            session["pii_read"] = True
            changed = True

    # Track exploratory QA completion signals
    if (
        (
            tool_name in SHELL_TOOLS
            and re.search(r"(?i)(?:agent-)?forge(?:\.py)?\s+qa\b", target)
        )
        or ("forge_eval" in tool_name and '"qa"' in target.lower())
        or (
            tool_name in (WRITE_TOOLS | READ_TOOLS)
            and any(k in norm_target for k in ("qa_walkthrough", "qa_report", "qa-artifacts/"))
        )
    ) and not error:
        if not session.get("walkthrough_completed"):
            session["walkthrough_completed"] = True
            changed = True

    # Track frontend / desktop builds
    if (
        tool_name in SHELL_TOOLS
        and re.search(r"(?i)\b(?:tauri\s+build|vite\s+build|npm\s+run\s+build)\b", target)
        and not error
    ):
        if not session.get("ui_build_ran"):
            session["ui_build_ran"] = True
            changed = True

    # Track test runs
    if tool_name in SHELL_TOOLS and "pytest" in target.lower() and not error:
        if not session.get("tests_ran"):
            session["tests_ran"] = True
            changed = True

    # Clear mandatory_pending and record any SKILL.md activation
    if tool_name in READ_TOOLS and norm_target:
        pending = [str(p) for p in session.get("mandatory_pending", [])]
        remaining: list[str] = []
        for p in pending:
            norm_p = normalize_rel_path(p, root)
            if (
                norm_target == norm_p
                or norm_target.endswith("/" + norm_p)
                or norm_p.endswith("/" + norm_target)
            ):
                skill_loaded = p
                loaded = list(session.get("loaded_skills", []))
                if p not in loaded:
                    loaded.append(p)
                session["loaded_skills"] = loaded
                changed = True
            else:
                remaining.append(p)
        if skill_loaded:
            session["mandatory_pending"] = remaining
        elif Path(norm_target).name.lower() == "skill.md":
            skill_loaded = norm_target
            loaded = list(session.get("loaded_skills", []))
            if skill_loaded not in loaded:
                loaded.append(skill_loaded)
                session["loaded_skills"] = loaded
                changed = True

    if changed:
        save_all_state(root, all_state)

    append_metric(
        root,
        {
            "conversationId": conversation_id,
            "tool": tool_name,
            "target": norm_target or target,
            "skill_loaded": skill_loaded or None,
            "skill_name": res_skill or None,
            "resource_kind": res_kind or None,
            "resource_rel": res_rel or None,
            "error": error or None,
        },
    )
    write_stdout_json({})


if __name__ == "__main__":
    main()
