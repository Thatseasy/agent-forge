"""5-stage deterministic Evidence-Completion-Theorem (ECT) edge verifier."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Sequence
from typing import Any

from forge.graphs.models import (
    ALLOWED_ECT_TRANSFORMS,
    EctCertificate,
    EctReceipt,
    EctSlotSpec,
    EctVerdict,
)


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def compute_normalized_ledger_sha256(receipts: Sequence[EctReceipt]) -> str:
    """Compute canonical SHA-256 over normalized `ect_receipts` (`E_t`)."""
    normalized_rows = [
        {
            "receipt_id": r.receipt_id,
            "node_id": r.node_id,
            "tool": r.tool,
            "args_sha256": r.args_sha256,
            "response_sha256": r.response_sha256,
            "blob_uri": r.blob_uri,
            "payload": r.payload,
            "mcp_provenance": r.mcp_provenance.model_dump(mode="json"),
            "validated": r.validated,
            "scope": r.scope,
        }
        for r in receipts
    ]
    normalized_rows.sort(key=lambda row: (row["receipt_id"], row["node_id"], row["tool"]))
    return hashlib.sha256(_canonical_json(normalized_rows).encode("utf-8")).hexdigest()


def replay_ect_transform(
    transform: str,
    receipts: Sequence[EctReceipt],
    *,
    top_k: int | None = None,
) -> Any:
    """Deterministically replay a closed, non-executable ECT transform over receipts."""
    if transform not in ALLOWED_ECT_TRANSFORMS:
        raise ValueError(f"Disallowed ECT transform: {transform!r}")
    if not receipts:
        raise ValueError("Cannot replay ECT transform on empty receipt list.")

    if transform == "identity":
        if len(receipts) != 1:
            raise ValueError(f"identity transform requires exactly 1 receipt, got {len(receipts)}")
        return receipts[0].payload

    if transform == "set_union":
        seen: dict[str, Any] = {}
        for receipt in receipts:
            p = receipt.payload
            items = list(p) if isinstance(p, (list, tuple, set)) else ([] if p is None else [p])
            for item in items:
                seen[_canonical_json(item)] = item
        return [seen[k] for k in sorted(seen)]

    if transform == "exact_bool_true":
        return all(r.payload is True for r in receipts)

    if transform == "numeric_sum":
        total_int = 0
        total_float = 0.0
        has_float = False
        for receipt in receipts:
            p = receipt.payload
            if isinstance(p, bool) or not isinstance(p, (int, float)):
                raise ValueError(f"numeric_sum requires int|float payload, got {type(p).__name__}")
            if isinstance(p, float):
                has_float = True
                total_float += p
            else:
                total_int += p
                total_float += float(p)
        return total_float if has_float else total_int

    if transform == "numeric_count":
        if all(isinstance(r.payload, list) for r in receipts):
            return sum(len(r.payload) for r in receipts)
        return len(receipts)

    if transform == "top_k":
        if top_k is None or top_k < 1:
            raise ValueError("top_k transform requires top_k >= 1")
        collected: list[Any] = []
        for receipt in receipts:
            p = receipt.payload
            if isinstance(p, list):
                collected.extend(p)
            elif p is not None:
                collected.append(p)
        return collected[:top_k]

    # transform == "all_null"
    for receipt in receipts:
        if receipt.payload is not None:
            raise ValueError("all_null transform encountered non-null payload")
    return None


def _values_match(transform: str, claimed: Any, replayed: Any) -> bool:
    """Strict type-aware equality check between claimed value and replayed value."""
    if transform == "set_union":
        if not isinstance(claimed, list) or not isinstance(replayed, list):
            return False
        claimed_norm = sorted({_canonical_json(x) for x in claimed})
        replayed_norm = sorted({_canonical_json(x) for x in replayed})
        return claimed_norm == replayed_norm

    if isinstance(claimed, bool) or isinstance(replayed, bool):
        return claimed is replayed

    if isinstance(claimed, (int, float)) and isinstance(replayed, (int, float)):
        if isinstance(claimed, int) and isinstance(replayed, int):
            return claimed == replayed
        return math.isclose(float(claimed), float(replayed), rel_tol=1e-9, abs_tol=1e-12)

    return _canonical_json(claimed) == _canonical_json(replayed)


def verify_ect_certificate(
    certificate: EctCertificate,
    *,
    expected_graph_descriptor_sha256: str,
    required_slots: Sequence[EctSlotSpec],
    ledger_receipts: Sequence[EctReceipt],
    allow_extra_slots: bool = False,
) -> EctVerdict:
    """Execute the 5-stage deterministic ECT edge verification over `C_t` against `E_t`."""
    reason_codes: list[str] = []
    details: list[str] = []

    def _add_reason(code: str, detail: str) -> None:
        if code not in reason_codes:
            reason_codes.append(code)
        details.append(detail)

    # Stage 1: graph_descriptor_sha256 exact match
    if certificate.graph_descriptor_sha256 != expected_graph_descriptor_sha256:
        _add_reason(
            "DESCRIPTOR_SHA256_MISMATCH",
            f"Certificate descriptor {certificate.graph_descriptor_sha256!r} != expected "
            f"{expected_graph_descriptor_sha256!r}.",
        )

    # Stage 2: normalized_ledger_sha256 exact match against E_t
    expected_ledger_sha = compute_normalized_ledger_sha256(ledger_receipts)
    if certificate.normalized_ledger_sha256 != expected_ledger_sha:
        _add_reason(
            "LEDGER_SHA256_MISMATCH",
            f"Certificate ledger hash {certificate.normalized_ledger_sha256!r} != computed "
            f"{expected_ledger_sha!r}.",
        )

    # Stage 3: Slot coverage, uniqueness, and allow_extra_slots enforcement
    slot_map = {s.name: s for s in required_slots}
    claims_by_slot: dict[str, Any] = {}
    for claim in certificate.claims:
        if claim.slot in claims_by_slot:
            _add_reason(
                "DUPLICATE_SLOT_CLAIM",
                f"Duplicate claim submitted for slot {claim.slot!r}.",
            )
        claims_by_slot[claim.slot] = claim

    for req_name in slot_map:
        if req_name not in claims_by_slot:
            _add_reason(
                "MISSING_REQUIRED_SLOT",
                f"Missing required ECT slot claim: {req_name!r}.",
            )

    if not allow_extra_slots:
        for claim in certificate.claims:
            if claim.slot not in slot_map:
                _add_reason(
                    "UNEXPECTED_EXTRA_SLOT",
                    f"Extra ECT slot {claim.slot!r} rejected (allow_extra_slots=False).",
                )

    # Stage 4 & Stage 5: Receipt existence/provenance, transform whitelist, deterministic replay
    receipt_index = {r.receipt_id: r for r in ledger_receipts}
    for claim in certificate.claims:
        slot_spec = slot_map.get(claim.slot)

        if claim.transform not in ALLOWED_ECT_TRANSFORMS:
            _add_reason(
                "DISALLOWED_TRANSFORM",
                f"Slot {claim.slot!r}: transform {claim.transform!r} is not in whitelist.",
            )
            continue

        if slot_spec is not None:
            if claim.transform != slot_spec.transform:
                _add_reason(
                    "TRANSFORM_MISMATCH",
                    f"Slot {claim.slot!r}: transform {claim.transform!r} != required "
                    f"{slot_spec.transform!r}.",
                )
            if claim.evidence_tool != slot_spec.evidence_tool:
                _add_reason(
                    "EVIDENCE_TOOL_MISMATCH",
                    f"Slot {claim.slot!r}: evidence_tool {claim.evidence_tool!r} != required "
                    f"{slot_spec.evidence_tool!r}.",
                )
            if claim.scope != slot_spec.scope:
                _add_reason(
                    "EVIDENCE_SCOPE_MISMATCH",
                    f"Slot {claim.slot!r}: scope {claim.scope!r} != required "
                    f"{slot_spec.scope!r}.",
                )

        if not claim.evidence_ids:
            _add_reason(
                "EMPTY_EVIDENCE_IDS",
                f"Slot {claim.slot!r}: evidence_ids must not be empty.",
            )
            continue

        matched_receipts: list[EctReceipt] = []
        evidence_valid = True
        for eid in claim.evidence_ids:
            receipt = receipt_index.get(eid)
            if receipt is None:
                _add_reason(
                    "UNKNOWN_EVIDENCE_ID",
                    f"Slot {claim.slot!r}: evidence_id {eid!r} not found in ledger E_t.",
                )
                evidence_valid = False
                continue
            if not receipt.validated:
                _add_reason(
                    "UNVALIDATED_EVIDENCE",
                    f"Slot {claim.slot!r}: evidence_id {eid!r} has validated=False.",
                )
                evidence_valid = False
                continue
            if receipt.node_id != certificate.node_id:
                _add_reason(
                    "RECEIPT_NODE_MISMATCH",
                    f"Slot {claim.slot!r}: receipt {eid!r} belongs to node "
                    f"{receipt.node_id!r}, expected {certificate.node_id!r}.",
                )
                evidence_valid = False
                continue
            if receipt.tool != claim.evidence_tool:
                _add_reason(
                    "RECEIPT_TOOL_MISMATCH",
                    f"Slot {claim.slot!r}: receipt {eid!r} tool {receipt.tool!r} != "
                    f"{claim.evidence_tool!r}.",
                )
                evidence_valid = False
                continue
            if receipt.scope != claim.scope:
                _add_reason(
                    "RECEIPT_SCOPE_MISMATCH",
                    f"Slot {claim.slot!r}: receipt {eid!r} scope {receipt.scope!r} != "
                    f"{claim.scope!r}.",
                )
                evidence_valid = False
                continue
            matched_receipts.append(receipt)

        if not evidence_valid or not matched_receipts:
            continue

        # Stage 5: Closed deterministic replay
        top_k_val = slot_spec.top_k if slot_spec is not None else claim.top_k
        try:
            replayed = replay_ect_transform(
                claim.transform,
                matched_receipts,
                top_k=top_k_val,
            )
        except ValueError as exc:
            _add_reason("REPLAY_ERROR", f"Slot {claim.slot!r}: {exc}")
            continue

        if not _values_match(claim.transform, claim.value, replayed):
            _add_reason(
                "REPLAY_VALUE_MISMATCH",
                f"Slot {claim.slot!r}: claimed value {claim.value!r} != replayed {replayed!r}.",
            )

    verdict: str = "complete" if not reason_codes else "continue"
    return EctVerdict(
        verdict="complete" if verdict == "complete" else "continue",
        reason_codes=reason_codes,
        details=details,
    )
