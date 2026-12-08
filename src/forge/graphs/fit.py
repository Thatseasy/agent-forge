"""Deterministic 3-step `fit()` tool-output truncation and lossless blob-spill."""

from __future__ import annotations

import hashlib
import os
import uuid
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from forge.fs_safe import assert_contained, validate_single_segment
from forge.graphs.models import ToolOutputFitPolicy
from forge.graphs.proc import run_managed_process
from forge.paths import resolve_agent_forge_home


class FitResult(BaseModel):
    """Structured result of `fit_tool_output`."""

    text: str
    truncated: bool
    original_bytes: int
    original_lines: int
    omitted_chars: int = 0
    omitted_lines: int = 0
    sha256: str
    blob_uri: str = ""
    blob_path: str = ""
    git_blob_oid: str = ""
    spilled_to_git: bool = False


def _truncate_chars(
    text: str,
    limit: int,
    strategy: Literal["head_tail", "tail"],
) -> tuple[str, int]:
    if len(text) <= limit:
        return text, 0
    omitted = len(text) - limit
    if strategy == "tail":
        return text[-limit:], omitted
    head_len = max(1, int(limit * 0.4))
    tail_len = max(1, limit - head_len)
    marker = f"\n... [chars omitted: {omitted}] ...\n"
    return f"{text[:head_len]}{marker}{text[-tail_len:]}", omitted


def _truncate_lines(
    text: str,
    limit: int,
    strategy: Literal["head_tail", "tail"],
) -> tuple[str, int]:
    lines = text.splitlines()
    if len(lines) <= limit:
        return text, 0
    omitted = len(lines) - limit
    if strategy == "tail":
        return "\n".join(lines[-limit:]), omitted
    head_count = max(1, int(limit * 0.4))
    tail_count = max(1, limit - head_count)
    marker = f"... [lines omitted: {omitted}] ..."
    return "\n".join([*lines[:head_count], marker, *lines[-tail_count:]]), omitted


def _spill_to_git_blob(raw_bytes: bytes, repo_root: Path) -> str:
    """Store unmodified raw bytes in Git object database via `git hash-object -w --stdin`."""
    if not (repo_root / ".git").exists():
        return ""
    res = run_managed_process(
        ["git", "-c", "core.fsmonitor=false", "hash-object", "-w", "--stdin"],
        cwd=repo_root,
        input_bytes=raw_bytes,
        timeout=15,
    )
    if res.returncode != 0 or res.timed_out:
        return ""
    oid = res.stdout.strip()
    return oid if len(oid) >= 40 else ""


def _spill_to_blob_file(
    raw_bytes: bytes,
    sha256: str,
    *,
    run_id: str | None,
    home_dir: Path | None,
) -> Path:
    """Atomically persist unmodified raw bytes to `AGENT_FORGE_HOME/runs/<run_id>/blobs/`."""
    resolved_home = (home_dir or resolve_agent_forge_home()).expanduser().resolve()
    safe_run = validate_single_segment(run_id or "_blobs", label="run_id")
    runs_root = resolved_home / "runs"
    blobs_dir = assert_contained(runs_root / safe_run / "blobs", runs_root, allow_equal=False)
    blobs_dir.mkdir(parents=True, exist_ok=True)
    target = assert_contained(blobs_dir / f"{sha256}.blob", blobs_dir, allow_equal=False)
    if target.is_file():
        return target
    tmp_path = blobs_dir / f".{sha256}.tmp-{uuid.uuid4().hex[:8]}"
    try:
        with open(tmp_path, "wb") as fh:
            fh.write(raw_bytes)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return target


def fit_tool_output(
    raw_text: str,
    *,
    policy: ToolOutputFitPolicy | None = None,
    strategy: Literal["head_tail", "tail"] | None = None,
    repo_root: Path | None = None,
    run_id: str | None = None,
    home_dir: Path | None = None,
) -> FitResult:
    """Apply deterministic 3-step `fit()` truncation and lossless spill to raw tool output."""
    eff_policy = policy or ToolOutputFitPolicy()
    eff_strategy: Literal["head_tail", "tail"] = strategy or eff_policy.strategy
    raw_bytes = raw_text.encode("utf-8", errors="replace")
    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    original_bytes = len(raw_bytes)
    original_lines = len(raw_text.splitlines()) if raw_text else 0

    # Step 1: Byte/character cap FIRST (guards against pathological 2-line 10-MB payloads)
    step1_text, omitted_chars = _truncate_chars(
        raw_text,
        eff_policy.char_limit_first,
        eff_strategy,
    )

    # Step 2: Line cap SECOND
    step2_text, omitted_lines = _truncate_lines(
        step1_text,
        eff_policy.line_limit_after,
        eff_strategy,
    )

    truncated = omitted_chars > 0 or omitted_lines > 0
    if not truncated:
        return FitResult(
            text=raw_text,
            truncated=False,
            original_bytes=original_bytes,
            original_lines=original_lines,
            sha256=sha256,
        )

    # Step 3: Lossless spill (Git blob and/or filesystem blob) + machine-readable marker
    git_blob_oid = ""
    spilled_to_git = False
    blob_path_str = ""

    if eff_policy.spill_to_git_blob and repo_root is not None:
        git_blob_oid = _spill_to_git_blob(raw_bytes, repo_root.expanduser().resolve())
        spilled_to_git = bool(git_blob_oid)

    if run_id is not None or not spilled_to_git:
        blob_file = _spill_to_blob_file(
            raw_bytes,
            sha256,
            run_id=run_id,
            home_dir=home_dir,
        )
        blob_path_str = str(blob_file)

    blob_uri = f"blob://{sha256}"
    git_part = f" git_blob={git_blob_oid}" if git_blob_oid else ""
    marker = (
        f"\n[FORGE_OUTPUT_TRUNCATED original_bytes={original_bytes} "
        f"original_lines={original_lines} omitted_chars={omitted_chars} "
        f"omitted_lines={omitted_lines} blob_uri={blob_uri}{git_part}]\n"
    )
    return FitResult(
        text=f"{step2_text}{marker}",
        truncated=True,
        original_bytes=original_bytes,
        original_lines=original_lines,
        omitted_chars=omitted_chars,
        omitted_lines=omitted_lines,
        sha256=sha256,
        blob_uri=blob_uri,
        blob_path=blob_path_str,
        git_blob_oid=git_blob_oid,
        spilled_to_git=spilled_to_git,
    )
