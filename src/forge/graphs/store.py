"""Local-first SQLite-WAL single-writer store for Agent-Graph runs and SKILL.state."""

from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from forge.fs_safe import assert_contained, validate_single_segment
from forge.graphs.ect import verify_ect_certificate
from forge.graphs.models import (
    STATE_SCHEMA_VERSION,
    EctCertificate,
    EctReceipt,
    EctSlotSpec,
    EctVerdict,
    GraphManifest,
    IdempotencyRecord,
    IdempotencyStatus,
    McpProvenance,
    RollbackMetadataRecord,
    RunRecord,
    SkillStateModel,
    StateExportV1,
    WaveNodeRecord,
    WaveNodeStatus,
)
from forge.graphs.validator import compute_graph_descriptor_sha256
from forge.paths import resolve_agent_forge_home

SKILL_STATE_KEYS: frozenset[str] = frozenset(
    {"known_facts", "open_tasks", "completed_nodes", "constraints"}
)

_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS runs (
        run_id TEXT PRIMARY KEY,
        unit TEXT NOT NULL,
        graph_descriptor_sha256 TEXT NOT NULL,
        objective TEXT NOT NULL,
        context_contract TEXT NOT NULL,
        phase TEXT NOT NULL,
        base_commit_sha TEXT NOT NULL,
        completed INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS skill_state_patches (
        patch_id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
        node_id TEXT NOT NULL,
        patch_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS skill_state_current (
        run_id TEXT PRIMARY KEY REFERENCES runs(run_id) ON DELETE CASCADE,
        state_json TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS wave_nodes (
        run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
        wave_id TEXT NOT NULL,
        node_id TEXT NOT NULL,
        status TEXT NOT NULL,
        attempt INTEGER NOT NULL DEFAULT 0,
        idempotency_key TEXT NOT NULL DEFAULT '',
        staging_ref TEXT NOT NULL DEFAULT '',
        commit_sha TEXT NOT NULL DEFAULT '',
        worktree_path TEXT NOT NULL DEFAULT '',
        worktree_cleaned INTEGER NOT NULL DEFAULT 0,
        error_class TEXT NOT NULL DEFAULT '',
        reconcile_action TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL,
        PRIMARY KEY (run_id, node_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS idempotency_ledger (
        idempotency_key TEXT PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
        wave_id TEXT NOT NULL,
        node_id TEXT NOT NULL,
        attempt INTEGER NOT NULL,
        params_sha256 TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ect_receipts (
        receipt_id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
        node_id TEXT NOT NULL,
        tool TEXT NOT NULL,
        args_sha256 TEXT NOT NULL,
        response_sha256 TEXT NOT NULL,
        blob_uri TEXT NOT NULL DEFAULT '',
        payload_json TEXT NOT NULL DEFAULT 'null',
        mcp_provenance TEXT NOT NULL,
        validated INTEGER NOT NULL DEFAULT 1,
        scope TEXT NOT NULL DEFAULT 'node',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ect_certificates (
        certificate_id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
        node_id TEXT NOT NULL,
        graph_descriptor_sha256 TEXT NOT NULL,
        normalized_ledger_sha256 TEXT NOT NULL,
        certificate_json TEXT NOT NULL,
        verdict TEXT NOT NULL,
        reason_codes_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS rollback_metadata (
        run_id TEXT PRIMARY KEY REFERENCES runs(run_id) ON DELETE CASCADE,
        last_clean_git_ref TEXT NOT NULL DEFAULT '',
        compensations_pending TEXT NOT NULL DEFAULT '[]',
        trace_bundle_ref TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL
    )
    """,
)


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _json_merge_patch(target: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """Apply RFC-7396 JSON Merge Patch (`None` deletes keys) recursively."""
    result: dict[str, Any] = dict(target)
    for key, val in patch.items():
        if val is None:
            result.pop(key, None)
        elif isinstance(val, dict) and isinstance(result.get(key), dict):
            result[key] = _json_merge_patch(result[key], val)
        else:
            result[key] = val
    return result


class RunStateStore:
    """Single-writer SQLite-WAL state store under `AGENT_FORGE_HOME/runs/<run_id>/run.sqlite`."""

    def __init__(self, run_id: str, *, home_dir: Path | None = None) -> None:
        self.run_id = validate_single_segment(run_id, label="run_id")
        resolved_home = (home_dir or resolve_agent_forge_home()).expanduser().resolve()
        self.runs_root = resolved_home / "runs"
        self.runs_root.mkdir(parents=True, exist_ok=True)
        self.run_dir = assert_contained(
            self.runs_root / self.run_id, self.runs_root, allow_equal=False
        )
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.run_dir / "run.sqlite"
        self.state_json_path = self.run_dir / "state.json"
        self._ensure_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=10.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextmanager
    def _read_conn(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            for attempt in range(8):
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    break
                except sqlite3.OperationalError as exc:
                    if "locked" in str(exc).lower() and attempt < 7:
                        time.sleep(0.02 * (attempt + 1))
                        continue
                    raise
            try:
                yield conn
            except Exception:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")
        finally:
            conn.close()

    def _ensure_schema(self) -> None:
        with self._write_tx() as conn:
            for stmt in _SCHEMA_STATEMENTS:
                conn.execute(stmt)

    def init_run(
        self,
        manifest: GraphManifest,
        *,
        objective: str,
        base_commit_sha: str,
        context_contract: dict[str, Any] | None = None,
        initial_skill_state: SkillStateModel | None = None,
        last_clean_git_ref: str = "",
    ) -> RunRecord:
        """Initialize `runs`, `wave_nodes`, `skill_state_current`, and `rollback_metadata`."""
        now = _utc_now_iso()
        descriptor_sha = compute_graph_descriptor_sha256(manifest)
        contract_json = json.dumps(context_contract or {}, sort_keys=True, ensure_ascii=False)
        skill_state = initial_skill_state or SkillStateModel()
        skill_json = json.dumps(skill_state.model_dump(mode="json"), ensure_ascii=False)
        clean_ref = last_clean_git_ref or base_commit_sha

        with self._write_tx() as conn:
            conn.execute(
                """
                INSERT INTO runs (
                    run_id, unit, graph_descriptor_sha256, objective, context_contract,
                    phase, base_commit_sha, completed, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    self.run_id,
                    manifest.unit,
                    descriptor_sha,
                    objective,
                    contract_json,
                    "initialized",
                    base_commit_sha,
                    now,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO skill_state_current (run_id, state_json, updated_at)
                VALUES (?, ?, ?)
                """,
                (self.run_id, skill_json, now),
            )
            conn.execute(
                """
                INSERT INTO rollback_metadata (
                    run_id, last_clean_git_ref, compensations_pending,
                    trace_bundle_ref, updated_at
                ) VALUES (?, ?, '[]', '', ?)
                """,
                (self.run_id, clean_ref, now),
            )
            for wave in manifest.waves:
                for nid in wave.nodes:
                    conn.execute(
                        """
                        INSERT INTO wave_nodes (
                            run_id, wave_id, node_id, status, attempt,
                            idempotency_key, staging_ref, commit_sha, worktree_path,
                            worktree_cleaned, error_class, reconcile_action, updated_at
                        ) VALUES (?, ?, ?, 'PENDING', 0, '', '', '', '', 0, '', '', ?)
                        """,
                        (self.run_id, wave.id, nid, now),
                    )
        return self.get_run()

    def get_run(self) -> RunRecord:
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM runs WHERE run_id = ?",
                (self.run_id,),
            ).fetchone()
        if row is None:
            raise KeyError(f"Run {self.run_id!r} not found in {self.db_path}")
        return RunRecord(
            run_id=str(row["run_id"]),
            unit=str(row["unit"]),
            graph_descriptor_sha256=str(row["graph_descriptor_sha256"]),
            objective=str(row["objective"]),
            context_contract=json.loads(str(row["context_contract"])),
            phase=str(row["phase"]),
            base_commit_sha=str(row["base_commit_sha"]),
            completed=bool(row["completed"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    def update_run_phase(self, phase: str, *, completed: bool | None = None) -> RunRecord:
        now = _utc_now_iso()
        with self._write_tx() as conn:
            if completed is None:
                cur = conn.execute(
                    "UPDATE runs SET phase = ?, updated_at = ? WHERE run_id = ?",
                    (phase, now, self.run_id),
                )
            else:
                cur = conn.execute(
                    "UPDATE runs SET phase = ?, completed = ?, updated_at = ? WHERE run_id = ?",
                    (phase, 1 if completed else 0, now, self.run_id),
                )
            if cur.rowcount == 0:
                raise KeyError(f"Run {self.run_id!r} not found.")
        return self.get_run()

    def get_skill_state(self) -> SkillStateModel:
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT state_json FROM skill_state_current WHERE run_id = ?",
                (self.run_id,),
            ).fetchone()
        if row is None:
            raise KeyError(f"SKILL.state not initialized for run {self.run_id!r}")
        return SkillStateModel.model_validate(json.loads(str(row["state_json"])))

    def apply_skill_state_patch(self, node_id: str, patch: dict[str, Any]) -> SkillStateModel:
        """Apply an O(1) JSON-Merge patch (`null` deletes keys) under strict schema validation."""
        if not isinstance(patch, dict):
            raise ValueError("SKILL.state patch must be a dict.")
        unknown = set(patch) - SKILL_STATE_KEYS
        if unknown:
            raise ValueError(
                f"Invalid SKILL.state top-level keys {sorted(unknown)}; "
                f"allowed: {sorted(SKILL_STATE_KEYS)}"
            )
        for key, section in patch.items():
            if section is not None and not isinstance(section, dict):
                raise ValueError(f"SKILL.state section {key!r} must be a dict or null.")

        now = _utc_now_iso()
        patch_json = json.dumps(patch, ensure_ascii=False)
        with self._write_tx() as conn:
            row = conn.execute(
                "SELECT state_json FROM skill_state_current WHERE run_id = ?",
                (self.run_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"SKILL.state not initialized for run {self.run_id!r}")
            current = json.loads(str(row["state_json"]))
            merged = _json_merge_patch(current, patch)
            for k in SKILL_STATE_KEYS:
                if k not in merged or merged[k] is None:
                    merged[k] = {}
            validated = SkillStateModel.model_validate(merged)
            conn.execute(
                """
                INSERT INTO skill_state_patches (run_id, node_id, patch_json, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (self.run_id, node_id, patch_json, now),
            )
            state_out = json.dumps(validated.model_dump(mode="json"), ensure_ascii=False)
            conn.execute(
                """
                UPDATE skill_state_current SET state_json = ?, updated_at = ?
                WHERE run_id = ?
                """,
                (state_out, now, self.run_id),
            )
        return validated

    @staticmethod
    def _row_to_wave_node(row: sqlite3.Row) -> WaveNodeRecord:
        return WaveNodeRecord(
            run_id=str(row["run_id"]),
            wave_id=str(row["wave_id"]),
            node_id=str(row["node_id"]),
            status=str(row["status"]),  # type: ignore[arg-type]
            attempt=int(row["attempt"]),
            idempotency_key=str(row["idempotency_key"]),
            staging_ref=str(row["staging_ref"]),
            commit_sha=str(row["commit_sha"]),
            worktree_path=str(row["worktree_path"]),
            worktree_cleaned=bool(row["worktree_cleaned"]),
            error_class=str(row["error_class"]),
            reconcile_action=str(row["reconcile_action"]),
            updated_at=str(row["updated_at"]),
        )

    def get_wave_node(self, node_id: str) -> WaveNodeRecord:
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM wave_nodes WHERE run_id = ? AND node_id = ?",
                (self.run_id, node_id),
            ).fetchone()
        if row is None:
            raise KeyError(f"Wave node {node_id!r} not found in run {self.run_id!r}")
        return self._row_to_wave_node(row)

    def list_wave_nodes(self, wave_id: str | None = None) -> list[WaveNodeRecord]:
        with self._read_conn() as conn:
            if wave_id is None:
                rows = conn.execute(
                    "SELECT * FROM wave_nodes WHERE run_id = ? ORDER BY wave_id, node_id",
                    (self.run_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM wave_nodes WHERE run_id = ? AND wave_id = ?
                    ORDER BY node_id
                    """,
                    (self.run_id, wave_id),
                ).fetchall()
        return [self._row_to_wave_node(r) for r in rows]

    def update_wave_node(
        self,
        node_id: str,
        *,
        status: WaveNodeStatus | None = None,
        attempt: int | None = None,
        idempotency_key: str | None = None,
        staging_ref: str | None = None,
        commit_sha: str | None = None,
        worktree_path: str | None = None,
        worktree_cleaned: bool | None = None,
        error_class: str | None = None,
        reconcile_action: str | None = None,
    ) -> WaveNodeRecord:
        """Update wave node fields; direct transition to `ECT_VERIFIED` is forbidden."""
        if status == "ECT_VERIFIED":
            raise ValueError(
                "Direct transition to 'ECT_VERIFIED' is forbidden; use "
                "submit_and_verify_ect_certificate()."
            )

        now = _utc_now_iso()
        with self._write_tx() as conn:
            row = conn.execute(
                "SELECT * FROM wave_nodes WHERE run_id = ? AND node_id = ?",
                (self.run_id, node_id),
            ).fetchone()
            if row is None:
                raise KeyError(f"Wave node {node_id!r} not found in run {self.run_id!r}")
            current = self._row_to_wave_node(row)
            conn.execute(
                """
                UPDATE wave_nodes SET
                    status = ?,
                    attempt = ?,
                    idempotency_key = ?,
                    staging_ref = ?,
                    commit_sha = ?,
                    worktree_path = ?,
                    worktree_cleaned = ?,
                    error_class = ?,
                    reconcile_action = ?,
                    updated_at = ?
                WHERE run_id = ? AND node_id = ?
                """,
                (
                    status if status is not None else current.status,
                    attempt if attempt is not None else current.attempt,
                    idempotency_key if idempotency_key is not None else current.idempotency_key,
                    staging_ref if staging_ref is not None else current.staging_ref,
                    commit_sha if commit_sha is not None else current.commit_sha,
                    worktree_path if worktree_path is not None else current.worktree_path,
                    int(
                        worktree_cleaned
                        if worktree_cleaned is not None
                        else current.worktree_cleaned
                    ),
                    error_class if error_class is not None else current.error_class,
                    reconcile_action if reconcile_action is not None else current.reconcile_action,
                    now,
                    self.run_id,
                    node_id,
                ),
            )
        return self.get_wave_node(node_id)

    @staticmethod
    def _row_to_idem(row: sqlite3.Row) -> IdempotencyRecord:
        return IdempotencyRecord(
            idempotency_key=str(row["idempotency_key"]),
            run_id=str(row["run_id"]),
            wave_id=str(row["wave_id"]),
            node_id=str(row["node_id"]),
            attempt=int(row["attempt"]),
            params_sha256=str(row["params_sha256"]),
            status=str(row["status"]),  # type: ignore[arg-type]
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    def reserve_idempotency_key(
        self,
        wave_id: str,
        node_id: str,
        attempt: int,
        *,
        params_sha256: str = "",
    ) -> IdempotencyRecord:
        """Insert or return existing idempotency ledger record (`RELEASING`)."""
        idem_key = f"{self.run_id}:{wave_id}:{node_id}:attempt-{attempt}"
        now = _utc_now_iso()
        with self._write_tx() as conn:
            existing = conn.execute(
                "SELECT * FROM idempotency_ledger WHERE idempotency_key = ?",
                (idem_key,),
            ).fetchone()
            if existing is not None:
                return self._row_to_idem(existing)
            conn.execute(
                """
                INSERT INTO idempotency_ledger (
                    idempotency_key, run_id, wave_id, node_id, attempt,
                    params_sha256, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'RELEASING', ?, ?)
                """,
                (idem_key, self.run_id, wave_id, node_id, attempt, params_sha256, now, now),
            )
        rec = self.get_idempotency_entry(idem_key)
        if rec is None:
            raise RuntimeError(f"Failed to persist idempotency key {idem_key!r}")
        return rec

    def update_idempotency_status(
        self,
        idempotency_key: str,
        status: IdempotencyStatus,
    ) -> IdempotencyRecord:
        now = _utc_now_iso()
        with self._write_tx() as conn:
            cur = conn.execute(
                """
                UPDATE idempotency_ledger SET status = ?, updated_at = ?
                WHERE idempotency_key = ? AND run_id = ?
                """,
                (status, now, idempotency_key, self.run_id),
            )
            if cur.rowcount == 0:
                raise KeyError(f"Idempotency key {idempotency_key!r} not found.")
        rec = self.get_idempotency_entry(idempotency_key)
        if rec is None:
            raise KeyError(f"Idempotency key {idempotency_key!r} disappeared.")
        return rec

    def get_idempotency_entry(self, idempotency_key: str) -> IdempotencyRecord | None:
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM idempotency_ledger WHERE idempotency_key = ? AND run_id = ?",
                (idempotency_key, self.run_id),
            ).fetchone()
        return self._row_to_idem(row) if row is not None else None

    def list_idempotency_entries(self) -> list[IdempotencyRecord]:
        with self._read_conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM idempotency_ledger WHERE run_id = ?
                ORDER BY created_at, idempotency_key
                """,
                (self.run_id,),
            ).fetchall()
        return [self._row_to_idem(r) for r in rows]

    def append_ect_receipt(self, receipt: EctReceipt) -> EctReceipt:
        """Append an immutable evidence receipt to `ect_receipts` (`E_t`)."""
        created = receipt.created_at or _utc_now_iso()
        prov_json = json.dumps(receipt.mcp_provenance.model_dump(mode="json"), ensure_ascii=False)
        payload_json = json.dumps(receipt.payload, ensure_ascii=False)
        with self._write_tx() as conn:
            conn.execute(
                """
                INSERT INTO ect_receipts (
                    receipt_id, run_id, node_id, tool, args_sha256, response_sha256,
                    blob_uri, payload_json, mcp_provenance, validated, scope, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt.receipt_id,
                    self.run_id,
                    receipt.node_id,
                    receipt.tool,
                    receipt.args_sha256,
                    receipt.response_sha256,
                    receipt.blob_uri,
                    payload_json,
                    prov_json,
                    1 if receipt.validated else 0,
                    receipt.scope,
                    created,
                ),
            )
        return receipt.model_copy(update={"created_at": created})

    def list_ect_receipts(self, node_id: str | None = None) -> list[EctReceipt]:
        with self._read_conn() as conn:
            if node_id is None:
                rows = conn.execute(
                    "SELECT * FROM ect_receipts WHERE run_id = ? ORDER BY created_at, receipt_id",
                    (self.run_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM ect_receipts WHERE run_id = ? AND node_id = ?
                    ORDER BY created_at, receipt_id
                    """,
                    (self.run_id, node_id),
                ).fetchall()
        result: list[EctReceipt] = []
        for row in rows:
            result.append(
                EctReceipt(
                    receipt_id=str(row["receipt_id"]),
                    node_id=str(row["node_id"]),
                    tool=str(row["tool"]),
                    args_sha256=str(row["args_sha256"]),
                    response_sha256=str(row["response_sha256"]),
                    blob_uri=str(row["blob_uri"]),
                    payload=json.loads(str(row["payload_json"])),
                    mcp_provenance=McpProvenance.model_validate(
                        json.loads(str(row["mcp_provenance"]))
                    ),
                    validated=bool(row["validated"]),
                    scope=str(row["scope"]),
                    created_at=str(row["created_at"]),
                )
            )
        return result

    def submit_and_verify_ect_certificate(
        self,
        certificate: EctCertificate,
        *,
        required_slots: Sequence[EctSlotSpec],
        allow_extra_slots: bool = False,
    ) -> EctVerdict:
        """Run 5-stage ECT verification; transition node to `ECT_VERIFIED` only on `complete`."""
        run_rec = self.get_run()
        receipts = self.list_ect_receipts(node_id=certificate.node_id)
        verdict = verify_ect_certificate(
            certificate,
            expected_graph_descriptor_sha256=run_rec.graph_descriptor_sha256,
            required_slots=required_slots,
            ledger_receipts=receipts,
            allow_extra_slots=allow_extra_slots,
        )

        cert_id = certificate.certificate_id or f"cert-{uuid.uuid4().hex[:12]}"
        now = _utc_now_iso()
        cert_json = json.dumps(certificate.model_dump(mode="json"), ensure_ascii=False)
        reasons_json = json.dumps(verdict.reason_codes, ensure_ascii=False)

        with self._write_tx() as conn:
            conn.execute(
                """
                INSERT INTO ect_certificates (
                    certificate_id, run_id, node_id, graph_descriptor_sha256,
                    normalized_ledger_sha256, certificate_json, verdict,
                    reason_codes_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cert_id,
                    self.run_id,
                    certificate.node_id,
                    certificate.graph_descriptor_sha256,
                    certificate.normalized_ledger_sha256,
                    cert_json,
                    verdict.verdict,
                    reasons_json,
                    now,
                ),
            )
            if verdict.verdict == "complete":
                cur = conn.execute(
                    """
                    UPDATE wave_nodes SET status = 'ECT_VERIFIED', updated_at = ?
                    WHERE run_id = ? AND node_id = ?
                    """,
                    (now, self.run_id, certificate.node_id),
                )
                if cur.rowcount == 0:
                    raise KeyError(
                        f"Wave node {certificate.node_id!r} not found in run {self.run_id!r}"
                    )
        return verdict

    def get_rollback_metadata(self) -> RollbackMetadataRecord:
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM rollback_metadata WHERE run_id = ?",
                (self.run_id,),
            ).fetchone()
        if row is None:
            raise KeyError(f"Rollback metadata not found for run {self.run_id!r}")
        return RollbackMetadataRecord(
            run_id=str(row["run_id"]),
            last_clean_git_ref=str(row["last_clean_git_ref"]),
            compensations_pending=json.loads(str(row["compensations_pending"])),
            trace_bundle_ref=str(row["trace_bundle_ref"]),
            updated_at=str(row["updated_at"]),
        )

    def update_rollback_metadata(
        self,
        *,
        last_clean_git_ref: str | None = None,
        compensations_pending: list[str] | None = None,
        trace_bundle_ref: str | None = None,
    ) -> RollbackMetadataRecord:
        now = _utc_now_iso()
        with self._write_tx() as conn:
            row = conn.execute(
                "SELECT * FROM rollback_metadata WHERE run_id = ?",
                (self.run_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Rollback metadata not found for run {self.run_id!r}")
            cur_ref = str(row["last_clean_git_ref"])
            cur_comp = json.loads(str(row["compensations_pending"]))
            cur_trace = str(row["trace_bundle_ref"])
            conn.execute(
                """
                UPDATE rollback_metadata SET
                    last_clean_git_ref = ?,
                    compensations_pending = ?,
                    trace_bundle_ref = ?,
                    updated_at = ?
                WHERE run_id = ?
                """,
                (
                    last_clean_git_ref if last_clean_git_ref is not None else cur_ref,
                    json.dumps(
                        compensations_pending if compensations_pending is not None else cur_comp,
                        ensure_ascii=False,
                    ),
                    trace_bundle_ref if trace_bundle_ref is not None else cur_trace,
                    now,
                    self.run_id,
                ),
            )
        return self.get_rollback_metadata()

    def export_state_json(self) -> Path:
        """Atomically export `agent-forge.state/v1` to `state.json` (UTF-8 no BOM, LF)."""
        export_doc = StateExportV1(
            schema_version=STATE_SCHEMA_VERSION,
            run=self.get_run(),
            skill_state=self.get_skill_state(),
            wave_nodes=self.list_wave_nodes(),
            idempotency_ledger=self.list_idempotency_entries(),
            rollback_metadata=self.get_rollback_metadata(),
        )
        payload = (
            json.dumps(export_doc.model_dump(mode="json"), indent=2, ensure_ascii=False)
            .replace("\r\n", "\n")
            .replace("\r", "\n")
            + "\n"
        )
        tmp_path = self.run_dir / f".state.json.tmp-{uuid.uuid4().hex[:8]}"
        try:
            with open(tmp_path, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, self.state_json_path)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise
        return self.state_json_path
