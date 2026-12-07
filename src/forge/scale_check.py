"""0-USD Scalability Health Check for global plugins, Cold/Hot workspaces, and telemetry."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from forge.config import ForgeConfig, estimate_tokens
from forge.gate.dedup import check_semantic_duplicates
from forge.gate.validator import parse_frontmatter
from forge.paths import find_forge_checkout
from forge.refine.usage_audit import _count_activations
from forge.units.registry import estimate_skill_tier1_tokens


class ScaleMetric(BaseModel):
    """Single measured scalability health dimension."""

    name: str
    value: str
    threshold_warn: str
    threshold_error: str
    status: str = "ok"  # "ok" | "warning" | "error"
    detail: str = ""


class ScaleRemediation(BaseModel):
    """Actionable 0-USD remediation step to reduce Tier-1 bloat or friction."""

    priority: str = "medium"  # "high" | "medium" | "low"
    action: str
    command: str = ""
    estimated_tokens_saved: int = 0


class ScaleCheckResult(BaseModel):
    """Consolidated scalability health report emitted by `agent-forge doctor --scale`."""

    score: int = 100
    status: str = "ok"
    global_tier1_tokens: int = 0
    global_skill_count: int = 0
    workspace_tier1_tokens: int = 0
    workspace_skill_count: int = 0
    total_active_skills: int = 0
    harness_tax_pct: float = 0.0
    metrics: list[ScaleMetric] = Field(default_factory=list)
    remediations: list[ScaleRemediation] = Field(default_factory=list)


def discover_recent_transcripts(limit: int = 10) -> list[Path]:
    """Return up to `limit` newest Antigravity `transcript.jsonl` files."""
    brain_dir = Path.home() / ".gemini" / "antigravity" / "brain"
    if not brain_dir.is_dir():
        return []
    found = [
        p
        for p in brain_dir.glob("*/.system_generated/logs/transcript.jsonl")
        if p.is_file()
    ]
    found.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return found[:limit]


def _scan_one_level_skills(skills_dir: Path) -> tuple[int, int]:
    """Return `(skill_count, tier1_tokens)` for 1-level `*/SKILL.md` under `skills_dir`."""
    if not skills_dir.is_dir():
        return 0, 0
    count = 0
    tokens = 0
    for child in sorted(skills_dir.iterdir()):
        smd = child / "SKILL.md"
        if child.is_dir() and smd.is_file():
            count += 1
            tokens += estimate_skill_tier1_tokens(smd)
    return count, tokens


def _expand_config_path(raw: str) -> Path:
    return Path(raw.replace("~", str(Path.home()))).expanduser().resolve()


def _resolve_global_skill_sources(
    gemini_dir: Path,
) -> tuple[list[tuple[str, Path]], dict[str, Path]]:
    """Collect global skill dirs (`skills.json`, `skills/`, enabled plugins) and plugin roots."""
    sources: list[tuple[str, Path]] = []
    seen_dirs: set[Path] = set()

    def _add(label: str, path: Path) -> None:
        if not path.is_dir():
            return
        res = path.resolve()
        if res not in seen_dirs:
            seen_dirs.add(res)
            sources.append((label, res))

    skills_json = gemini_dir / "skills.json"
    if skills_json.is_file():
        try:
            data = json.loads(skills_json.read_text(encoding="utf-8", errors="replace"))
            for entry in data.get("entries", []) if isinstance(data, dict) else []:
                if isinstance(entry, dict) and entry.get("path"):
                    p = _expand_config_path(str(entry["path"]))
                    _add(f"skills.json:{entry['path']}", p)
        except (OSError, json.JSONDecodeError):
            pass

    _add("gemini:skills", gemini_dir / "skills")

    disabled_plugins: set[str] = set()
    cfg_json = gemini_dir / "config.json"
    if cfg_json.is_file():
        try:
            cdata = json.loads(cfg_json.read_text(encoding="utf-8", errors="replace"))
            plugins_map = cdata.get("plugins", {}) if isinstance(cdata, dict) else {}
            if isinstance(plugins_map, dict):
                for pname, pcfg in plugins_map.items():
                    if isinstance(pcfg, dict) and pcfg.get("enabled") is False:
                        disabled_plugins.add(str(pname))
        except (OSError, json.JSONDecodeError):
            pass

    plugin_roots: dict[str, Path] = {}
    plugins_dir = gemini_dir / "plugins"
    if plugins_dir.is_dir():
        for pdir in sorted(plugins_dir.iterdir()):
            if not pdir.is_dir() or pdir.name in disabled_plugins:
                continue
            pjson = pdir / "plugin.json"
            if pjson.is_file():
                try:
                    pdata = json.loads(pjson.read_text(encoding="utf-8", errors="replace"))
                    if isinstance(pdata, dict) and pdata.get("disabled") is True:
                        continue
                except (OSError, json.JSONDecodeError):
                    pass
            plugin_roots[pdir.name] = pdir.resolve()
            _add(f"plugin:{pdir.name}", pdir / "skills")

    return sources, plugin_roots


def _check_hook_timeouts(hooks_path: Path, max_sec: int) -> list[str]:
    if not hooks_path.is_file():
        return []
    try:
        data = json.loads(hooks_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return [f"{hooks_path.name}: invalid JSON"]
    bad: list[str] = []

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            if "timeout" in node and isinstance(node["timeout"], int | float):
                if node["timeout"] > max_sec:
                    bad.append(f"{hooks_path.name} timeout={node['timeout']}s > {max_sec}s")
            for val in node.values():
                _walk(val)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(data)
    return bad


def _inspect_jsonl_health(paths: list[Path]) -> tuple[bool, int, float, int]:
    """Return `(any_exists, total_bytes, corrupt_pct, total_lines)` for JSONL files."""
    existing = [p for p in paths if p.is_file()]
    if not existing:
        return False, 0, 0.0, 0
    total_bytes = sum(p.stat().st_size for p in existing)
    total_lines = 0
    corrupt_lines = 0
    for p in existing:
        for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
            if not ln.strip():
                continue
            total_lines += 1
            try:
                json.loads(ln)
            except json.JSONDecodeError:
                corrupt_lines += 1
    pct = (corrupt_lines / total_lines * 100.0) if total_lines else 0.0
    return True, total_bytes, round(pct, 2), total_lines


def run_scale_check(
    config: ForgeConfig,
    target_dir: Path | None = None,
    *,
    gemini_config_dir: Path | None = None,
    transcript_paths: list[Path] | None = None,
) -> ScaleCheckResult:
    """Run read-only 0-USD scalability, Tier-1 budget, overlap, and telemetry checks."""
    resolved_target = (target_dir or config.root).resolve()
    gemini_dir = (
        gemini_config_dir.resolve()
        if gemini_config_dir is not None
        else (Path.home() / ".gemini" / "config")
    )

    metrics: list[ScaleMetric] = []
    remediations: list[ScaleRemediation] = []

    # 1. Global Tier-1 Prompt Budget
    global_sources, plugin_roots = _resolve_global_skill_sources(gemini_dir)
    global_skills = 0
    global_tokens = 0
    per_source: list[tuple[str, int, int]] = []
    for label, sdir in global_sources:
        cnt, tok = _scan_one_level_skills(sdir)
        global_skills += cnt
        global_tokens += tok
        if cnt > 0:
            per_source.append((label, cnt, tok))

    g_status = "ok"
    if global_tokens >= 12_000 or global_skills > 80:
        g_status = "error"
    elif global_tokens >= 6_000 or global_skills > 40:
        g_status = "warning"

    top_str = ", ".join(
        f"{lbl}={cnt}({tok}t)"
        for lbl, cnt, tok in sorted(per_source, key=lambda x: x[2], reverse=True)[:3]
    )
    metrics.append(
        ScaleMetric(
            name="global_tier1_budget",
            value=f"{global_tokens}t / {global_skills} skills",
            threshold_warn=">=6000t or >40",
            threshold_error=">=12000t or >80",
            status=g_status,
            detail=top_str or "no global skills",
        )
    )
    if g_status != "ok" and per_source:
        top_lbl, top_cnt, top_tok = max(per_source, key=lambda x: x[2])
        remediations.append(
            ScaleRemediation(
                priority="high" if g_status == "error" else "medium",
                action=(
                    f"Move domain-specific skills out of `{top_lbl}` ({top_cnt} skills, "
                    f"~{top_tok}t Tier-1) into Cold Library units (`~/.agent-forge/library/units/`)"
                ),
                command="agent-forge unit sync <domain> --target .",
                estimated_tokens_saved=max(0, top_tok - 1000),
            )
        )

    # 2. Global `agent-forge` Plugin Freeze
    af_root = plugin_roots.get("agent-forge")
    if af_root is None:
        checkout = find_forge_checkout(config.root)
        if checkout and (checkout / "plugin.json").is_file():
            af_root = checkout
    af_skills, af_tokens = _scan_one_level_skills(af_root / "skills") if af_root else (0, 0)
    af_agents_md = af_root / "rules" / "AGENTS.md" if af_root else None
    af_lines = (
        len(af_agents_md.read_text(encoding="utf-8", errors="replace").splitlines())
        if af_agents_md and af_agents_md.is_file()
        else 0
    )
    freeze_status = "ok" if (af_skills <= 3 and af_lines < 60) else "error"
    metrics.append(
        ScaleMetric(
            name="global_plugin_freeze",
            value=f"{af_skills} skills ({af_tokens}t) | AGENTS.md={af_lines}L",
            threshold_warn="<=3 skills",
            threshold_error=">3 skills or >=60L AGENTS.md",
            status=freeze_status,
            detail=str(af_root) if af_root else "plugin not installed",
        )
    )

    # 3. Workspace Tier-1 Budget (.agents/)
    ws_agents_dir = resolved_target / ".agents"
    ws_skills, ws_skill_tok = _scan_one_level_skills(ws_agents_dir / "skills")
    ws_extra_tok = 0
    agents_file = resolved_target / "AGENTS.md"
    if agents_file.is_file():
        ws_extra_tok += estimate_tokens(agents_file.read_text(encoding="utf-8", errors="replace"))
    rules_dir = ws_agents_dir / "rules"
    if rules_dir.is_dir():
        for rmd in rules_dir.glob("*.md"):
            txt = rmd.read_text(encoding="utf-8", errors="replace")
            fm, _ = parse_frontmatter(txt)
            if str(fm.get("trigger") or "").strip().lower() == "always_on":
                ws_extra_tok += estimate_tokens(txt)
    for pb in ws_agents_dir.glob("unit-*-PLAYBOOK.md"):
        if pb.is_file():
            ws_extra_tok += estimate_tokens(pb.read_text(encoding="utf-8", errors="replace"))

    ws_tokens = ws_skill_tok + ws_extra_tok
    ws_status = "ok"
    if ws_tokens > 4_000 or ws_skills > 20:
        ws_status = "error"
    elif ws_tokens > 2_500 or ws_skills > 12:
        ws_status = "warning"
    metrics.append(
        ScaleMetric(
            name="workspace_tier1_budget",
            value=f"{ws_tokens}t / {ws_skills} skills",
            threshold_warn=">2500t or >12",
            threshold_error=">4000t or >20",
            status=ws_status,
            detail=str(ws_agents_dir),
        )
    )
    if ws_status != "ok":
        remediations.append(
            ScaleRemediation(
                priority="high" if ws_status == "error" else "medium",
                action="Prune unused workspace skills or split bloated always_on rules",
                command="agent-forge prune --days 30",
                estimated_tokens_saved=max(0, ws_tokens - 2_000),
            )
        )

    # 4. Semantic Overlap & Duplicate Triggers
    ws_skills_dir = ws_agents_dir / "skills"
    max_overlap = 0.0
    if ws_skills_dir.is_dir():
        for sdir in sorted(ws_skills_dir.iterdir()):
            if sdir.is_dir() and (sdir / "SKILL.md").is_file():
                dedup = check_semantic_duplicates(sdir, ws_skills_dir, threshold=0.45)
                max_overlap = max(max_overlap, dedup.max_similarity)
    dup_rules = 0
    sr_path = resolved_target / "library" / "nudges" / "skill-rules.json"
    if sr_path.is_file():
        try:
            rules = json.loads(sr_path.read_text(encoding="utf-8", errors="replace")).get(
                "rules", []
            )
            ids = [str(r.get("id")) for r in rules if isinstance(r, dict) and r.get("id")]
            dup_rules = len(ids) - len(set(ids))
        except (OSError, json.JSONDecodeError):
            dup_rules = 1

    ov_status = "ok"
    if max_overlap >= 0.65 or dup_rules >= 3:
        ov_status = "error"
    elif max_overlap >= 0.45 or dup_rules >= 1:
        ov_status = "warning"
    metrics.append(
        ScaleMetric(
            name="overlap_and_triggers",
            value=f"max_cos={max_overlap:.2f} | dup_rules={dup_rules}",
            threshold_warn="cos>=0.45 or dup>=1",
            threshold_error="cos>=0.65 or dup>=3",
            status=ov_status,
        )
    )

    # 5. Dead-Skill Ratio (30d)
    ws_metrics = ws_agents_dir / "state" / "metrics.jsonl"
    global_metrics = config.home_dir / "state" / "global_metrics.jsonl"
    tx_paths = (
        transcript_paths
        if transcript_paths is not None
        else discover_recent_transcripts(limit=10)
    )
    cutoff = datetime.now(UTC) - timedelta(days=30)
    counts = _count_activations(
        ws_metrics,
        tx_paths,
        cutoff,
        extra_metrics_paths=[global_metrics],
    )
    has_telemetry = bool(counts) or ws_metrics.is_file() or global_metrics.is_file()
    dead_count = 0
    if ws_skills > 0 and ws_skills_dir.is_dir():
        for sdir in ws_skills_dir.iterdir():
            if sdir.is_dir() and (sdir / "SKILL.md").is_file():
                if counts.get(sdir.name.lower(), 0) == 0:
                    dead_count += 1
    dead_pct = round((dead_count / ws_skills * 100.0), 1) if ws_skills else 0.0
    dead_status = "ok"
    if has_telemetry and ws_skills > 0:
        if dead_pct > 50.0:
            dead_status = "error"
        elif dead_pct > 30.0:
            dead_status = "warning"
    metrics.append(
        ScaleMetric(
            name="dead_skill_ratio_30d",
            value=f"{dead_pct:.1f}% ({dead_count}/{ws_skills})",
            threshold_warn=">30%",
            threshold_error=">50%",
            status=dead_status,
            detail="active telemetry" if has_telemetry else "awaiting telemetry",
        )
    )

    # 6. Hook Latency & Telemetry Health
    hook_issues: list[str] = []
    if af_root:
        hook_issues.extend(_check_hook_timeouts(af_root / "hooks.json", max_sec=5))
    hook_issues.extend(_check_hook_timeouts(ws_agents_dir / "hooks.json", max_sec=15))
    tel_exists, tel_bytes, corrupt_pct, tel_lines = _inspect_jsonl_health(
        [ws_metrics, global_metrics]
    )
    tel_status = "ok"
    if hook_issues or corrupt_pct > 5.0:
        tel_status = "error"
    elif not tel_exists or tel_bytes > 25 * 1024 * 1024:
        tel_status = "warning"
    metrics.append(
        ScaleMetric(
            name="hooks_and_telemetry",
            value=f"lines={tel_lines} | corrupt={corrupt_pct}% | timeout_err={len(hook_issues)}",
            threshold_warn="missing or >25MB",
            threshold_error="corrupt>5% or timeout",
            status=tel_status,
            detail="; ".join(hook_issues) if hook_issues else "healthy",
        )
    )

    # 7. HarnessTax-% Estimate (fixed Tier-1 + Slim-MCP overhead vs. 20k standard turn)
    mcp_schema_est = 900
    fixed_overhead = global_tokens + ws_tokens + mcp_schema_est
    tax_pct = round((fixed_overhead / max(1, fixed_overhead + 20_000)) * 100.0, 1)
    tax_status = "ok"
    if tax_pct >= 40.0:
        tax_status = "error"
    elif tax_pct >= 25.0:
        tax_status = "warning"
    metrics.append(
        ScaleMetric(
            name="harness_tax_estimate",
            value=f"{tax_pct:.1f}% ({fixed_overhead}t fixed)",
            threshold_warn=">=25%",
            threshold_error=">=40%",
            status=tax_status,
            detail="vs 20k task-token baseline",
        )
    )

    # 8. MOV-Evol Harm-Flagged Skill Versions in skills-lock.json
    harm_skills: list[str] = []
    if config.lockfile_path.is_file():
        try:
            ldata = json.loads(config.lockfile_path.read_text(encoding="utf-8", errors="replace"))
            for item in (ldata.get("skills") or {}).values():
                if isinstance(item, dict) and item.get("harm_flagged"):
                    harm_skills.append(str(item.get("name") or "unknown"))
        except (OSError, json.JSONDecodeError):
            pass
    if harm_skills:
        metrics.append(
            ScaleMetric(
                name="lockfile_harm_guard",
                value=f"{len(harm_skills)} flagged",
                threshold_warn=">=1",
                threshold_error=">=1",
                status="error",
                detail=", ".join(harm_skills),
            )
        )
        for sname in harm_skills:
            remediations.append(
                ScaleRemediation(
                    priority="high",
                    action=f"Roll back harm-flagged skill `{sname}` to last healthy snapshot",
                    command=f"agent-forge lock --rollback {sname}",
                    estimated_tokens_saved=0,
                )
            )

    err_count = sum(1 for m in metrics if m.status == "error")
    warn_count = sum(1 for m in metrics if m.status == "warning")
    score = max(0, 100 - err_count * 15 - warn_count * 5)
    overall = "error" if err_count else ("warning" if warn_count else "ok")

    return ScaleCheckResult(
        score=score,
        status=overall,
        global_tier1_tokens=global_tokens,
        global_skill_count=global_skills,
        workspace_tier1_tokens=ws_tokens,
        workspace_skill_count=ws_skills,
        total_active_skills=global_skills + ws_skills,
        harness_tax_pct=tax_pct,
        metrics=metrics,
        remediations=remediations,
    )
