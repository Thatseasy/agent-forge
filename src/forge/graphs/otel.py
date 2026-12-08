"""OTel-GenAI span normalizer, 3-role MCP provenance, PII scrubbing, and ~2.7K diagnostic index."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from typing import Any, Literal

from pydantic import BaseModel, Field

from forge.config import estimate_tokens
from forge.graphs.models import McpProvenance
from forge.graphs.store import RunStateStore
from forge.sanitize.redactor import PiiSanitizer


class NormalizedCacheUsage(BaseModel):
    """Canonical token & prompt-cache usage metrics across OpenTelemetry GenAI conventions."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_write_input_tokens: int = 0
    cache_hit_rate: float = 0.0


class OtelGenAiSpan(BaseModel):
    """Normalized OTel-GenAI span (`invoke_workflow`->`invoke_agent`->`chat`->`execute_tool`)."""

    span_id: str
    parent_span_id: str = ""
    trace_id: str = ""
    operation_name: Literal["invoke_workflow", "invoke_agent", "chat", "execute_tool"]
    span_kind: Literal["INTERNAL", "CLIENT"] = "INTERNAL"
    conversation_id: str = ""
    node_id: str = ""
    tool_name: str = ""
    mcp_method_name: str = ""
    mcp_session_id: str = ""
    mcp_protocol_version: str = ""
    mcp_provenance: McpProvenance = Field(default_factory=McpProvenance)
    cache_usage: NormalizedCacheUsage = Field(default_factory=NormalizedCacheUsage)
    status_code: Literal["OK", "ERROR"] = "OK"
    error_message: str = ""
    input_messages: str = ""
    tool_call_arguments: str = ""
    blob_uri: str = ""
    receipt_id: str = ""
    duration_ms: float = 0.0


class DiagnosticActionEntry(BaseModel):
    """Compact linked action entry inside `DiagnosticCaseIndex`."""

    node_id: str
    tool_name: str
    status: str
    receipt_id: str = ""
    blob_uri: str = ""
    summary: str = ""


class DiagnosticCaseIndex(BaseModel):
    """Losslessly linked ~2.7K-token diagnostic index pointing to raw `blob://` & receipts."""

    run_id: str
    unit: str
    phase: str
    completed: bool
    ect_verdicts: dict[str, str] = Field(default_factory=dict)
    tool_redundancy_rate: float = 0.0
    cache_hit_rate: float = 0.0
    actions: list[DiagnosticActionEntry] = Field(default_factory=list)
    blob_refs: list[str] = Field(default_factory=list)
    receipt_ids: list[str] = Field(default_factory=list)
    estimated_tokens: int = 0


def _to_int(val: Any) -> int:
    try:
        return max(0, int(val))
    except (TypeError, ValueError):
        return 0


def _scrub_optional_payload(raw_val: Any, sanitizer: PiiSanitizer) -> str:
    if raw_val is None or raw_val == "":
        return ""
    if isinstance(raw_val, str):
        text = raw_val
    else:
        text = json.dumps(raw_val, ensure_ascii=False, sort_keys=True)
    cleaned, _ = sanitizer.sanitize_text(text)
    return cleaned


def normalize_otel_span(
    raw_span: dict[str, Any],
    *,
    sanitizer: PiiSanitizer | None = None,
) -> OtelGenAiSpan:
    """Normalize a raw OTel-GenAI span dict (cache_write/cache_creation, 3-role MCP, PII)."""
    attrs_raw = raw_span.get("attributes")
    attrs: dict[str, Any] = attrs_raw if isinstance(attrs_raw, dict) else dict(raw_span)

    op_raw = str(
        attrs.get("gen_ai.operation.name")
        or raw_span.get("operation_name")
        or raw_span.get("name")
        or "execute_tool"
    ).strip()
    if op_raw not in {"invoke_workflow", "invoke_agent", "chat", "execute_tool"}:
        op_raw = "execute_tool"

    kind_raw = str(raw_span.get("span_kind") or raw_span.get("kind") or "INTERNAL").upper()
    span_kind: Literal["INTERNAL", "CLIENT"] = "CLIENT" if kind_raw == "CLIENT" else "INTERNAL"

    in_tok = _to_int(attrs.get("gen_ai.usage.input_tokens"))
    out_tok = _to_int(attrs.get("gen_ai.usage.output_tokens"))
    cache_read = _to_int(attrs.get("gen_ai.usage.cache_read.input_tokens"))
    cache_write_raw = attrs.get("gen_ai.usage.cache_write.input_tokens")
    if cache_write_raw is None:
        cache_write_raw = attrs.get("gen_ai.usage.cache_creation.input_tokens")
    cache_write = _to_int(cache_write_raw)

    denom = in_tok + cache_read + cache_write
    hit_rate = round(cache_read / denom, 4) if denom > 0 else 0.0

    raw_prov = attrs.get("mcp.provenance") or raw_span.get("mcp_provenance")
    prov_dict = raw_prov if isinstance(raw_prov, dict) else {}
    mcp_prov = McpProvenance(
        initiator_span_id=str(
            prov_dict.get("initiator_span_id")
            or attrs.get("mcp.initiator_span_id")
            or raw_span.get("parent_span_id")
            or ""
        ),
        executor_call_id=str(
            prov_dict.get("executor_call_id")
            or attrs.get("mcp.executor_call_id")
            or raw_span.get("span_id")
            or ""
        ),
        receiver_node_id=str(
            prov_dict.get("receiver_node_id")
            or attrs.get("mcp.receiver_node_id")
            or attrs.get("forge.node_id")
            or ""
        ),
        cache_coalesced=bool(
            prov_dict.get("cache_coalesced") or attrs.get("mcp.cache_coalesced") or False
        ),
    )

    active_sanitizer = sanitizer or PiiSanitizer()
    input_msgs = _scrub_optional_payload(
        attrs.get("gen_ai.input.messages") or raw_span.get("input_messages"),
        active_sanitizer,
    )
    tool_args = _scrub_optional_payload(
        attrs.get("gen_ai.tool.call.arguments") or raw_span.get("tool_call_arguments"),
        active_sanitizer,
    )

    status_raw = str(raw_span.get("status_code") or attrs.get("status_code") or "OK").upper()
    status_code: Literal["OK", "ERROR"] = "ERROR" if status_raw == "ERROR" else "OK"

    return OtelGenAiSpan(
        span_id=str(raw_span.get("span_id") or attrs.get("span_id") or ""),
        parent_span_id=str(raw_span.get("parent_span_id") or attrs.get("parent_span_id") or ""),
        trace_id=str(raw_span.get("trace_id") or attrs.get("trace_id") or ""),
        operation_name=op_raw,  # type: ignore[arg-type]
        span_kind=span_kind,
        conversation_id=str(
            attrs.get("gen_ai.conversation.id") or raw_span.get("conversation_id") or ""
        ),
        node_id=str(
            attrs.get("forge.node_id") or raw_span.get("node_id") or mcp_prov.receiver_node_id
        ),
        tool_name=str(attrs.get("gen_ai.tool.name") or raw_span.get("tool_name") or ""),
        mcp_method_name=str(
            attrs.get("mcp.method.name") or raw_span.get("mcp_method_name") or ""
        ),
        mcp_session_id=str(attrs.get("mcp.session.id") or raw_span.get("mcp_session_id") or ""),
        mcp_protocol_version=str(
            attrs.get("mcp.protocol.version") or raw_span.get("mcp_protocol_version") or ""
        ),
        mcp_provenance=mcp_prov,
        cache_usage=NormalizedCacheUsage(
            input_tokens=in_tok,
            output_tokens=out_tok,
            cache_read_input_tokens=cache_read,
            cache_write_input_tokens=cache_write,
            cache_hit_rate=hit_rate,
        ),
        status_code=status_code,
        error_message=str(raw_span.get("error_message") or attrs.get("error.message") or ""),
        input_messages=input_msgs,
        tool_call_arguments=tool_args,
        blob_uri=str(attrs.get("forge.blob_uri") or raw_span.get("blob_uri") or ""),
        receipt_id=str(attrs.get("forge.receipt_id") or raw_span.get("receipt_id") or ""),
        duration_ms=float(raw_span.get("duration_ms") or 0.0),
    )


def build_diagnostic_case_index(
    store: RunStateStore,
    spans: Sequence[OtelGenAiSpan] | None = None,
    *,
    max_tokens: int = 2700,
) -> DiagnosticCaseIndex:
    """Build a compact (`<= 2700` tokens) linked index pointing to raw receipts & `blob://`."""
    run_rec = store.get_run()
    wave_nodes = store.list_wave_nodes()
    receipts = store.list_ect_receipts()

    ect_verdicts: dict[str, str] = {n.node_id: str(n.status) for n in wave_nodes}
    blob_refs: list[str] = []
    seen_blobs: set[str] = set()
    receipt_ids: list[str] = []
    actions: list[DiagnosticActionEntry] = []

    call_sigs: list[str] = []
    for r in receipts:
        receipt_ids.append(r.receipt_id)
        if r.blob_uri and r.blob_uri not in seen_blobs:
            seen_blobs.add(r.blob_uri)
            blob_refs.append(r.blob_uri)
        sig = hashlib.sha256(f"{r.node_id}:{r.tool}:{r.args_sha256}".encode()).hexdigest()
        call_sigs.append(sig)
        actions.append(
            DiagnosticActionEntry(
                node_id=r.node_id,
                tool_name=r.tool,
                status="validated" if r.validated else "unvalidated",
                receipt_id=r.receipt_id,
                blob_uri=r.blob_uri,
                summary=f"scope={r.scope}",
            )
        )

    total_in = 0
    total_cache_read = 0
    total_cache_write = 0
    for sp in spans or ():
        total_in += sp.cache_usage.input_tokens
        total_cache_read += sp.cache_usage.cache_read_input_tokens
        total_cache_write += sp.cache_usage.cache_write_input_tokens
        if sp.blob_uri and sp.blob_uri not in seen_blobs:
            seen_blobs.add(sp.blob_uri)
            blob_refs.append(sp.blob_uri)
        if sp.operation_name == "execute_tool":
            sig = hashlib.sha256(
                f"{sp.node_id}:{sp.tool_name}:{sp.tool_call_arguments}".encode()
            ).hexdigest()
            call_sigs.append(sig)
            actions.append(
                DiagnosticActionEntry(
                    node_id=sp.node_id,
                    tool_name=sp.tool_name or sp.mcp_method_name,
                    status=sp.status_code,
                    receipt_id=sp.receipt_id,
                    blob_uri=sp.blob_uri,
                    summary=sp.error_message[:80] if sp.error_message else sp.operation_name,
                )
            )

    redundancy_rate = (
        round((len(call_sigs) - len(set(call_sigs))) / len(call_sigs), 4) if call_sigs else 0.0
    )
    denom = total_in + total_cache_read + total_cache_write
    cache_hit_rate = round(total_cache_read / denom, 4) if denom > 0 else 0.0

    index = DiagnosticCaseIndex(
        run_id=run_rec.run_id,
        unit=run_rec.unit,
        phase=run_rec.phase,
        completed=run_rec.completed,
        ect_verdicts=ect_verdicts,
        tool_redundancy_rate=redundancy_rate,
        cache_hit_rate=cache_hit_rate,
        actions=actions,
        blob_refs=blob_refs,
        receipt_ids=receipt_ids,
        estimated_tokens=0,
    )

    # Enforce <= max_tokens budget by trimming tail actions while preserving blob_refs & receipts
    while True:
        toks = estimate_tokens(json.dumps(index.model_dump(mode="json"), ensure_ascii=False))
        if toks <= max_tokens or not index.actions:
            index.estimated_tokens = toks
            break
        keep = max(0, len(index.actions) // 2)
        index.actions = index.actions[:keep]

    return index
