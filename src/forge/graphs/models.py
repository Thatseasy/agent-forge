"""Strict Pydantic v2 data contracts for the declarative Agent-Graph control plane."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

GRAPH_SCHEMA_VERSION: Literal["agent-forge.graph/v1"] = "agent-forge.graph/v1"
STATE_SCHEMA_VERSION: Literal["agent-forge.state/v1"] = "agent-forge.state/v1"
MAX_CONTEXT_TOKENS_HARD_LIMIT = 90_000
MAX_PARALLEL_WORKERS_LIMIT = 4

ALLOWED_ECT_TRANSFORMS: frozenset[str] = frozenset(
    {
        "identity",
        "set_union",
        "exact_bool_true",
        "numeric_sum",
        "numeric_count",
        "top_k",
        "all_null",
    }
)

EctTransformName = Literal[
    "identity",
    "set_union",
    "exact_bool_true",
    "numeric_sum",
    "numeric_count",
    "top_k",
    "all_null",
]
WaveNodeStatus = Literal[
    "PENDING",
    "RUNNING",
    "ECT_VERIFIED",
    "FAILED",
    "INDETERMINATE_TIMEOUT",
]
IdempotencyStatus = Literal["RELEASING", "COMMITTED", "COMPENSATED"]


class ToolOutputFitPolicy(BaseModel):
    """Deterministic truncation and spill policy for large tool outputs."""

    model_config = ConfigDict(extra="forbid")

    char_limit_first: int = Field(default=8192, gt=0)
    line_limit_after: int = Field(default=200, gt=0)
    strategy: Literal["head_tail"] = "head_tail"
    spill_to_git_blob: bool = True


class PrefixCachePolicy(BaseModel):
    """Static-superset prefix cache & context ceiling policy (<= 90k tokens)."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["static_superset_plus_late_suffix"] = "static_superset_plus_late_suffix"
    cache_key_template: str = "{unit}:{graph_sha12}:{node_id}"
    ttl_tier: Literal["5m", "1h"] = "5m"
    max_context_tokens: int = Field(default=80000, gt=0)
    tool_output_fit: ToolOutputFitPolicy = Field(default_factory=ToolOutputFitPolicy)


class ContextAdapterConfig(BaseModel):
    """Declared context adapter configuration for deterministic prompt assembly."""

    model_config = ConfigDict(extra="forbid")

    kind: str = "file_tree"
    source: str = ""
    max_tokens: int = Field(default=4000, ge=0, le=MAX_CONTEXT_TOKENS_HARD_LIMIT)
    required: bool = False
    archetype: str = ""
    risk_class: Literal["low", "medium", "high"] = "medium"
    primary_data_source: str = ""
    optimization_target: str = ""
    rubric_ref: str = ""
    priorities: list[str] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list)


class WorktreeIsolationSpec(BaseModel):
    """Git worktree isolation and merge-tree pre-flight settings for a wave."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    use_relative_paths: bool = True
    disable_worktree_config_ext: bool = True
    base_ref_mode: Literal["committed_head_only"] = "committed_head_only"
    staging_ref_pattern: str = "refs/harness/waves/{run_id}/{wave_id}/{node_id}"
    pre_merge_check: Literal["git_merge_tree_write_tree"] = "git_merge_tree_write_tree"


class WaveSpec(BaseModel):
    """Execution wave containing sequential or bounded-parallel nodes."""

    model_config = ConfigDict(extra="forbid")

    id: str
    execution: Literal["sequential", "parallel"] = "sequential"
    max_parallel: int = Field(default=1, ge=1)
    join_policy: Literal["wait_all_with_partial_preservation"] = (
        "wait_all_with_partial_preservation"
    )
    worktree_isolation: WorktreeIsolationSpec = Field(default_factory=WorktreeIsolationSpec)
    nodes: list[str] = Field(min_length=1)
    depends_on: list[str] = Field(default_factory=list)


class CompensationSpec(BaseModel):
    """Compensation metadata required for COMPENSABLE side-effect nodes."""

    model_config = ConfigDict(extra="forbid")

    strategy: str
    action: str
    timeout_sec: int = Field(default=60, gt=0)


class TagOutSpec(BaseModel):
    """Positive tool allowlisting and late-bound redirect policy (rules L1-L4)."""

    model_config = ConfigDict(extra="forbid")

    allowed_tools: list[str] = Field(default_factory=list)
    runtime_enforce_hook: bool = True
    late_bound_redirect: str = ""


class EctSlotSpec(BaseModel):
    """Required Evidence-Completion-Theorem (ECT) output slot definition."""

    model_config = ConfigDict(extra="forbid")

    name: str
    evidence_tool: str
    transform: EctTransformName = "identity"
    scope: str = "node"
    top_k: int | None = Field(default=None, ge=1)
    description: str = ""


class EctContractSpec(BaseModel):
    """Strict ECT edge contract attached to a graph node."""

    model_config = ConfigDict(extra="forbid")

    required_slots: list[EctSlotSpec] = Field(default_factory=list)
    allow_extra_slots: Literal[False] = False
    on_ect_reject: Literal[
        "continue_with_feedback",
        "retry_node",
        "fail_node",
        "escalate_human",
    ] = "continue_with_feedback"


class RetryPolicySpec(BaseModel):
    """Bounded retry and indeterminate-timeout reconciliation policy."""

    model_config = ConfigDict(extra="forbid")

    max_attempts: int = Field(default=2, ge=1, le=10)
    on_timeout: Literal["mark_indeterminate_and_reconcile"] = "mark_indeterminate_and_reconcile"
    on_exhausted: Literal[
        "preserve_siblings_and_escalate",
        "fail_wave",
        "mark_failed",
    ] = "preserve_siblings_and_escalate"


class GraphNodeSpec(BaseModel):
    """Declarative specification for a single agent or deterministic gate node."""

    model_config = ConfigDict(extra="forbid")

    runner: Literal["native_coding_agent", "python_deterministic_gate"]
    backend: Literal[
        "antigravity_cli",
        "claude_code",
        "codex_cli",
        "direct_api",
        "local_python",
    ]
    model: str | None = None
    model_tier: Literal["frontier", "lower_tier"] = "lower_tier"
    scaffolding: Literal["freehand_perimeter", "structured"] = "structured"
    max_turns: int = Field(default=8, ge=1)
    timeout_sec: int = Field(default=300, gt=0)
    owned_paths: list[str] = Field(default_factory=list)
    side_effect_class: Literal["PURE", "COMPENSABLE", "IRREVERSIBLE_GATED"] = "PURE"
    compensation: CompensationSpec | None = None
    idempotency_key_template: str | None = None
    tagout: TagOutSpec = Field(default_factory=TagOutSpec)
    ect_contract: EctContractSpec = Field(default_factory=EctContractSpec)
    retry: RetryPolicySpec = Field(default_factory=RetryPolicySpec)
    goal_gate: bool = False
    steps: list[str] = Field(default_factory=list)
    depends_on: list[str] = Field(default_factory=list)


class GraphManifest(BaseModel):
    """Top-level `graph.yaml` manifest (`agent-forge.graph/v1`)."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["agent-forge.graph/v1"] = GRAPH_SCHEMA_VERSION
    unit: str
    git_namespace: str = "refs/harness/runs"
    prefix_cache_policy: PrefixCachePolicy = Field(default_factory=PrefixCachePolicy)
    context_adapters: dict[str, ContextAdapterConfig] = Field(default_factory=dict)
    waves: list[WaveSpec] = Field(min_length=1)
    nodes: dict[str, GraphNodeSpec] = Field(min_length=1)

    @classmethod
    def load(cls, path: Path) -> GraphManifest:
        """Load and strictly validate a `graph.yaml` manifest from disk."""
        if not path.is_file():
            raise FileNotFoundError(f"Missing graph.yaml at {path}")
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        if raw is None:
            raw = {}
        return cls.model_validate(raw)


class GraphValidationResult(BaseModel):
    """Deterministic validation result for a `GraphManifest`."""

    valid: bool
    descriptor_sha256: str = ""
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    wave_count: int = 0
    node_count: int = 0


class PreflightFinding(BaseModel):
    """Single check result emitted by `run_graph_preflight`."""

    check_id: str
    severity: Literal["ok", "warning", "error"]
    message: str
    remediation: str = ""
    fixed: bool = False


class PreflightReport(BaseModel):
    """Aggregated pre-flight doctor report for a target git repository."""

    target_repo: str
    ok: bool
    git_version: str = ""
    ref_backend: str = ""
    findings: list[PreflightFinding] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    fixes_applied: list[str] = Field(default_factory=list)


class SkillStateModel(BaseModel):
    """Structured `SKILL.state` snapshot maintained via O(1) JSON-Merge patches."""

    model_config = ConfigDict(extra="forbid")

    known_facts: dict[str, Any] = Field(default_factory=dict)
    open_tasks: dict[str, Any] = Field(default_factory=dict)
    completed_nodes: dict[str, Any] = Field(default_factory=dict)
    constraints: dict[str, Any] = Field(default_factory=dict)


class McpProvenance(BaseModel):
    """Provenance metadata attached to an ECT evidence receipt."""

    initiator_span_id: str = ""
    executor_call_id: str = ""
    receiver_node_id: str = ""
    cache_coalesced: bool = False


class EctReceipt(BaseModel):
    """Immutable evidence ledger entry (`E_t`) stored in `ect_receipts`."""

    receipt_id: str
    node_id: str
    tool: str
    args_sha256: str
    response_sha256: str
    blob_uri: str = ""
    payload: Any = None
    mcp_provenance: McpProvenance = Field(default_factory=McpProvenance)
    validated: bool = True
    scope: str = "node"
    created_at: str = ""


class EctClaim(BaseModel):
    """Single slot claim submitted inside an `EctCertificate` (`C_t`)."""

    slot: str
    value: Any
    evidence_ids: list[str] = Field(default_factory=list)
    evidence_tool: str
    transform: str
    scope: str = "node"
    top_k: int | None = None


class EctCertificate(BaseModel):
    """Completion certificate `C_t` verified deterministically by `verify_ect_certificate`."""

    certificate_id: str = ""
    node_id: str
    graph_descriptor_sha256: str
    normalized_ledger_sha256: str
    claims: list[EctClaim] = Field(default_factory=list)


class EctVerdict(BaseModel):
    """Structured 5-stage verification verdict."""

    verdict: Literal["complete", "continue"]
    reason_codes: list[str] = Field(default_factory=list)
    details: list[str] = Field(default_factory=list)


class RunRecord(BaseModel):
    """Persisted top-level run metadata row in `runs`."""

    run_id: str
    unit: str
    graph_descriptor_sha256: str
    objective: str
    context_contract: dict[str, Any] = Field(default_factory=dict)
    phase: str
    base_commit_sha: str
    completed: bool = False
    created_at: str
    updated_at: str


class WaveNodeRecord(BaseModel):
    """Persisted node execution state row in `wave_nodes`."""

    run_id: str
    wave_id: str
    node_id: str
    status: WaveNodeStatus = "PENDING"
    attempt: int = 0
    idempotency_key: str = ""
    staging_ref: str = ""
    commit_sha: str = ""
    worktree_path: str = ""
    worktree_cleaned: bool = False
    error_class: str = ""
    reconcile_action: str = ""
    updated_at: str


class IdempotencyRecord(BaseModel):
    """Persisted boundary deduplication entry in `idempotency_ledger`."""

    idempotency_key: str
    run_id: str
    wave_id: str
    node_id: str
    attempt: int
    params_sha256: str = ""
    status: IdempotencyStatus = "RELEASING"
    created_at: str
    updated_at: str


class RollbackMetadataRecord(BaseModel):
    """Persisted rollback pointer and pending compensation metadata."""

    run_id: str
    last_clean_git_ref: str = ""
    compensations_pending: list[str] = Field(default_factory=list)
    trace_bundle_ref: str = ""
    updated_at: str = ""


class StateExportV1(BaseModel):
    """Atomic `state.json` export contract (`agent-forge.state/v1`)."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["agent-forge.state/v1"] = STATE_SCHEMA_VERSION
    run: RunRecord
    skill_state: SkillStateModel
    wave_nodes: list[WaveNodeRecord]
    idempotency_ledger: list[IdempotencyRecord]
    rollback_metadata: RollbackMetadataRecord


class WorktreeHandle(BaseModel):
    """Active isolated worktree descriptor for a single node attempt."""

    run_id: str
    wave_id: str
    node_id: str
    attempt: int
    idempotency_key: str
    worktree_path: str
    base_commit_sha: str
    relative_paths_used: bool


class ReconcileResult(BaseModel):
    """Outcome of reconciling an `INDETERMINATE_TIMEOUT` node before retry."""

    run_id: str
    wave_id: str
    node_id: str
    previous_attempt: int
    stale_locks_removed: list[str] = Field(default_factory=list)
    abandoned_ref: str = ""
    idempotency_compensated: str = ""
    ready_for_retry: bool = True


class MergeTreeResult(BaseModel):
    """Result of in-memory `git merge-tree --write-tree` conflict inspection."""

    ok: bool
    tree_sha: str = ""
    conflicts: list[str] = Field(default_factory=list)
    detail: str = ""


class IntegrationResult(BaseModel):
    """Result of Wave-3 disposable integration branch assembly and test execution."""

    ok: bool
    integration_ref: str = ""
    integration_commit_sha: str = ""
    merge_tree: MergeTreeResult
    test_returncode: int | None = None
    test_output: str = ""
