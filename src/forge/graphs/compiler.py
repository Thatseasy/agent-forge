"""Cache-stable node briefing compiler (`Static Superset + Late-Bound Suffix`)."""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from forge.fs_safe import assert_contained, validate_single_segment
from forge.graphs.context import (
    ContextContract,
    check_domain_scaffolds,
    load_and_filter_tacit_fragments,
)
from forge.graphs.models import GraphManifest, SkillStateModel
from forge.graphs.proc import allocate_node_port_block
from forge.paths import resolve_agent_forge_home

FROZEN_SLIM_MCP_TOOLSET: tuple[str, ...] = (
    "forge_doctor",
    "forge_eval",
    "forge_evolve",
    "forge_research",
    "forge_workspace",
)


class CompiledNodeBriefing(BaseModel):
    """Cache-stable compiled briefing and parallel-safe hook manifest for one graph node."""

    run_id: str
    wave_id: str
    node_id: str
    unit: str
    static_prefix: str
    static_prefix_sha256: str
    cache_key: str
    late_bound_suffix: str
    ttl_tier: Literal["5m", "1h"]
    scaffolding_mode: Literal["freehand_perimeter", "structured"]
    context_contract: ContextContract
    matched_tacit_ids: list[str] = Field(default_factory=list)
    epistemic_vigilance_escalation: bool = False
    escalation_reasons: list[str] = Field(default_factory=list)
    manifest_path: str
    env_overrides: dict[str, str] = Field(default_factory=dict)
    missing_scaffolds: list[str] = Field(default_factory=list)


def _compute_toolset_hash() -> str:
    canonical = json.dumps(list(FROZEN_SLIM_MCP_TOOLSET), separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


def _read_optional_text(path: Path) -> str:
    if not path.is_file():
        return ""
    return path.read_text(encoding="utf-8", errors="replace").strip()


def build_static_prefix(
    manifest: GraphManifest,
    *,
    unit_dir: Path | None = None,
) -> tuple[str, str, str]:
    """Build byte-identical `Static Superset` prefix (before Cache Breakpoint 1).

    Contains ONLY immutable unit metadata, DDD glossary, and the frozen 5-tool Slim-MCP
    superset — never timestamps, run IDs, node IDs, or per-node tool allowlists.
    """
    toolset_hash = _compute_toolset_hash()
    unit_yaml_text = ""
    glossary_text = ""
    if unit_dir is not None:
        resolved_unit = unit_dir.expanduser().resolve()
        unit_yaml_text = _read_optional_text(resolved_unit / "unit.yaml")
        glossary_text = _read_optional_text(resolved_unit / "domain" / "glossary.md")

    sections = [
        f"# Agent-Forge Unit Static Superset: {manifest.unit}",
        f"schema_version: {manifest.schema_version}",
        f"frozen_mcp_toolset ({toolset_hash}): {', '.join(FROZEN_SLIM_MCP_TOOLSET)}",
    ]
    if unit_yaml_text:
        sections.append(f"## Unit Manifest\n{unit_yaml_text}")
    if glossary_text:
        sections.append(f"## Domain Ubiquitous Language\n{glossary_text}")

    static_prefix = "\n\n".join(sections) + "\n"
    static_sha = hashlib.sha256(static_prefix.encode("utf-8")).hexdigest()
    return static_prefix, static_sha, toolset_hash


def _render_cache_key(
    template: str,
    *,
    unit: str,
    archetype: str,
    toolset_hash: str,
    graph_sha12: str,
    node_id: str,
) -> str:
    mapping = {
        "unit": unit,
        "archetype": archetype,
        "toolset_hash": toolset_hash,
        "graph_sha12": graph_sha12,
        "node_id": node_id,
    }
    try:
        return template.format(**mapping)
    except KeyError:
        return f"{unit}:{archetype}:{toolset_hash}"


def _write_node_manifest_atomic(
    manifest_path: Path,
    payload: dict[str, Any],
) -> None:
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    tmp_path = manifest_path.parent / f".{manifest_path.name}.tmp-{uuid.uuid4().hex[:8]}"
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(rendered)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, manifest_path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def compile_node_briefing(
    manifest: GraphManifest,
    *,
    run_id: str,
    wave_id: str,
    node_id: str,
    node_index: int = 0,
    objective: str,
    skill_state: SkillStateModel,
    contract: ContextContract,
    unit_dir: Path | None = None,
    target_repo: Path | None = None,
    worktree_path: Path | None = None,
    home_dir: Path | None = None,
) -> CompiledNodeBriefing:
    """Compile a cache-stable node briefing + isolated per-node hook manifest."""
    if node_id not in manifest.nodes:
        raise KeyError(f"Unknown node_id {node_id!r} in graph manifest.")
    node = manifest.nodes[node_id]

    static_prefix, static_sha, toolset_hash = build_static_prefix(manifest, unit_dir=unit_dir)
    cache_key = _render_cache_key(
        manifest.prefix_cache_policy.cache_key_template,
        unit=manifest.unit,
        archetype=contract.archetype,
        toolset_hash=toolset_hash,
        graph_sha12=static_sha[:12],
        node_id=node_id,
    )

    # Filter tacit fragments strictly by operating_envelope & exclusions first
    if unit_dir is not None:
        tacit_res = load_and_filter_tacit_fragments(unit_dir, contract)
    else:
        from forge.graphs.context import TacitFilterResult

        tacit_res = TacitFilterResult(
            epistemic_vigilance_escalation=(contract.risk_class == "high"),
            escalation_reasons=(
                ["high_risk_without_unit_dir"] if contract.risk_class == "high" else []
            ),
        )

    # TTL routing: 1h for IRREVERSIBLE_GATED or HITL escalation, 5m for autonomous nodes
    ttl_tier: Literal["5m", "1h"] = (
        "1h"
        if node.side_effect_class == "IRREVERSIBLE_GATED"
        or tacit_res.epistemic_vigilance_escalation
        else "5m"
    )
    scaffolding_mode: Literal["freehand_perimeter", "structured"] = (
        "freehand_perimeter" if node.model_tier == "frontier" else "structured"
    )

    rubric_excerpt = ""
    if unit_dir is not None and contract.rubric_ref:
        rubric_path = assert_contained(
            unit_dir.expanduser().resolve() / contract.rubric_ref,
            unit_dir.expanduser().resolve(),
            allow_equal=False,
        )
        rubric_excerpt = _read_optional_text(rubric_path)

    missing_scaffolds: list[str] = []
    if unit_dir is not None and target_repo is not None:
        missing_scaffolds = check_domain_scaffolds(unit_dir, target_repo)

    # Late-Bound User-Suffix (after Cache Breakpoint 1)
    state_json = json.dumps(skill_state.model_dump(mode="json"), ensure_ascii=False)
    req_slots = [s.name for s in node.ect_contract.required_slots]
    tacit_lines = [
        f"- [{f.id}] {f.heuristic} (counter: {f.counter_explanation})"
        for f in tacit_res.matched
    ]

    suffix_parts = [
        f"## Active Task (`{run_id}` / `{wave_id}` / `{node_id}`)",
        f"Objective: {objective}",
        (
            f"ContextContract: archetype={contract.archetype}, risk={contract.risk_class}, "
            f"adapter={contract.matched_adapter_ref}, rubric={contract.rubric_ref or 'none'}"
        ),
        f"SKILL.state: {state_json}",
    ]
    if rubric_excerpt:
        suffix_parts.append(f"## Active Context Rubric\n{rubric_excerpt}")
    if tacit_lines:
        suffix_parts.append("## Condition-Filtered Tacit Fragments\n" + "\n".join(tacit_lines))
    if tacit_res.epistemic_vigilance_escalation:
        suffix_parts.append(
            "## Epistemic Vigilance Escalation (HITL Required)\n"
            + "\n".join(f"- {r}" for r in tacit_res.escalation_reasons)
        )

    redirect_text = node.tagout.late_bound_redirect.strip() or (
        "Operate strictly within your assigned perimeter and emit verified ECT evidence."
    )
    suffix_parts.append(
        "## Execution Perimeter & ECT Contract\n"
        f"- Guidance: {redirect_text}\n"
        f"- Required ECT slots: {req_slots}\n"
        f"- Owned paths: {node.owned_paths}\n"
        f"- Budgets: max_turns={node.max_turns}, "
        f"max_context_tokens={manifest.prefix_cache_policy.max_context_tokens}, "
        f"scaffolding={scaffolding_mode}, ttl_tier={ttl_tier}"
    )
    if scaffolding_mode == "structured" and node.steps:
        steps_md = "\n".join(f"{idx + 1}. {step}" for idx, step in enumerate(node.steps))
        suffix_parts.append(f"## Deterministic Step Checklist\n{steps_md}")

    late_bound_suffix = "\n\n".join(suffix_parts) + "\n"

    # Parallel-safe per-node hook manifest under AGENT_FORGE_HOME/runs/<run_id>/manifests/
    safe_run = validate_single_segment(run_id, label="run_id")
    safe_node = validate_single_segment(node_id, label="node_id")
    resolved_home = (home_dir or resolve_agent_forge_home()).expanduser().resolve()
    runs_root = resolved_home / "runs"
    manifests_dir = assert_contained(
        runs_root / safe_run / "manifests", runs_root, allow_equal=False
    )
    manifest_path = assert_contained(
        manifests_dir / f"{safe_node}.json", manifests_dir, allow_equal=False
    )

    eff_repo = (worktree_path or target_repo or Path.cwd()).expanduser().resolve()
    hook_manifest = {
        "run_id": safe_run,
        "wave_id": wave_id,
        "node_id": safe_node,
        "worktree_path": str(eff_repo),
        "owned_paths": list(node.owned_paths),
        "side_effect_class": node.side_effect_class,
        "tagout": {
            "allowed_tools": list(node.tagout.allowed_tools),
            "late_bound_redirect": node.tagout.late_bound_redirect,
        },
        "tool_output_fit": manifest.prefix_cache_policy.tool_output_fit.model_dump(mode="json"),
        "ect_required": bool(node.ect_contract.required_slots),
        "ect_verified": False,
    }
    _write_node_manifest_atomic(manifest_path, hook_manifest)

    port_env = allocate_node_port_block(node_index)
    env_overrides = {
        "FORGE_ACTIVE_NODE_MANIFEST": str(manifest_path),
        **port_env,
    }

    return CompiledNodeBriefing(
        run_id=safe_run,
        wave_id=wave_id,
        node_id=safe_node,
        unit=manifest.unit,
        static_prefix=static_prefix,
        static_prefix_sha256=static_sha,
        cache_key=cache_key,
        late_bound_suffix=late_bound_suffix,
        ttl_tier=ttl_tier,
        scaffolding_mode=scaffolding_mode,
        context_contract=contract,
        matched_tacit_ids=[f.id for f in tacit_res.matched],
        epistemic_vigilance_escalation=tacit_res.epistemic_vigilance_escalation,
        escalation_reasons=tacit_res.escalation_reasons,
        manifest_path=str(manifest_path),
        env_overrides=env_overrides,
        missing_scaffolds=missing_scaffolds,
    )


def compile_wave_briefings(
    manifest: GraphManifest,
    *,
    run_id: str,
    wave_id: str,
    node_ids: list[str],
    objective: str,
    skill_state: SkillStateModel,
    contract: ContextContract,
    unit_dir: Path | None = None,
    target_repo: Path | None = None,
    worktrees_by_node: dict[str, Path] | None = None,
    home_dir: Path | None = None,
) -> list[CompiledNodeBriefing]:
    """Compile cache-stable briefings and isolated per-node manifests for a wave."""
    wt_map = worktrees_by_node or {}
    return [
        compile_node_briefing(
            manifest,
            run_id=run_id,
            wave_id=wave_id,
            node_id=nid,
            node_index=idx,
            objective=objective,
            skill_state=skill_state,
            contract=contract,
            unit_dir=unit_dir,
            target_repo=target_repo,
            worktree_path=wt_map.get(nid),
            home_dir=home_dir,
        )
        for idx, nid in enumerate(node_ids)
    ]
