"""Stateless pre-flight context routing (`decide()`) and condition-filtered tacit fragments."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from forge.fs_safe import assert_contained
from forge.graphs.models import ContextAdapterConfig, GraphManifest


class ContextContract(BaseModel):
    """Typed context contract resolved deterministically before Wave 1."""

    model_config = ConfigDict(extra="forbid")

    archetype: str
    risk_class: Literal["low", "medium", "high"] = "medium"
    primary_data_source: str = ""
    optimization_target: str = ""
    matched_adapter_ref: str = ""
    rubric_ref: str = ""
    priorities: list[str] = Field(default_factory=list)
    signals_matched: list[str] = Field(default_factory=list)


class TacitFragment(BaseModel):
    """Condition-filtered tacit knowledge fragment (`units/<domain>/domain/tacit_fragments/`)."""

    model_config = ConfigDict(extra="forbid")

    id: str
    trigger_cue: str
    operating_envelope: dict[str, Any] = Field(default_factory=dict)
    exclusions: dict[str, Any] = Field(default_factory=dict)
    heuristic: str
    counter_explanation: str = ""
    provenance: str = ""
    peer_reviewed: bool = False


class TacitFilterResult(BaseModel):
    """Outcome of strict envelope/exclusion filtering plus Epistemic Vigilance check."""

    matched: list[TacitFragment] = Field(default_factory=list)
    rejected_ids: dict[str, str] = Field(default_factory=dict)
    epistemic_vigilance_escalation: bool = False
    escalation_reasons: list[str] = Field(default_factory=list)


_HIGH_RISK_SIGNALS = (
    "production",
    "migration",
    "drop table",
    "delete",
    "payment",
    "billing",
    "auth",
    "security",
    "credential",
    "irreversible",
)
_LOW_RISK_SIGNALS = ("readme", "docs", "docstring", "typo", "comment", "formatting")


def _infer_risk_class(objective: str, explicit: str | None, default_risk: str) -> Literal[
    "low", "medium", "high"
]:
    if explicit in {"low", "medium", "high"}:
        return explicit  # type: ignore[return-value]
    low_obj = objective.lower()
    if any(sig in low_obj for sig in _HIGH_RISK_SIGNALS):
        return "high"
    if any(sig in low_obj for sig in _LOW_RISK_SIGNALS):
        return "low"
    if default_risk in {"low", "medium", "high"}:
        return default_risk  # type: ignore[return-value]
    return "medium"


def _score_adapter(
    name: str,
    adapter: ContextAdapterConfig,
    objective_tokens: set[str],
    objective_lower: str,
) -> tuple[int, list[str]]:
    signals: list[str] = []
    score = 0
    for kw in adapter.keywords:
        kw_low = kw.strip().lower()
        if not kw_low:
            continue
        if kw_low in objective_tokens or (len(kw_low) > 2 and kw_low in objective_lower):
            score += 2
            signals.append(kw_low)
    arch_low = (adapter.archetype or name).strip().lower()
    if arch_low and arch_low in objective_lower:
        score += 3
        signals.append(arch_low)
    return score, signals


def decide_context_contract(
    manifest: GraphManifest,
    *,
    objective: str,
    archetype: str | None = None,
    risk_class: str | None = None,
    unit_dir: Path | None = None,
) -> ContextContract:
    """Statelessly classify `objective` + hints into a `ContextContract` and verify `rubric_ref`."""
    adapters = manifest.context_adapters
    explicit_arch = (archetype or "").strip()

    matched_name = ""
    matched_adapter: ContextAdapterConfig | None = None
    matched_signals: list[str] = []

    if explicit_arch:
        if explicit_arch in adapters:
            matched_name = explicit_arch
            matched_adapter = adapters[explicit_arch]
            matched_signals = [f"explicit:{explicit_arch}"]
        else:
            for name, cfg in adapters.items():
                if cfg.archetype == explicit_arch:
                    matched_name = name
                    matched_adapter = cfg
                    matched_signals = [f"explicit:{explicit_arch}"]
                    break

    if matched_adapter is None and adapters:
        obj_lower = objective.lower()
        obj_tokens = set(re.findall(r"[a-z0-9_-]+", obj_lower))
        best_score = -1
        for name, cfg in adapters.items():
            score, signals = _score_adapter(name, cfg, obj_tokens, obj_lower)
            if score > best_score or (score == best_score and cfg.required and matched_adapter):
                best_score = score
                matched_name = name
                matched_adapter = cfg
                matched_signals = signals

        if best_score <= 0:
            for name, cfg in adapters.items():
                if cfg.required:
                    matched_name = name
                    matched_adapter = cfg
                    break
            if matched_adapter is None:
                matched_name, matched_adapter = next(iter(adapters.items()))

    resolved_arch = explicit_arch or (
        (matched_adapter.archetype or matched_name) if matched_adapter else "default"
    )
    resolved_risk = _infer_risk_class(
        objective,
        risk_class,
        matched_adapter.risk_class if matched_adapter else "medium",
    )

    rubric_ref = ""
    if matched_adapter is not None:
        rubric_ref = matched_adapter.rubric_ref or (
            matched_adapter.source if matched_adapter.kind == "rubric" else ""
        )
        if rubric_ref and unit_dir is not None:
            resolved_unit = unit_dir.expanduser().resolve()
            rubric_path = assert_contained(
                resolved_unit / rubric_ref, resolved_unit, allow_equal=False
            )
            if not rubric_path.is_file():
                raise FileNotFoundError(
                    f"Context adapter {matched_name!r} rubric_ref missing: {rubric_path}"
                )

    return ContextContract(
        archetype=resolved_arch,
        risk_class=resolved_risk,
        primary_data_source=matched_adapter.primary_data_source if matched_adapter else "",
        optimization_target=matched_adapter.optimization_target if matched_adapter else "",
        matched_adapter_ref=matched_name,
        rubric_ref=rubric_ref,
        priorities=list(matched_adapter.priorities) if matched_adapter else [],
        signals_matched=matched_signals,
    )


def _condition_matches(expected: Any, actual: Any) -> bool:
    if isinstance(expected, list):
        if isinstance(actual, list):
            return bool(set(expected) & set(actual))
        return actual in expected
    if isinstance(actual, list):
        return expected in actual
    return bool(actual == expected)


def _evaluate_fragment(
    frag: TacitFragment,
    context_map: dict[str, Any],
) -> tuple[bool, str, bool]:
    """Return `(accepted, reject_reason, hit_exclusion)` via hard envelope/exclusion rules."""
    envelope_ok = True
    envelope_reason = ""
    for key, expected in frag.operating_envelope.items():
        if key not in context_map:
            envelope_ok = False
            envelope_reason = f"missing_envelope_key:{key}"
            break
        if not _condition_matches(expected, context_map[key]):
            envelope_ok = False
            envelope_reason = f"envelope_mismatch:{key}={context_map[key]!r}!={expected!r}"
            break

    hit_exclusion = False
    exclusion_reason = ""
    for key, forbidden in frag.exclusions.items():
        if key in context_map and _condition_matches(forbidden, context_map[key]):
            hit_exclusion = True
            exclusion_reason = f"exclusion_hit:{key}={context_map[key]!r}"
            break

    if hit_exclusion:
        return False, exclusion_reason, envelope_ok
    if not envelope_ok:
        return False, envelope_reason, False
    return True, "", False


def load_and_filter_tacit_fragments(
    unit_dir: Path,
    contract: ContextContract,
    *,
    extra_context: dict[str, Any] | None = None,
) -> TacitFilterResult:
    """Load `domain/tacit_fragments/` and enforce hard envelope/exclusion filtering first."""
    resolved_unit = unit_dir.expanduser().resolve()
    frag_dir = resolved_unit / "domain" / "tacit_fragments"
    if not frag_dir.is_dir():
        escalation = contract.risk_class == "high"
        reasons = (
            ["high_risk_without_peer_reviewed_tacit_fragments"] if escalation else []
        )
        return TacitFilterResult(
            epistemic_vigilance_escalation=escalation,
            escalation_reasons=reasons,
        )

    context_map: dict[str, Any] = {
        "archetype": contract.archetype,
        "risk_class": contract.risk_class,
        "primary_data_source": contract.primary_data_source,
        "optimization_target": contract.optimization_target,
    }
    if extra_context:
        context_map.update(extra_context)

    all_fragments: list[TacitFragment] = []
    for path in sorted(frag_dir.iterdir()):
        if not path.is_file() or path.suffix.lower() not in {".yaml", ".yml", ".json"}:
            continue
        raw = (
            json.loads(path.read_text(encoding="utf-8"))
            if path.suffix.lower() == ".json"
            else (yaml.safe_load(path.read_text(encoding="utf-8")) or {})
        )
        all_fragments.append(TacitFragment.model_validate(raw))

    matched: list[TacitFragment] = []
    rejected: dict[str, str] = {}
    escalation_reasons: list[str] = []

    for frag in all_fragments:
        accepted, reason, exclusion_after_envelope = _evaluate_fragment(frag, context_map)
        if accepted:
            matched.append(frag)
        else:
            rejected[frag.id] = reason
            if exclusion_after_envelope:
                escalation_reasons.append(f"{frag.id}:{reason}")

    if all_fragments and not matched:
        escalation_reasons.append(
            f"out_of_envelope:no_tacit_fragment_matched_archetype_{contract.archetype}"
        )

    if contract.risk_class == "high" and not any(f.peer_reviewed for f in matched):
        escalation_reasons.append("high_risk_without_peer_reviewed_fragment")

    return TacitFilterResult(
        matched=matched,
        rejected_ids=rejected,
        epistemic_vigilance_escalation=bool(escalation_reasons),
        escalation_reasons=escalation_reasons,
    )


def check_domain_scaffolds(unit_dir: Path, target_repo: Path) -> list[str]:
    """Return relative paths of expected `domain/scaffolds/` stubs missing in `target_repo`."""
    scaffolds_dir = unit_dir.expanduser().resolve() / "domain" / "scaffolds"
    if not scaffolds_dir.is_dir():
        return []
    resolved_target = target_repo.expanduser().resolve()
    missing: list[str] = []
    for cand in sorted(scaffolds_dir.rglob("*")):
        if not cand.is_file():
            continue
        rel = cand.relative_to(scaffolds_dir).as_posix()
        if not (resolved_target / rel).exists():
            missing.append(rel)
    return missing
