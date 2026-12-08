"""Closed Gated Auto-Patch Loop with Self-Rewrite Guardrail (arXiv:2612.06167)."""

from __future__ import annotations

import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from forge.config import ForgeConfig, write_text_utf8_lf
from forge.gate.pipeline import GatePipeline
from forge.gate.validator import parse_frontmatter
from forge.sync.lockfile import LockfileManager

PROTECTED_PATH_PREFIXES = (
    "src/forge/hooks_global/",
    "src/forge/assets/hooks/",
    "src/forge/assets/global_hooks.json",
    "src/forge/assets/hooks.json",
    "src/forge/gate/",
    "src/forge/refine/autopatch.py",
    "src/forge/sanitize/",
    "src/forge/fs_safe.py",
    "evals/held-out/",
    ".agents/hooks/",
    ".agents/hooks.json",
    "hooks.json",
    "skills-lock.json",
    "units-lock.json",
)


class AutoPatchResult(BaseModel):
    """Outcome of applying a backlog nudge through Gate + Held-Out verification."""

    nudge_id: str
    target_path: str
    status: Literal["applied", "rolled_back", "blocked_protected_target", "dry_run"]
    gate_status: str = ""
    held_out_passed: bool | None = None
    snapshot_path: str = ""
    detail: str = ""


def _is_protected_target(rel_path: str) -> bool:
    norm = rel_path.strip().replace("\\", "/").lstrip("./").lower()
    return any(
        norm.startswith(prefix.lower()) or norm == prefix.rstrip("/").lower()
        for prefix in PROTECTED_PATH_PREFIXES
    )


def _extract_proposed_section(body: str) -> str:
    marker = "## Proposed Incremental Change"
    if marker not in body:
        return ""
    tail = body.split(marker, 1)[1]
    if "\n## " in tail:
        tail = tail.split("\n## ", 1)[0]
    return tail.strip()


def _resolve_target_file(config: ForgeConfig, meta: dict[str, object], body: str) -> Path:
    explicit = str(meta.get("target_path") or "").strip()
    if explicit:
        p = Path(explicit)
        return p if p.is_absolute() else (config.root / p)

    target_kind = str(meta.get("target") or "agents_md").strip()
    if target_kind == "skill_update":
        for base in (config.agents_skills_dir, config.library_skills_dir):
            if base.is_dir():
                for sdir in sorted(base.iterdir()):
                    if sdir.is_dir() and (
                        sdir.name in body or (sdir / "SKILL.meta_opt.md").is_file()
                    ):
                        return sdir / "SKILL.md"
    return config.root / "AGENTS.md"


def _find_skill_dir(target_file: Path, root: Path | None = None) -> Path | None:
    cur = target_file if target_file.is_dir() else target_file.parent
    resolved_root = root.resolve() if root is not None else None
    while True:
        if (cur / "SKILL.md").is_file():
            return cur
        if resolved_root is not None and cur.resolve() == resolved_root:
            return None
        if cur.parent == cur:
            return None
        cur = cur.parent


def run_gated_autopatch(
    config: ForgeConfig,
    nudge_path: Path,
    *,
    suite_name: str = "",
    dry_run: bool = False,
) -> AutoPatchResult:
    """Apply a backlog nudge through Snapshot -> Amend -> Gate -> Held-Out -> Commit/Rollback."""
    raw = nudge_path.read_text(encoding="utf-8", errors="replace")
    meta, body = parse_frontmatter(raw)
    nudge_id = str(meta.get("id") or nudge_path.stem)
    target_kind = str(meta.get("target") or "agents_md").strip()
    proposed = _extract_proposed_section(body)
    target_file = _resolve_target_file(config, meta, body)

    try:
        rel_target = target_file.resolve().relative_to(config.root.resolve()).as_posix()
    except ValueError:
        return AutoPatchResult(
            nudge_id=nudge_id,
            target_path=str(target_file),
            status="blocked_protected_target",
            detail=f"Refused autonomous rewrite outside repository root: `{target_file}`.",
        )

    if _is_protected_target(rel_target) or target_file.suffix.lower() not in {".md", ".markdown"}:
        return AutoPatchResult(
            nudge_id=nudge_id,
            target_path=str(target_file),
            status="blocked_protected_target",
            detail=f"Refused autonomous rewrite of protected path `{rel_target}` (2612.06167).",
        )

    if dry_run:
        return AutoPatchResult(
            nudge_id=nudge_id,
            target_path=str(target_file),
            status="dry_run",
            detail=f"Would patch `{rel_target}` ({target_kind}) and run Gate/Held-Out checks.",
        )

    # Create pre-patch snapshot
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    snap_dir = config.state_dir / "snapshots" / "autopatch" / f"{nudge_id}-{stamp}"
    snap_dir.mkdir(parents=True, exist_ok=True)
    snap_file = snap_dir / target_file.name
    existed_before = target_file.is_file()
    if existed_before:
        shutil.copy2(target_file, snap_file)

    def _restore() -> None:
        if existed_before and snap_file.is_file():
            target_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(snap_file, target_file)
        elif not existed_before and target_file.exists():
            target_file.unlink()

    # Apply minimal deterministic patch
    target_file.parent.mkdir(parents=True, exist_ok=True)
    existing_text = (
        target_file.read_text(encoding="utf-8", errors="replace") if existed_before else ""
    )
    one_line = " ".join(proposed.splitlines()).strip() or f"Applied nudge {nudge_id}"
    skill_dir = _find_skill_dir(target_file, config.root)

    if target_kind == "skill_update" and skill_dir is not None:
        meta_cand = skill_dir / "SKILL.meta_opt.md"
        pruned_cand = skill_dir / "SKILL.pruned.md"
        if meta_cand.is_file():
            write_text_utf8_lf(
                target_file, meta_cand.read_text(encoding="utf-8", errors="replace")
            )
        elif pruned_cand.is_file():
            write_text_utf8_lf(
                target_file, pruned_cand.read_text(encoding="utf-8", errors="replace")
            )
        else:
            addition = f"\n- {one_line}\n"
            write_text_utf8_lf(target_file, existing_text.rstrip() + addition)
    elif target_kind == "delete_stale_rule" and one_line in existing_text:
        new_lines = [ln for ln in existing_text.splitlines() if one_line not in ln]
        write_text_utf8_lf(target_file, "\n".join(new_lines) + "\n")
    else:
        if target_file.name.upper() == "AGENTS.MD" and len(existing_text.splitlines()) >= 59:
            _restore()
            return AutoPatchResult(
                nudge_id=nudge_id,
                target_path=str(target_file),
                status="rolled_back",
                snapshot_path=str(snap_file) if existed_before else "",
                detail="AGENTS.md line budget (<60L) exceeded; patch rolled back.",
            )
        section_hdr = "## Scar-Tissue Rules"
        if section_hdr not in existing_text:
            updated_doc = (
                existing_text.rstrip() + f"\n\n{section_hdr}\n- {one_line}\n"
            ).lstrip("\n")
        else:
            updated_doc = existing_text.rstrip() + f"\n- {one_line}\n"
        write_text_utf8_lf(target_file, updated_doc)

    # Gate verification for skill targets
    gate_status = "skipped_non_skill"
    if skill_dir is not None:
        rep = GatePipeline(config).evaluate_skill(
            skill_dir, apply_fixes=False, move_rejected=False, run_external=False
        )
        gate_status = rep.status
        if rep.status in {"failed_security", "failed_spec"}:
            _restore()
            return AutoPatchResult(
                nudge_id=nudge_id,
                target_path=str(target_file),
                status="rolled_back",
                gate_status=gate_status,
                snapshot_path=str(snap_file) if existed_before else "",
                detail=f"Stage 2 Gate failed ({rep.status}); rolled back.",
            )

    # Held-out verification when available
    held_out_passed: bool | None = None
    if suite_name.strip():
        held_dir = config.evals_held_out_dir / suite_name.strip()
        if held_dir.is_dir():
            proc = subprocess.run(
                [sys.executable, "-m", "pytest", "-q"],
                cwd=held_dir,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            held_out_passed = proc.returncode == 0
            if not held_out_passed:
                _restore()
                return AutoPatchResult(
                    nudge_id=nudge_id,
                    target_path=str(target_file),
                    status="rolled_back",
                    gate_status=gate_status,
                    held_out_passed=False,
                    snapshot_path=str(snap_file) if existed_before else "",
                    detail=f"Held-out suite `{suite_name}` failed; rolled back.",
                )

    updated_nudge = raw.replace("applied: false", "applied: true", 1)
    if "## Applied" not in updated_nudge:
        updated_nudge += (
            f"\n## Applied (Auto-Patch)\n- Applied at {datetime.now(UTC).isoformat()} "
            f"to `{rel_target}` (gate={gate_status}, held_out={held_out_passed})\n"
        )
    write_text_utf8_lf(nudge_path, updated_nudge)
    if skill_dir is not None:
        LockfileManager(config).update()

    return AutoPatchResult(
        nudge_id=nudge_id,
        target_path=str(target_file),
        status="applied",
        gate_status=gate_status,
        held_out_passed=held_out_passed,
        snapshot_path=str(snap_file) if existed_before else "",
        detail=f"Patched `{rel_target}` and verified.",
    )
