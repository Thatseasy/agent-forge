"""100% Python-stdlib fail-closed cross-harness hook adapter (`PreToolUse`/`PostToolUse`/`Stop`)."""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import sys
import uuid
from pathlib import Path
from typing import Any

_SHELL_TOOLS = frozenset(
    {"run_command", "execute_command", "bash", "powershell", "sh", "terminal", "shell"}
)
_READ_TOOLS = frozenset({"view_file", "read_file", "view_file_outline", "view_code_item"})
_WRITE_TOOLS = frozenset(
    {
        "write_to_file",
        "write_file",
        "edit_file",
        "edit",
        "replace_file_content",
        "multi_replace_file_content",
        "apply_patch",
    }
)
_MESSAGE_TOOLS = frozenset({"send_message"})

_IRREVERSIBLE_CMD_RE = re.compile(
    r"(?i)(?:"
    r"\bgit\s+push\b"
    r"|\brm\s+-[a-z]*r[a-z]*f\b|\brm\s+-[a-z]*f[a-z]*r\b"
    r"|\bremove-item\b[\s\S]*-recurse[\s\S]*-force"
    r"|\bterraform\s+destroy\b"
    r"|\b(?:drop\s+(?:table|database)|truncate\s+table)\b"
    r"|\bkubectl\s+delete\b"
    r")"
)

_SECRET_SCRUB_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"sk-proj-[A-Za-z0-9_-]{16,}"), "[REDACTED_OPENAI_KEY]"),
    (re.compile(r"sk-[A-Za-z0-9_-]{20,}"), "[REDACTED_API_KEY]"),
    (re.compile(r"pplx-[A-Za-z0-9_-]{16,}"), "[REDACTED_PPLX_KEY]"),
    (re.compile(r"AIza[0-9A-Za-z_-]{20,}"), "[REDACTED_GOOGLE_KEY]"),
    (re.compile(r"gh[pous]_[A-Za-z0-9]{20,}"), "[REDACTED_GITHUB_TOKEN]"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "[REDACTED_AWS_KEY]"),
    (
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
        "[REDACTED_PRIVATE_KEY]",
    ),
)


def normalize_tool_name(name: str) -> str:
    """Normalize Antigravity/Claude/Codex tool names into canonical tool families."""
    low = (name or "").strip().lower()
    if low in _SHELL_TOOLS:
        return "shell"
    if low in _READ_TOOLS:
        return "read"
    if low in _WRITE_TOOLS:
        return "write"
    if low in _MESSAGE_TOOLS:
        return "message"
    if low.startswith("mcp_"):
        return "mcp"
    return low


def _extract_tool_target(tool_call: dict[str, Any]) -> str:
    args = tool_call.get("args")
    if not isinstance(args, dict):
        args = tool_call.get("arguments")
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except json.JSONDecodeError:
            return args
    if not isinstance(args, dict):
        return ""
    for key in (
        "TargetFile",
        "AbsolutePath",
        "Path",
        "path",
        "file_path",
        "filePath",
        "CommandLine",
        "command",
        "cmd",
    ):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _resolve_repo_root(manifest: dict[str, Any]) -> Path:
    raw_root = str(manifest.get("worktree_path") or manifest.get("repo_root") or "").strip()
    if raw_root:
        return Path(raw_root).expanduser().resolve()
    return Path.cwd().resolve()


def _safe_home_dir() -> Path | None:
    try:
        return Path.home().resolve()
    except (RuntimeError, OSError):
        raw_home = os.environ.get("USERPROFILE") or os.environ.get("HOME") or ""
        return Path(raw_home).resolve() if raw_home.strip() else None


def _normalize_path_for_match(raw_target: str, repo_root: Path) -> str:
    cleaned = (raw_target or "").strip().replace("\\", "/")
    if not cleaned:
        return ""
    try:
        candidate = Path(raw_target).expanduser() if "~" in raw_target else Path(raw_target)
        if candidate.is_absolute():
            resolved = candidate.resolve()
            if resolved.is_relative_to(repo_root):
                return resolved.relative_to(repo_root).as_posix()
            return resolved.as_posix()
        resolved = (repo_root / candidate).resolve()
        if resolved.is_relative_to(repo_root):
            return resolved.relative_to(repo_root).as_posix()
        return resolved.as_posix()
    except (RuntimeError, OSError):
        return os.path.normpath(cleaned).replace("\\", "/").lstrip("./")


def _is_protected_system_path(raw_target: str, repo_root: Path) -> str | None:
    """Return protected zone label if `raw_target` targets `.git/**` or `~/.gemini/**`."""
    if not raw_target:
        return None
    norm_rel = _normalize_path_for_match(raw_target, repo_root)
    parts = [p.lower() for p in Path(norm_rel).parts]
    if ".git" in parts:
        return ".git/**"
    if ".gemini" in parts:
        return "~/.gemini/**"
    try:
        home_dir = _safe_home_dir()
        if home_dir is not None:
            resolved = Path(raw_target).expanduser()
            if not resolved.is_absolute():
                resolved = (repo_root / resolved).resolve()
            else:
                resolved = resolved.resolve()
            gemini_dir = (home_dir / ".gemini").resolve()
            if resolved == gemini_dir or resolved.is_relative_to(gemini_dir):
                return "~/.gemini/**"
    except (RuntimeError, OSError):
        pass
    return None


def _matches_owned_paths(rel_path: str, patterns: list[str]) -> bool:
    if not rel_path:
        return False
    norm = rel_path.replace("\\", "/").lstrip("./")
    for pat in patterns:
        p = pat.strip().replace("\\", "/").lstrip("./").rstrip("/")
        if not p:
            continue
        if p.endswith("/**"):
            prefix = p[:-3]
            if norm == prefix or norm.startswith(prefix + "/"):
                return True
        if fnmatch.fnmatch(norm, p):
            return True
    return False


def _tool_is_allowed(raw_tool: str, allowed_tools: list[str]) -> bool:
    if not allowed_tools:
        return True
    raw_low = (raw_tool or "").strip().lower()
    canon = normalize_tool_name(raw_low)
    for entry in allowed_tools:
        cand = str(entry).strip().lower()
        if not cand:
            continue
        if cand == "*" or cand == raw_low or normalize_tool_name(cand) == canon:
            return True
    return False


def _read_stdin_payload() -> dict[str, Any]:
    raw_bytes = sys.stdin.buffer.read()
    raw_text = raw_bytes.decode("utf-8-sig")
    if not raw_text.strip():
        env_path = os.environ.get("FORGE_HOOK_PAYLOAD_PATH", "").strip()
        if env_path:
            raw_text = Path(env_path).read_text(encoding="utf-8-sig")
        else:
            raise ValueError("Empty hook stdin payload.")
    parsed = json.loads(raw_text)
    if not isinstance(parsed, dict):
        raise ValueError("Hook payload must be a JSON object.")
    payload_ref = parsed.get("payload_path")
    if isinstance(payload_ref, str) and payload_ref.strip():
        loaded = json.loads(Path(payload_ref.strip()).read_text(encoding="utf-8-sig"))
        if not isinstance(loaded, dict):
            raise ValueError("Referenced payload_path must contain a JSON object.")
        return loaded
    return parsed


def _load_active_manifest() -> dict[str, Any] | None:
    manifest_env = os.environ.get("FORGE_ACTIVE_NODE_MANIFEST", "").strip()
    if not manifest_env:
        return None
    mpath = Path(manifest_env).expanduser()
    if not mpath.is_file():
        raise FileNotFoundError(f"FORGE_ACTIVE_NODE_MANIFEST missing: {mpath}")
    data = json.loads(mpath.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("Active node manifest must be a JSON object.")
    return data


def _scrub_secrets(text: str) -> tuple[str, bool]:
    scrubbed = text
    changed = False
    for pat, repl in _SECRET_SCRUB_PATTERNS:
        new_text, count = pat.subn(repl, scrubbed)
        if count:
            scrubbed = new_text
            changed = True
    return scrubbed, changed


def _spill_blob_stdlib(raw_bytes: bytes, sha256: str, run_id: str) -> str:
    env_home = os.environ.get("AGENT_FORGE_HOME", "").strip()
    if env_home:
        home = Path(env_home).expanduser().resolve()
    else:
        base_home = _safe_home_dir() or Path(os.environ.get("TEMP", ".")).resolve()
        home = base_home / ".agent-forge"
    safe_run = re.sub(r"[^A-Za-z0-9._-]", "_", run_id or "_blobs") or "_blobs"
    blobs_dir = home / "runs" / safe_run / "blobs"
    blobs_dir.mkdir(parents=True, exist_ok=True)
    target = blobs_dir / f"{sha256}.blob"
    if not target.is_file():
        tmp = blobs_dir / f".{sha256}.tmp-{uuid.uuid4().hex[:8]}"
        try:
            with open(tmp, "wb") as fh:
                fh.write(raw_bytes)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, target)
        except Exception:
            if tmp.exists():
                tmp.unlink(missing_ok=True)
            raise
    return f"blob://{sha256}"


def _fit_stdlib(
    raw_text: str,
    *,
    char_limit_first: int,
    line_limit_after: int,
    run_id: str,
) -> tuple[str, bool]:
    raw_bytes = raw_text.encode("utf-8", errors="replace")
    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    original_bytes = len(raw_bytes)
    original_lines = len(raw_text.splitlines()) if raw_text else 0

    text = raw_text
    omitted_chars = 0
    if len(text) > char_limit_first:
        omitted_chars = len(text) - char_limit_first
        head_len = max(1, int(char_limit_first * 0.4))
        tail_len = max(1, char_limit_first - head_len)
        text = f"{text[:head_len]}\n... [chars omitted: {omitted_chars}] ...\n{text[-tail_len:]}"

    lines = text.splitlines()
    omitted_lines = 0
    if len(lines) > line_limit_after:
        omitted_lines = len(lines) - line_limit_after
        head_cnt = max(1, int(line_limit_after * 0.4))
        tail_cnt = max(1, line_limit_after - head_cnt)
        text = "\n".join(
            [*lines[:head_cnt], f"... [lines omitted: {omitted_lines}] ...", *lines[-tail_cnt:]]
        )

    if omitted_chars == 0 and omitted_lines == 0:
        return raw_text, False

    blob_uri = _spill_blob_stdlib(raw_bytes, sha256, run_id)
    marker = (
        f"\n[FORGE_OUTPUT_TRUNCATED original_bytes={original_bytes} "
        f"original_lines={original_lines} omitted_chars={omitted_chars} "
        f"omitted_lines={omitted_lines} blob_uri={blob_uri}]\n"
    )
    return f"{text}{marker}", True


def _emit_stdout(data: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(data, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _deny(harness: str, reason: str) -> int:
    if harness == "antigravity":
        _emit_stdout({"decision": "deny", "reason": reason})
        return 0
    sys.stderr.write(f"BLOCKED by agent-forge: {reason}\n")
    sys.stderr.flush()
    return 2


def _allow(harness: str, default_decision: str = "allow") -> int:
    if harness == "antigravity":
        _emit_stdout({"decision": default_decision})
    return 0


def _handle_pre_tool_use(
    payload: dict[str, Any],
    manifest: dict[str, Any] | None,
    *,
    harness: str,
    default_decision: str,
) -> int:
    if manifest is None:
        return _allow(harness, default_decision)

    raw_tc = payload.get("toolCall")
    tool_call: dict[str, Any] = raw_tc if isinstance(raw_tc, dict) else {}
    raw_tool = str(tool_call.get("name") or payload.get("tool_name") or "").strip()
    if not raw_tool:
        return _deny(harness, "Missing toolCall.name in PreToolUse payload.")

    raw_tagout = manifest.get("tagout")
    tagout: dict[str, Any] = raw_tagout if isinstance(raw_tagout, dict) else {}
    allowed_tools = tagout.get("allowed_tools")
    if isinstance(allowed_tools, list) and allowed_tools:
        if not _tool_is_allowed(raw_tool, [str(t) for t in allowed_tools]):
            redirect = str(tagout.get("late_bound_redirect") or "").strip()
            msg = f"Tool {raw_tool!r} is not in tagout.allowed_tools."
            if redirect:
                msg = f"{msg} Redirect: {redirect}"
            return _deny(harness, msg)

    canon = normalize_tool_name(raw_tool)
    target = _extract_tool_target(tool_call)
    repo_root = _resolve_repo_root(manifest)

    if canon == "write":
        protected = _is_protected_system_path(target, repo_root)
        if protected is not None:
            return _deny(harness, f"Write access to protected path {protected} is forbidden.")

        owned = manifest.get("owned_paths")
        if isinstance(owned, list) and owned:
            rel_target = _normalize_path_for_match(target, repo_root)
            if not _matches_owned_paths(rel_target, [str(p) for p in owned]):
                return _deny(
                    harness,
                    f"Write target {rel_target or target!r} is outside owned_paths {owned!r}.",
                )

    if canon == "shell" and target:
        side_effect = str(manifest.get("side_effect_class") or "PURE")
        if _IRREVERSIBLE_CMD_RE.search(target):
            expected_tok = str(manifest.get("approval_token") or "").strip()
            provided_tok = os.environ.get("FORGE_IRREVERSIBLE_APPROVAL_TOKEN", "").strip()
            if (
                side_effect != "IRREVERSIBLE_GATED"
                or not expected_tok
                or provided_tok != expected_tok
            ):
                return _deny(
                    harness,
                    f"Irreversible shell command blocked ({side_effect}): {target!r}.",
                )

    return _allow(harness, default_decision)


def _handle_post_tool_use(
    payload: dict[str, Any],
    manifest: dict[str, Any] | None,
    *,
    harness: str,
) -> int:
    _ = harness
    if manifest is None:
        _emit_stdout({})
        return 0

    raw_output = ""
    for key in ("toolResult", "result", "output", "stdout", "tool_response"):
        val = payload.get(key)
        if isinstance(val, str) and val:
            raw_output = val
            break
        if isinstance(val, dict):
            raw_output = json.dumps(val, ensure_ascii=False)
            break

    if not raw_output:
        _emit_stdout({})
        return 0

    scrubbed, was_scrubbed = _scrub_secrets(raw_output)
    raw_policy = manifest.get("tool_output_fit")
    policy: dict[str, Any] = raw_policy if isinstance(raw_policy, dict) else {}
    char_limit = int(policy.get("char_limit_first") or 8192)
    line_limit = int(policy.get("line_limit_after") or 200)
    run_id = str(manifest.get("run_id") or "_blobs")

    fitted, was_truncated = _fit_stdlib(
        scrubbed,
        char_limit_first=char_limit,
        line_limit_after=line_limit,
        run_id=run_id,
    )
    if was_scrubbed or was_truncated:
        _emit_stdout({"overwriteResult": fitted})
    else:
        _emit_stdout({})
    return 0


def _handle_stop(
    payload: dict[str, Any],
    manifest: dict[str, Any] | None,
    *,
    harness: str,
) -> int:
    fully_idle = bool(payload.get("fullyIdle", True))
    continuation_active = bool(payload.get("continuationActive", False))

    # /swarm safety: never finalize or loop when continuationActive or not fullyIdle
    if continuation_active or not fully_idle:
        if harness == "antigravity":
            _emit_stdout({"decision": "stop"})
        return 0

    if manifest is not None and manifest.get("ect_required") and not manifest.get("ect_verified"):
        reason = "Active graph node has pending ECT verification before wave finalization."
        if harness == "antigravity":
            _emit_stdout({"decision": "continue", "reason": reason})
            return 0
        sys.stderr.write(f"BLOCKED by agent-forge: {reason}\n")
        sys.stderr.flush()
        return 2

    if harness == "antigravity":
        _emit_stdout({"decision": "stop"})
    return 0


def _infer_event(payload: dict[str, Any], explicit_event: str) -> str:
    if explicit_event:
        return explicit_event
    if "fullyIdle" in payload or "continuationActive" in payload:
        return "Stop"
    for key in ("toolResult", "result", "output", "tool_response"):
        if key in payload:
            return "PostToolUse"
    return "PreToolUse"


def main(argv: list[str] | None = None) -> int:
    """Entrypoint for cross-harness fail-closed runtime hook enforcement."""
    parser = argparse.ArgumentParser(description="agent-forge stdlib runtime hook adapter")
    parser.add_argument(
        "--harness",
        choices=("antigravity", "claude", "codex"),
        default="antigravity",
    )
    parser.add_argument(
        "--event",
        choices=("", "PreToolUse", "PostToolUse", "Stop"),
        default="",
    )
    parser.add_argument(
        "--default-decision",
        choices=("allow", "ask"),
        default="allow",
    )
    args = parser.parse_args(argv)

    try:
        payload = _read_stdin_payload()
        manifest = _load_active_manifest()
        event = _infer_event(payload, args.event)
        if event == "PreToolUse":
            return _handle_pre_tool_use(
                payload,
                manifest,
                harness=args.harness,
                default_decision=args.default_decision,
            )
        if event == "PostToolUse":
            return _handle_post_tool_use(payload, manifest, harness=args.harness)
        return _handle_stop(payload, manifest, harness=args.harness)
    except Exception as exc:  # noqa: BLE001
        return _deny(args.harness, f"Fail-closed hook adapter error: {exc}")


if __name__ == "__main__":
    raise SystemExit(main())
