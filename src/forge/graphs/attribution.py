"""Deterministic 4-class error attribution (`infra` -> `node` -> `edge` -> `graph`) & MASH dedup."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from typing import Any, Literal

from pydantic import BaseModel, Field

from forge.graphs.otel import OtelGenAiSpan
from forge.graphs.store import RunStateStore

ErrorClass = Literal["infra_error", "node_error", "edge_error", "graph_error"]

_PRIORITY_ORDER: dict[ErrorClass, int] = {
    "infra_error": 0,
    "node_error": 1,
    "edge_error": 2,
    "graph_error": 3,
}

_INFRA_TEXT_RE = re.compile(
    r"(?i)(?:\b429\b|\b50[0234]\b|rate[_ ]limit|indeterminate_timeout|hook[_ ]crash|"
    r"\beperm\b|\bebusy\b|index\.lock|packed-refs\.lock|mcp server.*(?:dead|closed|eof)|"
    r"winerror|max_path)"
)
_SILENT_POW2_BYTES = 1_048_576
_SILENT_POW2_LINES = 256


class RootCauseTuple(BaseModel):
    """MASH deduplication key `(missing_or_mismatched_info, origin_location)`."""

    missing_or_mismatched_info: str
    origin_location: str


class AttributionFinding(BaseModel):
    """Single classified failure finding with ownership and skill-edit permission."""

    error_class: ErrorClass
    node_id: str
    owner: str
    skill_edit_allowed: bool
    root_cause: RootCauseTuple
    evidence_ref: str = ""
    recommendation: str = ""


class AttributionReport(BaseModel):
    """Deterministic 4-class diagnosis report with MASH tuple deduplication."""

    run_id: str
    primary_error_class: ErrorClass | None = None
    skill_edit_allowed: bool = True
    owner: str = "none"
    findings: list[AttributionFinding] = Field(default_factory=list)
    unique_root_causes: list[RootCauseTuple] = Field(default_factory=list)
    raw_finding_count: int = 0
    unique_root_cause_count: int = 0
    dedup_reduction_ratio: float = 0.0


def deduplicate_root_causes(
    findings: Sequence[AttributionFinding],
) -> tuple[list[RootCauseTuple], int, int, float]:
    """Reduce cascading findings by `(missing_or_mismatched_info, origin_location)`."""
    raw_count = len(findings)
    seen: set[tuple[str, str]] = set()
    unique: list[RootCauseTuple] = []
    for f in findings:
        key = (f.root_cause.missing_or_mismatched_info, f.root_cause.origin_location)
        if key not in seen:
            seen.add(key)
            unique.append(f.root_cause)
    uniq_count = len(unique)
    ratio = round((raw_count - uniq_count) / raw_count, 4) if raw_count > 0 else 0.0
    return unique, raw_count, uniq_count, ratio


def _check_silent_truncation(text: str) -> bool:
    if not text or "blob://" in text or "[FORGE_OUTPUT_TRUNCATED" in text:
        return False
    raw_len = len(text.encode("utf-8", errors="replace"))
    line_len = len(text.splitlines())
    return raw_len == _SILENT_POW2_BYTES or line_len == _SILENT_POW2_LINES


def attribute_run_failures(
    store: RunStateStore,
    *,
    spans: Sequence[OtelGenAiSpan] | None = None,
    events: Sequence[dict[str, Any]] | None = None,
    goal_gate_failed: bool = False,
    merge_conflicts: Sequence[str] | None = None,
) -> AttributionReport:
    """Classify failures top-down (`infra` -> `node` -> `edge` -> `graph`)."""
    run_rec = store.get_run()
    nodes = store.list_wave_nodes()
    receipts = store.list_ect_receipts()

    findings: list[AttributionFinding] = []
    span_list = list(spans or ())
    event_list = list(events or ())

    # 1. INFRA_ERROR checks (strictly blocks skill edits)
    for node in nodes:
        if node.status == "INDETERMINATE_TIMEOUT" or _INFRA_TEXT_RE.search(node.error_class):
            findings.append(
                AttributionFinding(
                    error_class="infra_error",
                    node_id=node.node_id,
                    owner="harness_or_runtime",
                    skill_edit_allowed=False,
                    root_cause=RootCauseTuple(
                        missing_or_mismatched_info=node.error_class or "INDETERMINATE_TIMEOUT",
                        origin_location=f"wave:{node.wave_id}/node:{node.node_id}",
                    ),
                    evidence_ref=node.reconcile_action or node.idempotency_key,
                    recommendation=(
                        "Fix runtime/lock/timeout infrastructure; never edit unit skill."
                    ),
                )
            )

    for sp in span_list:
        msg = sp.error_message or ""
        if sp.status_code == "ERROR" and _INFRA_TEXT_RE.search(msg):
            findings.append(
                AttributionFinding(
                    error_class="infra_error",
                    node_id=sp.node_id or "runtime",
                    owner="harness_or_runtime",
                    skill_edit_allowed=False,
                    root_cause=RootCauseTuple(
                        missing_or_mismatched_info=msg[:120] or "infra_span_error",
                        origin_location=f"span:{sp.operation_name}/{sp.node_id or 'global'}",
                    ),
                    evidence_ref=sp.span_id,
                    recommendation="Resolve provider 429/5xx, MCP crash, or filesystem lock.",
                )
            )
        if _check_silent_truncation(sp.tool_call_arguments) or _check_silent_truncation(
            sp.input_messages
        ):
            findings.append(
                AttributionFinding(
                    error_class="infra_error",
                    node_id=sp.node_id or "runtime",
                    owner="harness_or_runtime",
                    skill_edit_allowed=False,
                    root_cause=RootCauseTuple(
                        missing_or_mismatched_info="silent_power_of_2_truncation_without_blob",
                        origin_location=f"fit:{sp.node_id or 'global'}",
                    ),
                    evidence_ref=sp.span_id,
                    recommendation="Ensure tool output passes through fit_tool_output() with blob://.",
                )
            )

    for ev in event_list:
        ev_type = str(ev.get("type") or ev.get("event") or "")
        ev_msg = str(ev.get("error") or ev.get("message") or "")
        ev_node = str(ev.get("node_id") or "runtime")
        ev_loc = str(ev.get("origin_location") or f"event:{ev_node}")
        if _INFRA_TEXT_RE.search(ev_type) or _INFRA_TEXT_RE.search(ev_msg):
            findings.append(
                AttributionFinding(
                    error_class="infra_error",
                    node_id=ev_node,
                    owner="harness_or_runtime",
                    skill_edit_allowed=False,
                    root_cause=RootCauseTuple(
                        missing_or_mismatched_info=ev_msg[:120] or ev_type or "infra_event",
                        origin_location=ev_loc,
                    ),
                    recommendation="Fix harness/hook/OS runtime defect; skill edits forbidden.",
                )
            )

    # 2. NODE_ERROR checks (schema, TagOut, SHA-256 doom-loop, owned-path test fail, redundancy)
    sig_counts: dict[tuple[str, str], int] = {}
    node_calls: dict[str, list[str]] = {}
    for sp in span_list:
        if sp.operation_name == "execute_tool":
            nid = sp.node_id or "unknown"
            sig = hashlib.sha256(
                f"{nid}:{sp.tool_name}:{sp.tool_call_arguments}".encode()
            ).hexdigest()[:16]
            node_calls.setdefault(nid, []).append(sig)
            sig_counts[(nid, sig)] = sig_counts.get((nid, sig), 0) + 1
            if sp.status_code == "ERROR" and not _INFRA_TEXT_RE.search(sp.error_message):
                findings.append(
                    AttributionFinding(
                        error_class="node_error",
                        node_id=nid,
                        owner="unit_skill_or_model_tier",
                        skill_edit_allowed=True,
                        root_cause=RootCauseTuple(
                            missing_or_mismatched_info=sp.error_message[:120] or "tool_call_error",
                            origin_location=f"node:{nid}/tool:{sp.tool_name or 'unknown'}",
                        ),
                        evidence_ref=sp.span_id,
                        recommendation="Verify tool schema/docs before tuning skill instructions.",
                    )
                )

    for (nid, sig), count in sig_counts.items():
        if count >= 3:
            findings.append(
                AttributionFinding(
                    error_class="node_error",
                    node_id=nid,
                    owner="unit_skill_or_model_tier",
                    skill_edit_allowed=True,
                    root_cause=RootCauseTuple(
                        missing_or_mismatched_info=f"sha256_doom_loop:{sig}x{count}",
                        origin_location=f"node:{nid}",
                    ),
                    recommendation=(
                        "Break repeated identical tool calls via clearer step/tool hints."
                    ),
                )
            )

    for nid, sigs in node_calls.items():
        if len(sigs) >= 4:
            red_rate = (len(sigs) - len(set(sigs))) / len(sigs)
            if red_rate > 0.25:
                findings.append(
                    AttributionFinding(
                        error_class="node_error",
                        node_id=nid,
                        owner="unit_skill_or_model_tier",
                        skill_edit_allowed=True,
                        root_cause=RootCauseTuple(
                            missing_or_mismatched_info=f"high_tool_redundancy:{red_rate:.2f}",
                            origin_location=f"node:{nid}",
                        ),
                        recommendation="Refine unit skill/prompt to reduce redundant tool calls.",
                    )
                )

    for ev in event_list:
        ev_type = str(ev.get("type") or "")
        if ev_type in {"tagout_violation", "tool_schema_error", "unit_test_failure"}:
            nid = str(ev.get("node_id") or "unknown")
            findings.append(
                AttributionFinding(
                    error_class="node_error",
                    node_id=nid,
                    owner="unit_skill_or_model_tier",
                    skill_edit_allowed=True,
                    root_cause=RootCauseTuple(
                        missing_or_mismatched_info=str(ev.get("detail") or ev_type),
                        origin_location=str(ev.get("origin_location") or f"node:{nid}"),
                    ),
                    recommendation="Check tool contract/docs first, then refine node skill.",
                )
            )

    # 3. EDGE_ERROR checks (never trust agent self-reported success when ECT gate fails)
    node_status_map = {n.node_id: n for n in nodes}
    for ev in event_list:
        if ev.get("agent_claimed_success") is True:
            nid = str(ev.get("node_id") or "")
            nrec = node_status_map.get(nid)
            if nrec is None or nrec.status != "ECT_VERIFIED":
                findings.append(
                    AttributionFinding(
                        error_class="edge_error",
                        node_id=nid or "unknown",
                        owner="ect_contract_or_adapter",
                        skill_edit_allowed=False,
                        root_cause=RootCauseTuple(
                            missing_or_mismatched_info="agent_claimed_success_without_ect_verified",
                            origin_location=f"edge:{nid}",
                        ),
                        recommendation="Tighten ECT required_slots/evidence receipts on this edge.",
                    )
                )

    for r in receipts:
        if not r.validated:
            findings.append(
                AttributionFinding(
                    error_class="edge_error",
                    node_id=r.node_id,
                    owner="ect_contract_or_adapter",
                    skill_edit_allowed=False,
                    root_cause=RootCauseTuple(
                        missing_or_mismatched_info=f"unvalidated_ect_receipt:{r.tool}",
                        origin_location=f"edge:{r.node_id}",
                    ),
                    evidence_ref=r.receipt_id,
                    recommendation="Fix receipt provenance or ECT transform contract.",
                )
            )

    for ev in event_list:
        if str(ev.get("type") or "") in {"ect_rejected", "skill_state_patch_error"}:
            nid = str(ev.get("node_id") or "unknown")
            findings.append(
                AttributionFinding(
                    error_class="edge_error",
                    node_id=nid,
                    owner="ect_contract_or_adapter",
                    skill_edit_allowed=False,
                    root_cause=RootCauseTuple(
                        missing_or_mismatched_info=str(ev.get("detail") or ev.get("type")),
                        origin_location=str(ev.get("origin_location") or f"edge:{nid}"),
                    ),
                    recommendation="Fix edge contract or SKILL.state merge schema.",
                )
            )

    for conflict_path in merge_conflicts or ():
        findings.append(
            AttributionFinding(
                error_class="edge_error",
                node_id="merge_tree",
                owner="ect_contract_or_adapter",
                skill_edit_allowed=False,
                root_cause=RootCauseTuple(
                    missing_or_mismatched_info=f"merge_conflict:{conflict_path}",
                    origin_location=f"path:{conflict_path}",
                ),
                recommendation="Make parallel owned_paths disjoint in graph.yaml.",
            )
        )

    # 4. GRAPH_ERROR checks (local nodes/edges valid, but exit goal_gate or topology fails)
    if goal_gate_failed or any(
        str(ev.get("type") or "") in {"goal_gate_failed", "swarm_stall", "cyclic_rework"}
        for ev in event_list
    ):
        findings.append(
            AttributionFinding(
                error_class="graph_error",
                node_id="goal_gate",
                owner="graph_topology",
                skill_edit_allowed=False,
                root_cause=RootCauseTuple(
                    missing_or_mismatched_info="goal_gate_or_topology_failure",
                    origin_location=f"graph:{run_rec.unit}",
                ),
                recommendation="Adjust wave ordering, dependencies, or goal_gate in graph.yaml.",
            )
        )

    has_infra = any(f.error_class == "infra_error" for f in findings)
    if has_infra:
        findings = [
            f.model_copy(update={"skill_edit_allowed": False})
            if f.skill_edit_allowed
            else f
            for f in findings
        ]

    findings.sort(key=lambda f: _PRIORITY_ORDER[f.error_class])
    unique_tuples, raw_cnt, uniq_cnt, dedup_ratio = deduplicate_root_causes(findings)

    primary = findings[0] if findings else None
    skill_allowed = False if has_infra else (primary.skill_edit_allowed if primary else True)
    return AttributionReport(
        run_id=run_rec.run_id,
        primary_error_class=primary.error_class if primary else None,
        skill_edit_allowed=skill_allowed,
        owner=primary.owner if primary else "none",
        findings=findings,
        unique_root_causes=unique_tuples,
        raw_finding_count=raw_cnt,
        unique_root_cause_count=uniq_cnt,
        dedup_reduction_ratio=dedup_ratio,
    )
