"""Shared orchestration operations for Slim-MCP (`forge_workspace`/`forge_eval`) and CLI."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

from forge.config import ForgeConfig, write_json_utf8_lf
from forge.graphs.compiler import CompiledNodeBriefing, compile_wave_briefings
from forge.graphs.context import ContextContract, decide_context_contract
from forge.graphs.models import (
    EctCertificate,
    EctReceipt,
    GraphManifest,
    WaveNodeRecord,
)
from forge.graphs.preflight import run_graph_preflight
from forge.graphs.proc import run_managed_process
from forge.graphs.store import RunStateStore
from forge.graphs.validator import load_and_validate_graph
from forge.graphs.worktree_wave import WorktreeWaveManager


def _resolve_unit_dir(graph_path: Path) -> Path | None:
    parent = graph_path.expanduser().resolve().parent
    if (parent / "domain").is_dir() or (parent / "unit.yaml").is_file():
        return parent
    return None


def _load_manifest_and_contract(
    store: RunStateStore,
) -> tuple[GraphManifest, ContextContract, Path | None, Path | None]:
    run_rec = store.get_run()
    cc = run_rec.context_contract
    raw_graph = str(cc.get("graph_path") or "").strip()
    if not raw_graph:
        raise ValueError(f"Run {store.run_id!r} missing context_contract.graph_path.")
    manifest = GraphManifest.load(Path(raw_graph))
    raw_unit = str(cc.get("unit_dir") or "").strip()
    unit_dir = Path(raw_unit).expanduser().resolve() if raw_unit else _resolve_unit_dir(
        Path(raw_graph)
    )
    raw_repo = str(cc.get("target_repo") or "").strip()
    target_repo = Path(raw_repo).expanduser().resolve() if raw_repo else None
    raw_contract = cc.get("contract")
    if isinstance(raw_contract, dict) and raw_contract:
        contract = ContextContract.model_validate(raw_contract)
    else:
        contract = decide_context_contract(manifest, objective=run_rec.objective, unit_dir=unit_dir)
    return manifest, contract, unit_dir, target_repo


def graph_init_run(
    cfg: ForgeConfig,
    *,
    graph_path: Path,
    target_repo: Path,
    objective: str,
    archetype: str = "",
    risk_class: str = "",
    run_id: str = "",
) -> dict[str, Any]:
    """Validate graph, run preflight, decide context contract, and initialize SQLite-WAL run."""
    resolved_graph = graph_path.expanduser().resolve()
    manifest, val_res = load_and_validate_graph(resolved_graph)
    if manifest is None or not val_res.valid:
        raise ValueError("Graph validation failed: " + "; ".join(val_res.errors))

    resolved_target = target_repo.expanduser().resolve()
    preflight = run_graph_preflight(resolved_target, fix=False)
    if not preflight.ok:
        raise RuntimeError("Graph preflight failed: " + "; ".join(preflight.errors))

    head_proc = run_managed_process(
        ["git", "-c", "core.fsmonitor=false", "rev-parse", "HEAD"],
        cwd=resolved_target,
        timeout=15.0,
    )
    if head_proc.returncode != 0 or not head_proc.stdout.strip():
        raise RuntimeError(f"Unable to resolve HEAD in {resolved_target}")

    unit_dir = _resolve_unit_dir(resolved_graph)
    contract = decide_context_contract(
        manifest,
        objective=objective,
        archetype=archetype or None,
        risk_class=risk_class or None,
        unit_dir=unit_dir,
    )
    resolved_run_id = run_id.strip() or f"run-{uuid.uuid4().hex[:12]}"
    store = RunStateStore(resolved_run_id, home_dir=cfg.home_dir)
    run_rec = store.init_run(
        manifest,
        objective=objective,
        base_commit_sha=head_proc.stdout.strip(),
        context_contract={
            "graph_path": str(resolved_graph),
            "unit_dir": str(unit_dir) if unit_dir else "",
            "target_repo": str(resolved_target),
            "archetype": contract.archetype,
            "contract": contract.model_dump(mode="json"),
        },
    )
    state_path = store.export_state_json()
    return {
        "run": run_rec.model_dump(mode="json"),
        "contract": contract.model_dump(mode="json"),
        "descriptor_sha256": val_res.descriptor_sha256,
        "state_json": str(state_path),
        "sqlite_db": str(store.db_path),
    }


def graph_plan_next_wave(
    cfg: ForgeConfig,
    *,
    run_id: str,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Select the next open wave, provision worktrees if needed, and compile node briefings."""
    store = RunStateStore(run_id, home_dir=cfg.home_dir)
    run_rec = store.get_run()
    manifest, contract, unit_dir, target_repo = _load_manifest_and_contract(store)
    nodes_by_id = {n.node_id: n for n in store.list_wave_nodes()}

    target_wave = None
    open_node_ids: list[str] = []
    for wave in manifest.waves:
        pending = [
            nid for nid in wave.nodes if nodes_by_id[nid].status != "ECT_VERIFIED"
        ]
        if pending:
            target_wave = wave
            open_node_ids = pending
            break

    if target_wave is None:
        store.update_run_phase("completed", completed=True)
        state_path = store.export_state_json()
        return {
            "run_id": store.run_id,
            "done": True,
            "wave_id": "",
            "briefings": [],
            "briefings_path": "",
            "state_json": str(state_path),
        }

    worktrees_by_node: dict[str, Path] = {}
    if (
        target_wave.execution == "parallel"
        and target_wave.worktree_isolation.enabled
        and not dry_run
        and target_repo is not None
    ):
        mgr = WorktreeWaveManager(target_repo, store)
        for nid in open_node_ids:
            n_rec = nodes_by_id[nid]
            if n_rec.worktree_path and Path(n_rec.worktree_path).is_dir():
                worktrees_by_node[nid] = Path(n_rec.worktree_path)
            elif n_rec.status == "PENDING":
                handle = mgr.create_node_worktree(target_wave.id, nid)
                worktrees_by_node[nid] = Path(handle.worktree_path)

    briefings: list[CompiledNodeBriefing] = compile_wave_briefings(
        manifest,
        run_id=store.run_id,
        wave_id=target_wave.id,
        node_ids=open_node_ids,
        objective=run_rec.objective,
        skill_state=store.get_skill_state(),
        contract=contract,
        unit_dir=unit_dir,
        target_repo=target_repo,
        worktrees_by_node=worktrees_by_node,
        home_dir=cfg.home_dir,
    )
    store.update_run_phase(f"wave:{target_wave.id}")
    briefings_path = store.run_dir / f"wave_{target_wave.id}_briefings.json"
    write_json_utf8_lf(briefings_path, [b.model_dump(mode="json") for b in briefings])
    state_path = store.export_state_json()
    return {
        "run_id": store.run_id,
        "done": False,
        "wave_id": target_wave.id,
        "execution": target_wave.execution,
        "node_ids": open_node_ids,
        "briefings": [b.model_dump(mode="json") for b in briefings],
        "briefings_path": str(briefings_path),
        "state_json": str(state_path),
    }


def graph_apply_state_patch(
    cfg: ForgeConfig,
    *,
    run_id: str,
    node_id: str,
    patch: dict[str, Any],
    receipt_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Apply an O(1) `SKILL.state` JSON-Merge patch and optional ECT receipt atomically."""
    store = RunStateStore(run_id, home_dir=cfg.home_dir)
    updated_state = store.apply_skill_state_patch(node_id, patch)
    recorded_receipt: dict[str, Any] | None = None
    if receipt_data is not None:
        receipt = EctReceipt.model_validate(receipt_data)
        stored_r = store.append_ect_receipt(receipt)
        recorded_receipt = stored_r.model_dump(mode="json")
    state_path = store.export_state_json()
    return {
        "run_id": store.run_id,
        "node_id": node_id,
        "skill_state": updated_state.model_dump(mode="json"),
        "receipt": recorded_receipt,
        "state_json": str(state_path),
    }


def graph_submit_ect(
    cfg: ForgeConfig,
    *,
    run_id: str,
    certificate: EctCertificate,
    allow_extra_slots: bool = False,
) -> dict[str, Any]:
    """Verify an ECT certificate via 5-stage gate, preserve staging ref, and check merge-tree."""
    store = RunStateStore(run_id, home_dir=cfg.home_dir)
    run_rec = store.get_run()
    manifest, _, _, target_repo = _load_manifest_and_contract(store)
    if certificate.node_id not in manifest.nodes:
        raise KeyError(f"Unknown node_id {certificate.node_id!r} in graph.")

    node_spec = manifest.nodes[certificate.node_id]
    node_rec = store.get_wave_node(certificate.node_id)
    verdict = store.submit_and_verify_ect_certificate(
        certificate,
        required_slots=node_spec.ect_contract.required_slots,
        allow_extra_slots=allow_extra_slots,
    )

    staging_ref = ""
    merge_tree_res: dict[str, Any] | None = None
    if verdict.verdict == "complete":
        manifest_file = store.run_dir / "manifests" / f"{certificate.node_id}.json"
        if manifest_file.is_file():
            mdata = json.loads(manifest_file.read_text(encoding="utf-8"))
            if isinstance(mdata, dict):
                mdata["ect_verified"] = True
                write_json_utf8_lf(manifest_file, mdata)

        if target_repo is not None and node_rec.worktree_path and Path(
            node_rec.worktree_path
        ).is_dir():
            mgr = WorktreeWaveManager(target_repo, store)
            staging_ref = mgr.preserve_node_commit(node_rec.wave_id, certificate.node_id)

        wave_nodes = store.list_wave_nodes(wave_id=node_rec.wave_id)
        if target_repo is not None and all(n.status == "ECT_VERIFIED" for n in wave_nodes):
            refs = [n.staging_ref for n in wave_nodes if n.staging_ref]
            if refs:
                mt = WorktreeWaveManager(target_repo, store).check_merge_tree(
                    run_rec.base_commit_sha, refs
                )
                merge_tree_res = mt.model_dump(mode="json")

    state_path = store.export_state_json()
    return {
        "run_id": store.run_id,
        "node_id": certificate.node_id,
        "verdict": verdict.model_dump(mode="json"),
        "staging_ref": staging_ref,
        "merge_tree": merge_tree_res,
        "state_json": str(state_path),
    }


def graph_resume_run(
    cfg: ForgeConfig,
    *,
    run_id: str,
) -> dict[str, Any]:
    """Skip `ECT_VERIFIED` nodes, reconcile `INDETERMINATE_TIMEOUT` nodes, and return open work."""
    store = RunStateStore(run_id, home_dir=cfg.home_dir)
    _, _, _, target_repo = _load_manifest_and_contract(store)
    all_nodes: list[WaveNodeRecord] = store.list_wave_nodes()

    skipped_verified: list[str] = []
    reconciled: list[dict[str, Any]] = []
    remaining_nodes: list[str] = []

    mgr = WorktreeWaveManager(target_repo, store) if target_repo is not None else None
    for node in all_nodes:
        if node.status == "ECT_VERIFIED":
            skipped_verified.append(node.node_id)
            continue
        if node.status == "INDETERMINATE_TIMEOUT":
            if mgr is not None:
                rec = mgr.reconcile_indeterminate_node(node.wave_id, node.node_id)
                reconciled.append(rec.model_dump(mode="json"))
            else:
                store.update_wave_node(
                    node.node_id,
                    status="PENDING",
                    reconcile_action="reconciled_without_repo",
                )
        remaining_nodes.append(node.node_id)

    state_path = store.export_state_json()
    return {
        "run_id": store.run_id,
        "skipped_verified": skipped_verified,
        "reconciled": reconciled,
        "remaining_nodes": remaining_nodes,
        "state_json": str(state_path),
    }
