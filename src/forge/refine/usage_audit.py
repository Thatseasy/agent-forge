"""Stage 4 telemetry-driven skill usage auditor and safe deprecation archiver."""

from __future__ import annotations

import json
import re
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pydantic import BaseModel, Field

from forge.benchmark.scoring import resource_utilization_rate
from forge.config import ForgeConfig, estimate_tokens, write_json_utf8_lf, write_text_utf8_lf
from forge.fs_safe import safe_rmtree
from forge.gate.dedup import check_semantic_duplicates


class SkillUsageRecord(BaseModel):
    """Usage, token load, overlap, and pruning status for a single skill."""

    skill_name: str
    skill_path: str
    location: str
    activations_in_window: int
    line_count: int
    token_estimate: int
    overlap_max: float
    bundled_resource_count: int = 0
    resource_reads_in_window: int = 0
    unused_resources: list[str] = Field(default_factory=list)
    resource_utilization_rate: float | None = None
    flagged_reasons: list[str] = Field(default_factory=list)
    archived_to: str = ""


class UsageAuditReport(BaseModel):
    """Consolidated report emitted by `forge.py prune`."""

    window_days: int
    audited_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    total_skills: int
    flagged_count: int
    records: list[SkillUsageRecord] = Field(default_factory=list)


def _count_activations(
    metrics_path: Path,
    transcript_paths: list[Path],
    cutoff: datetime,
    extra_metrics_paths: list[Path] | None = None,
) -> dict[str, int]:
    counts: dict[str, int] = {}

    for mpath in [metrics_path, *(extra_metrics_paths or [])]:
        if not mpath.exists():
            continue
        for ln in mpath.read_text(encoding="utf-8", errors="replace").splitlines():
            if not ln.strip():
                continue
            try:
                rec = json.loads(ln)
            except json.JSONDecodeError:
                continue
            ts_str = str(rec.get("timestamp") or "")
            if ts_str:
                try:
                    ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=UTC)
                    if ts < cutoff:
                        continue
                except ValueError:
                    pass
            skill_loaded = rec.get("skill_loaded") or rec.get("skill_name")
            if isinstance(skill_loaded, str) and skill_loaded:
                p = Path(skill_loaded)
                name = p.parent.name.lower() if p.name.lower() == "skill.md" else p.name.lower()
                counts[name] = counts.get(name, 0) + 1

    for tx in transcript_paths:
        if not tx.exists():
            continue
        text = tx.read_text(encoding="utf-8", errors="replace")
        for m in re.finditer(r"skills[\\/]([a-z0-9_-]+)[\\/]SKILL\.md", text, re.I):
            name = m.group(1).lower()
            counts[name] = counts.get(name, 0) + 1

    return counts


def _count_resource_reads(
    metrics_path: Path,
    transcript_paths: list[Path],
    cutoff: datetime,
    extra_metrics_paths: list[Path] | None = None,
) -> dict[str, set[str]]:
    """Return `{skill_name: {relative_resource_paths}}` for non-SKILL.md resource reads."""
    used: dict[str, set[str]] = {}
    for mpath in [metrics_path, *(extra_metrics_paths or [])]:
        if not mpath.exists():
            continue
        for ln in mpath.read_text(encoding="utf-8", errors="replace").splitlines():
            if not ln.strip():
                continue
            try:
                rec = json.loads(ln)
            except json.JSONDecodeError:
                continue
            ts_str = str(rec.get("timestamp") or "")
            if ts_str:
                try:
                    ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=UTC)
                    if ts < cutoff:
                        continue
                except ValueError:
                    pass
            kind = str(rec.get("resource_kind") or "")
            rel = str(rec.get("resource_rel") or "")
            sname = str(rec.get("skill_name") or "").lower()
            if sname and rel and kind in {"reference", "script", "asset"}:
                used.setdefault(sname, set()).add(rel.replace("\\", "/"))

    for tx in transcript_paths:
        if not tx.exists():
            continue
        text = tx.read_text(encoding="utf-8", errors="replace")
        for m in re.finditer(
            r"skills[\\/]([a-z0-9_-]+)[\\/]((?:references|scripts|assets)[\\/][^\s\"']+)",
            text,
            re.I,
        ):
            used.setdefault(m.group(1).lower(), set()).add(m.group(2).replace("\\", "/"))
    return used


def _list_bundled_resources(skill_dir: Path) -> list[str]:
    found: list[str] = []
    for sub in ("references", "scripts", "assets"):
        sdir = skill_dir / sub
        if sdir.is_dir():
            for p in sorted(sdir.rglob("*")):
                if p.is_file() and "__pycache__" not in p.parts:
                    found.append(p.relative_to(skill_dir).as_posix())
    return found


def audit_and_prune_skills(
    config: ForgeConfig,
    days: int = 30,
    apply_archive: bool = False,
    dry_run: bool = False,
    transcript_paths: list[Path] | None = None,
    extra_metrics_paths: list[Path] | None = None,
) -> UsageAuditReport:
    """Flag unused/bloated/overlapping skills; archive confirmed library skills outside .agents/."""
    cutoff = datetime.now(UTC) - timedelta(days=days)
    metrics_path = config.state_dir / "metrics.jsonl"
    counts = _count_activations(
        metrics_path,
        transcript_paths or [],
        cutoff,
        extra_metrics_paths=extra_metrics_paths,
    )
    res_reads = _count_resource_reads(
        metrics_path,
        transcript_paths or [],
        cutoff,
        extra_metrics_paths=extra_metrics_paths,
    )

    roots: list[tuple[str, Path]] = [
        ("library", config.library_skills_dir),
        ("active", config.agents_skills_dir),
    ]
    records: list[SkillUsageRecord] = []
    today = datetime.now(UTC).strftime("%Y-%m-%d")

    for loc_label, base_dir in roots:
        if not base_dir.exists():
            continue
        for sdir in sorted(base_dir.iterdir()):
            skill_md = sdir / "SKILL.md"
            if not sdir.is_dir() or not skill_md.exists():
                continue
            text = skill_md.read_text(encoding="utf-8", errors="replace")
            line_count = len(text.splitlines())
            tok_est = estimate_tokens(text)
            activations = counts.get(sdir.name.lower(), 0)
            bundled = _list_bundled_resources(sdir)
            used_set = res_reads.get(sdir.name.lower(), set())
            unused_res = [r for r in bundled if r not in used_set]
            util_rate = (
                resource_utilization_rate(len(bundled) - len(unused_res), len(bundled))
                if bundled
                else None
            )
            dedup = check_semantic_duplicates(sdir, config.library_skills_dir, threshold=0.50)

            reasons: list[str] = []
            if activations == 0:
                reasons.append(f"0 activations in {days} days")
            if activations >= 3 and bundled and len(used_set) == 0:
                reasons.append(f"dead bundled resources (0/{len(bundled)} used)")
            if line_count > 500:
                reasons.append(f"line_count {line_count} > 500")
            if dedup.duplicate_flagged:
                reasons.append(f"overlap {dedup.max_similarity:.2f} >= 0.50")

            archived_to = ""
            if apply_archive and not dry_run and reasons and loc_label == "library":
                dest = config.archive_dir / "deprecated" / f"{today}-{sdir.name}"
                if dest.exists():
                    safe_rmtree(dest, allowed_root=config.archive_dir)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(sdir), str(dest))
                write_text_utf8_lf(
                    dest / "DEPRECATION_REASON.md",
                    (
                        f"# Deprecated: {sdir.name}\n\n"
                        f"- Date: {today}\n"
                        f"- Reasons: {', '.join(reasons)}\n"
                    ),
                )
                archived_to = str(dest)

            records.append(
                SkillUsageRecord(
                    skill_name=sdir.name,
                    skill_path=str(sdir),
                    location=loc_label,
                    activations_in_window=activations,
                    line_count=line_count,
                    token_estimate=tok_est,
                    overlap_max=dedup.max_similarity,
                    bundled_resource_count=len(bundled),
                    resource_reads_in_window=len(used_set),
                    unused_resources=unused_res,
                    resource_utilization_rate=util_rate,
                    flagged_reasons=reasons,
                    archived_to=archived_to,
                )
            )

    report = UsageAuditReport(
        window_days=days,
        total_skills=len(records),
        flagged_count=sum(1 for r in records if r.flagged_reasons),
        records=records,
    )
    write_json_utf8_lf(config.root / "staging" / "usage_audit_report.json", report.model_dump())
    return report
