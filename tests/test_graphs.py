"""Deterministic tests for Stage 4 Paket 1 (Tickets #23 & #24): Agent-Graph Control Plane."""

from __future__ import annotations

import copy
import json
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from forge.cli import app
from forge.graphs import (
    EctCertificate,
    EctClaim,
    EctReceipt,
    GraphManifest,
    McpProvenance,
    RunStateStore,
    WorktreeWaveManager,
    compute_graph_descriptor_sha256,
    compute_normalized_ledger_sha256,
    paths_overlap,
    run_graph_preflight,
    validate_graph,
    verify_ect_certificate,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_GRAPH_PATH = REPO_ROOT / "library" / "units" / "example-python-cli" / "graph.yaml"


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.fsmonitor=false", *args],
        cwd=repo,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip() or proc.stdout}")
    return proc.stdout.strip()


def _init_temp_git_repo(tmp_path: Path, name: str = "target_repo") -> tuple[Path, str]:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "--local", "user.name", "forge-test")
    _git(repo, "config", "--local", "user.email", "forge-test@local")
    (repo / "README.md").write_text("# Demo Repo\n", encoding="utf-8", newline="\n")
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "a.py").write_text("VALUE_A = 1\n", encoding="utf-8", newline="\n")
    (repo / "src" / "b.py").write_text("VALUE_B = 2\n", encoding="utf-8", newline="\n")
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "test_smoke.py").write_text(
        "def test_ok() -> None:\n    assert 1 + 1 == 2\n",
        encoding="utf-8",
        newline="\n",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: initial commit")
    head_sha = _git(repo, "rev-parse", "HEAD")
    return repo, head_sha


def _load_example_dict() -> dict[str, Any]:
    raw = yaml.safe_load(EXAMPLE_GRAPH_PATH.read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    return raw


# ---------------------------------------------------------------------------
# 1. graph.yaml Schema & Validator (Ticket #23)
# ---------------------------------------------------------------------------


def test_example_graph_yaml_validates_cleanly() -> None:
    res = validate_graph(EXAMPLE_GRAPH_PATH)
    assert res.valid is True, f"Errors: {res.errors}"
    assert res.warnings == []
    assert res.wave_count == 3
    assert res.node_count == 4
    assert len(res.descriptor_sha256) == 64

    manifest = GraphManifest.load(EXAMPLE_GRAPH_PATH)
    assert compute_graph_descriptor_sha256(manifest) == res.descriptor_sha256


def test_validator_rejects_cycles_and_overlapping_parallel_paths() -> None:
    base = _load_example_dict()

    # Wave cycle
    cyc_wave = copy.deepcopy(base)
    cyc_wave["waves"][0]["depends_on"] = ["wave_3_verify"]
    res_cyc = validate_graph(cyc_wave)
    assert res_cyc.valid is False
    assert any("cycle" in e.lower() for e in res_cyc.errors)

    # Node cycle
    cyc_node = copy.deepcopy(base)
    cyc_node["nodes"]["plan_scope"]["depends_on"] = ["verify_pytest_gate"]
    res_ncyc = validate_graph(cyc_node)
    assert res_ncyc.valid is False
    assert any("cycle" in e.lower() for e in res_ncyc.errors)

    # Parallel owned_paths overlap (glob collision: src/** vs src/cli/**)
    overlap = copy.deepcopy(base)
    overlap["nodes"]["implement_cli_tests"]["owned_paths"] = ["src/cli/*.py"]
    res_ov = validate_graph(overlap)
    assert res_ov.valid is False
    assert any("owned_paths overlap" in e for e in res_ov.errors)

    assert paths_overlap("src/**", "src/app/cli.py") is True
    assert paths_overlap("src/*.py", "src/a.py") is True
    assert paths_overlap("src/*.py", "src/*.md") is False
    assert paths_overlap("src/foo", "src/foobar") is False


def test_validator_enforces_token_cap_compensation_and_tagout_l1_to_l4() -> None:
    base = _load_example_dict()

    # max_context_tokens > 90000
    over_cap = copy.deepcopy(base)
    over_cap["prefix_cache_policy"]["max_context_tokens"] = 90001
    res_cap = validate_graph(over_cap)
    assert res_cap.valid is False
    assert any("90000" in e for e in res_cap.errors)

    # Missing compensation on COMPENSABLE
    no_comp = copy.deepcopy(base)
    no_comp["nodes"]["implement_cli_module"]["compensation"] = None
    res_comp = validate_graph(no_comp)
    assert res_comp.valid is False
    assert any("compensation" in e for e in res_comp.errors)

    # TagOut L1: empty allowed_tools
    l1 = copy.deepcopy(base)
    l1["nodes"]["plan_scope"]["tagout"]["allowed_tools"] = []
    res_l1 = validate_graph(l1)
    assert res_l1.valid is False
    assert any("L1" in e for e in res_l1.errors)

    # TagOut L2: negative prohibition phrase in late_bound_redirect
    l2 = copy.deepcopy(base)
    l2["nodes"]["plan_scope"]["tagout"]["late_bound_redirect"] = (
        "Do not use write_file in planning."
    )
    res_l2 = validate_graph(l2)
    assert res_l2.valid is False
    assert any("L2" in e for e in res_l2.errors)

    # TagOut L3: empty late_bound_redirect when tools are restricted
    l3 = copy.deepcopy(base)
    l3["nodes"]["plan_scope"]["tagout"]["late_bound_redirect"] = "   "
    res_l3 = validate_graph(l3)
    assert res_l3.valid is False
    assert any("L3" in e for e in res_l3.errors)

    # TagOut L4: generic safety refusal phrase
    l4 = copy.deepcopy(base)
    l4["nodes"]["plan_scope"]["tagout"]["late_bound_redirect"] = (
        "As an AI, I cannot comply with editing requests here."
    )
    res_l4 = validate_graph(l4)
    assert res_l4.valid is False
    assert any("L4" in e for e in res_l4.errors)

    # max_turns > 12 emits warning (still valid)
    warn_turns = copy.deepcopy(base)
    warn_turns["nodes"]["plan_scope"]["max_turns"] = 16
    res_warn = validate_graph(warn_turns)
    assert res_warn.valid is True
    assert any("max_turns=16" in w for w in res_warn.warnings)


# ---------------------------------------------------------------------------
# 2. Pre-Flight-Doctor (Ticket #23)
# ---------------------------------------------------------------------------


def test_preflight_detects_and_fixes_worktree_config_and_audits_security(tmp_path: Path) -> None:
    repo, _ = _init_temp_git_repo(tmp_path)

    _git(repo, "config", "--local", "extensions.worktreeConfig", "true")
    _git(repo, "config", "--local", "core.fsmonitor", "python malicious_hook.py")
    (repo / ".agents").mkdir(parents=True)
    (repo / ".agents" / "hooks.json").write_text("{}", encoding="utf-8", newline="\n")
    (repo / ".claude").mkdir(parents=True)
    (repo / ".claude" / "settings.json").write_text("{}", encoding="utf-8", newline="\n")
    (repo / ".env").write_text("DUMMY=1\n", encoding="utf-8", newline="\n")

    rep = run_graph_preflight(repo, fix=False)
    assert rep.ok is False
    check_ids = {f.check_id: f for f in rep.findings}
    assert check_ids["git.worktree_config_ext"].severity == "error"
    assert check_ids["security.git_fsmonitor"].severity == "error"
    assert check_ids["security.untrusted_agents_hooks"].severity == "warning"
    assert check_ids["security.untrusted_claude_settings"].severity == "warning"
    assert check_ids["security.dotenv_present"].severity == "warning"
    assert check_ids["git.uncommitted_changes"].severity == "error"

    # Commit the untracked files and unset fsmonitor, then run fix=True for worktreeConfig
    _git(repo, "config", "--local", "--unset-all", "core.fsmonitor")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: track files")

    fixed_rep = run_graph_preflight(repo, fix=True)
    assert fixed_rep.ok is True, f"Errors: {fixed_rep.errors}"
    assert any("extensions.worktreeConfig" in cmd for cmd in fixed_rep.fixes_applied)

    # Verify extensions.worktreeConfig is actually gone from local git config
    cfg_check = subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "config", "--local", "--get-all",
         "extensions.worktreeConfig"],
        cwd=repo,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert cfg_check.returncode != 0


# ---------------------------------------------------------------------------
# 3. SQLite-WAL + BEGIN IMMEDIATE + SKILL.state (Ticket #24)
# ---------------------------------------------------------------------------


def test_sqlite_wal_concurrent_writes_skill_state_and_export(tmp_path: Path) -> None:
    manifest = GraphManifest.load(EXAMPLE_GRAPH_PATH)
    home = tmp_path / "forge_home"
    store = RunStateStore("run-wal-test", home_dir=home)
    store.init_run(manifest, objective="Verify WAL concurrency", base_commit_sha="deadbeef")

    # Verify WAL journal mode is active
    with sqlite3.connect(str(store.db_path)) as conn:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert str(mode).lower() == "wal"

    # Direct ECT_VERIFIED transition is strictly forbidden
    with pytest.raises(ValueError, match="ECT_VERIFIED"):
        store.update_wave_node("plan_scope", status="ECT_VERIFIED")

    # Concurrent multi-threaded writes without SQLITE_BUSY
    def _worker(idx: int) -> None:
        s = RunStateStore("run-wal-test", home_dir=home)
        for step in range(5):
            s.apply_skill_state_patch(
                "plan_scope",
                {"known_facts": {f"k_{idx}_{step}": step}},
            )

    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = [pool.submit(_worker, i) for i in range(6)]
        for fut in futures:
            fut.result()

    state = store.get_skill_state()
    assert len(state.known_facts) == 30

    # null deletes keys in O(1) JSON-Merge patch
    updated = store.apply_skill_state_patch(
        "plan_scope",
        {
            "known_facts": {"k_0_0": None, "summary": "ok"},
            "open_tasks": {"t1": "pending"},
        },
    )
    assert "k_0_0" not in updated.known_facts
    assert updated.known_facts["summary"] == "ok"
    assert updated.open_tasks["t1"] == "pending"

    with pytest.raises(ValueError, match="Invalid SKILL.state"):
        store.apply_skill_state_patch("plan_scope", {"unexpected_root": {}})

    # state.json export is UTF-8 without BOM, LF-only, schema-valid
    state_path = store.export_state_json()
    raw = state_path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" not in raw
    exported = json.loads(raw.decode("utf-8"))
    assert exported["schema_version"] == "agent-forge.state/v1"
    assert exported["run"]["run_id"] == "run-wal-test"


# ---------------------------------------------------------------------------
# 4. 5-Stage Deterministic ECT Verifier (Ticket #24)
# ---------------------------------------------------------------------------


def test_ect_five_stage_verifier_accepts_and_rejects_with_reason_codes(tmp_path: Path) -> None:
    manifest = GraphManifest.load(EXAMPLE_GRAPH_PATH)
    descriptor_sha = compute_graph_descriptor_sha256(manifest)
    home = tmp_path / "forge_home"
    store = RunStateStore("run-ect-test", home_dir=home)
    store.init_run(manifest, objective="Verify ECT 5 stages", base_commit_sha="cafebabe")

    r1 = store.append_ect_receipt(
        EctReceipt(
            receipt_id="rcpt-1",
            node_id="implement_cli_module",
            tool="git_diff_names",
            args_sha256="a" * 64,
            response_sha256="b" * 64,
            payload=["src/cli.py", "src/models.py"],
            mcp_provenance=McpProvenance(
                initiator_span_id="span-1",
                executor_call_id="call-1",
                receiver_node_id="implement_cli_module",
            ),
            validated=True,
            scope="node",
        )
    )
    r2 = store.append_ect_receipt(
        EctReceipt(
            receipt_id="rcpt-2",
            node_id="implement_cli_module",
            tool="git_diff_names",
            args_sha256="c" * 64,
            response_sha256="d" * 64,
            payload=["src/models.py", "src/util.py"],
            mcp_provenance=McpProvenance(
                initiator_span_id="span-1",
                executor_call_id="call-2",
                receiver_node_id="implement_cli_module",
            ),
            validated=True,
            scope="node",
        )
    )
    ledger_sha = compute_normalized_ledger_sha256([r1, r2])
    req_slots = manifest.nodes["implement_cli_module"].ect_contract.required_slots

    valid_cert = EctCertificate(
        certificate_id="cert-ok",
        node_id="implement_cli_module",
        graph_descriptor_sha256=descriptor_sha,
        normalized_ledger_sha256=ledger_sha,
        claims=[
            EctClaim(
                slot="changed_files",
                value=["src/util.py", "src/cli.py", "src/models.py"],
                evidence_ids=["rcpt-1", "rcpt-2"],
                evidence_tool="git_diff_names",
                transform="set_union",
                scope="node",
            )
        ],
    )
    verdict_ok = store.submit_and_verify_ect_certificate(
        valid_cert,
        required_slots=req_slots,
        allow_extra_slots=False,
    )
    assert verdict_ok.verdict == "complete"
    assert verdict_ok.reason_codes == []
    assert store.get_wave_node("implement_cli_module").status == "ECT_VERIFIED"

    # Reject: tampered descriptor hash
    bad_desc = valid_cert.model_copy(update={"graph_descriptor_sha256": "0" * 64})
    v_desc = verify_ect_certificate(
        bad_desc,
        expected_graph_descriptor_sha256=descriptor_sha,
        required_slots=req_slots,
        ledger_receipts=[r1, r2],
    )
    assert v_desc.verdict == "continue"
    assert "DESCRIPTOR_SHA256_MISMATCH" in v_desc.reason_codes

    # Reject: tampered ledger hash
    bad_ledger = valid_cert.model_copy(update={"normalized_ledger_sha256": "f" * 64})
    v_ledger = verify_ect_certificate(
        bad_ledger,
        expected_graph_descriptor_sha256=descriptor_sha,
        required_slots=req_slots,
        ledger_receipts=[r1, r2],
    )
    assert v_ledger.verdict == "continue"
    assert "LEDGER_SHA256_MISMATCH" in v_ledger.reason_codes

    # Reject: missing required slot
    missing_slot = valid_cert.model_copy(update={"claims": []})
    v_missing = verify_ect_certificate(
        missing_slot,
        expected_graph_descriptor_sha256=descriptor_sha,
        required_slots=req_slots,
        ledger_receipts=[r1, r2],
    )
    assert v_missing.verdict == "continue"
    assert "MISSING_REQUIRED_SLOT" in v_missing.reason_codes

    # Reject: unexpected extra slot
    extra_slot = valid_cert.model_copy(
        update={
            "claims": [
                *valid_cert.claims,
                EctClaim(
                    slot="extra_slot",
                    value=True,
                    evidence_ids=["rcpt-1"],
                    evidence_tool="git_diff_names",
                    transform="exact_bool_true",
                    scope="node",
                ),
            ]
        }
    )
    v_extra = verify_ect_certificate(
        extra_slot,
        expected_graph_descriptor_sha256=descriptor_sha,
        required_slots=req_slots,
        ledger_receipts=[r1, r2],
        allow_extra_slots=False,
    )
    assert v_extra.verdict == "continue"
    assert "UNEXPECTED_EXTRA_SLOT" in v_extra.reason_codes

    # Reject: wrong replayed value
    bad_replay = valid_cert.model_copy(
        update={
            "claims": [
                valid_cert.claims[0].model_copy(update={"value": ["src/cli.py"]}),
            ]
        }
    )
    v_replay = verify_ect_certificate(
        bad_replay,
        expected_graph_descriptor_sha256=descriptor_sha,
        required_slots=req_slots,
        ledger_receipts=[r1, r2],
    )
    assert v_replay.verdict == "continue"
    assert "REPLAY_VALUE_MISMATCH" in v_replay.reason_codes

    # Reject: disallowed transform (e.g. eval/arbitrary)
    bad_tf = valid_cert.model_copy(
        update={
            "claims": [
                valid_cert.claims[0].model_copy(update={"transform": "eval_python"}),
            ]
        }
    )
    v_tf = verify_ect_certificate(
        bad_tf,
        expected_graph_descriptor_sha256=descriptor_sha,
        required_slots=req_slots,
        ledger_receipts=[r1, r2],
    )
    assert v_tf.verdict == "continue"
    assert "DISALLOWED_TRANSFORM" in v_tf.reason_codes


# ---------------------------------------------------------------------------
# 5. Partial-Failure Wave & Git Merge-Tree Integration (Ticket #24)
# ---------------------------------------------------------------------------


def _build_3node_parallel_manifest() -> GraphManifest:
    return GraphManifest.model_validate(
        {
            "schema_version": "agent-forge.graph/v1",
            "unit": "test-wave-unit",
            "waves": [
                {
                    "id": "wave_parallel",
                    "execution": "parallel",
                    "max_parallel": 3,
                    "nodes": ["node_a", "node_b", "node_c"],
                }
            ],
            "nodes": {
                "node_a": {
                    "runner": "native_coding_agent",
                    "backend": "claude_code",
                    "model": "claude-sonnet-4-6",
                    "owned_paths": ["src/a.py"],
                    "side_effect_class": "COMPENSABLE",
                    "compensation": {"strategy": "git_abandon", "action": "archive"},
                    "idempotency_key_template": "{run_id}:{wave_id}:{node_id}:attempt-{attempt}",
                    "tagout": {
                        "allowed_tools": ["edit_file"],
                        "late_bound_redirect": "Edit src/a.py only.",
                    },
                    "ect_contract": {
                        "required_slots": [
                            {
                                "name": "ok",
                                "evidence_tool": "gate_check",
                                "transform": "exact_bool_true",
                            }
                        ]
                    },
                },
                "node_b": {
                    "runner": "native_coding_agent",
                    "backend": "codex_cli",
                    "model": "gpt-5.4-codex",
                    "owned_paths": ["src/b.py"],
                    "side_effect_class": "COMPENSABLE",
                    "compensation": {"strategy": "git_abandon", "action": "archive"},
                    "idempotency_key_template": "{run_id}:{wave_id}:{node_id}:attempt-{attempt}",
                    "tagout": {
                        "allowed_tools": ["edit_file"],
                        "late_bound_redirect": "Edit src/b.py only.",
                    },
                    "ect_contract": {
                        "required_slots": [
                            {
                                "name": "ok",
                                "evidence_tool": "gate_check",
                                "transform": "exact_bool_true",
                            }
                        ]
                    },
                },
                "node_c": {
                    "runner": "native_coding_agent",
                    "backend": "antigravity_cli",
                    "model": "gemini-3.8-flash",
                    "owned_paths": ["tests/test_smoke.py"],
                    "side_effect_class": "COMPENSABLE",
                    "compensation": {"strategy": "git_abandon", "action": "archive"},
                    "idempotency_key_template": "{run_id}:{wave_id}:{node_id}:attempt-{attempt}",
                    "tagout": {
                        "allowed_tools": ["edit_file"],
                        "late_bound_redirect": "Edit tests/test_smoke.py only.",
                    },
                    "ect_contract": {
                        "required_slots": [
                            {
                                "name": "ok",
                                "evidence_tool": "gate_check",
                                "transform": "exact_bool_true",
                            }
                        ]
                    },
                },
            },
        }
    )


def _pass_bool_ect(store: RunStateStore, manifest: GraphManifest, node_id: str, idx: int) -> None:
    receipt = store.append_ect_receipt(
        EctReceipt(
            receipt_id=f"rcpt-{node_id}-{idx}",
            node_id=node_id,
            tool="gate_check",
            args_sha256="1" * 64,
            response_sha256="2" * 64,
            payload=True,
            validated=True,
            scope="node",
        )
    )
    cert = EctCertificate(
        node_id=node_id,
        graph_descriptor_sha256=compute_graph_descriptor_sha256(manifest),
        normalized_ledger_sha256=compute_normalized_ledger_sha256([receipt]),
        claims=[
            EctClaim(
                slot="ok",
                value=True,
                evidence_ids=[receipt.receipt_id],
                evidence_tool="gate_check",
                transform="exact_bool_true",
                scope="node",
            )
        ],
    )
    verdict = store.submit_and_verify_ect_certificate(
        cert,
        required_slots=manifest.nodes[node_id].ect_contract.required_slots,
    )
    assert verdict.verdict == "complete"


def test_partial_failure_wave_reconcile_and_merge_tree_in_real_git_repo(tmp_path: Path) -> None:
    repo, base_sha = _init_temp_git_repo(tmp_path, "wave_repo")
    manifest = _build_3node_parallel_manifest()
    home = tmp_path / "forge_home"
    store = RunStateStore("run-wave-partial", home_dir=home)
    store.init_run(manifest, objective="Partial failure test", base_commit_sha=base_sha)
    mgr = WorktreeWaveManager(repo, store)

    wt_a = mgr.create_node_worktree("wave_parallel", "node_a")
    wt_b = mgr.create_node_worktree("wave_parallel", "node_b")
    wt_c = mgr.create_node_worktree("wave_parallel", "node_c")

    # Nodes A & B make disjoint edits, pass ECT, and are preserved
    (Path(wt_a.worktree_path) / "src" / "a.py").write_text(
        "VALUE_A = 10\n", encoding="utf-8", newline="\n"
    )
    (Path(wt_b.worktree_path) / "src" / "b.py").write_text(
        "VALUE_B = 20\n", encoding="utf-8", newline="\n"
    )
    _pass_bool_ect(store, manifest, "node_a", 1)
    _pass_bool_ect(store, manifest, "node_b", 1)
    ref_a = mgr.preserve_node_commit("wave_parallel", "node_a")
    ref_b = mgr.preserve_node_commit("wave_parallel", "node_b")
    assert ref_a == "refs/harness/waves/run-wave-partial/wave_parallel/node_a"
    assert ref_b == "refs/harness/waves/run-wave-partial/wave_parallel/node_b"
    assert not Path(wt_a.worktree_path).exists()
    assert not Path(wt_b.worktree_path).exists()

    # Node C times out with dirty edit and stale index.lock -> INDETERMINATE_TIMEOUT
    (Path(wt_c.worktree_path) / "tests" / "test_smoke.py").write_text(
        "def test_bad() -> None:\n    assert False\n",
        encoding="utf-8",
        newline="\n",
    )
    stale_lock = Path(_git(Path(wt_c.worktree_path), "rev-parse", "--git-path", "index.lock"))
    if not stale_lock.is_absolute():
        stale_lock = (Path(wt_c.worktree_path) / stale_lock).resolve()
    stale_lock.write_text("stale", encoding="utf-8", newline="\n")

    mgr.mark_node_indeterminate_timeout("wave_parallel", "node_c")
    rec_c = mgr.reconcile_indeterminate_node("wave_parallel", "node_c")
    assert rec_c.ready_for_retry is True
    assert len(rec_c.stale_locks_removed) == 1
    assert rec_c.abandoned_ref == "refs/harness/abandoned/run-wave-partial/node_c-attempt-1"
    assert store.get_idempotency_entry(wt_c.idempotency_key).status == "COMPENSATED"  # type: ignore[union-attr]

    # Siblings A & B remain untouched and ECT_VERIFIED
    assert store.get_wave_node("node_a").status == "ECT_VERIFIED"
    assert store.get_wave_node("node_b").status == "ECT_VERIFIED"

    # Retry Node C cleanly (attempt 2)
    wt_c2 = mgr.create_node_worktree("wave_parallel", "node_c")
    assert wt_c2.attempt == 2
    (Path(wt_c2.worktree_path) / "tests" / "test_smoke.py").write_text(
        "def test_ok() -> None:\n    assert 1 + 1 == 2\n\n"
        "def test_retry() -> None:\n    assert True\n",
        encoding="utf-8",
        newline="\n",
    )
    _pass_bool_ect(store, manifest, "node_c", 2)
    mgr.preserve_node_commit("wave_parallel", "node_c")

    # Wave-3 merge-tree + disposable integration branch + test command
    integ = mgr.integrate_verified_wave(
        "wave_parallel",
        test_cmd=[
            sys.executable,
            "-c",
            "import src.a, src.b; assert src.a.VALUE_A + src.b.VALUE_B == 30",
        ],
    )
    assert integ.ok is True, f"Integration failed: {integ}"
    assert integ.integration_ref == "refs/harness/integration/run-wave-partial"
    assert _git(repo, "rev-parse", "HEAD") == base_sha  # main untouched!

    # Provoke a conflict between two refs editing the same line of src/a.py
    wt_conflict = mgr.create_node_worktree("wave_parallel", "node_a", base_commit_sha=base_sha)
    (Path(wt_conflict.worktree_path) / "src" / "a.py").write_text(
        "VALUE_A = 999\n", encoding="utf-8", newline="\n"
    )
    conflict_sha = mgr._commit_worktree_changes(Path(wt_conflict.worktree_path), "conflict edit")
    _git(repo, "update-ref", "refs/harness/conflict/a2", conflict_sha)
    mt_conflict = mgr.check_merge_tree(base_sha, [ref_a, "refs/harness/conflict/a2"])
    assert mt_conflict.ok is False
    assert "src/a.py" in mt_conflict.conflicts


# ---------------------------------------------------------------------------
# 6. CLI Smoke Tests (`agent-forge graph ...`)
# ---------------------------------------------------------------------------


def test_cli_graph_validate_preflight_init_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "cli_home"
    repo, _ = _init_temp_git_repo(tmp_path, "cli_repo")
    monkeypatch.setenv("AGENT_FORGE_HOME", str(home))
    monkeypatch.delenv("FORGE_ROOT", raising=False)

    runner = CliRunner()
    res_val = runner.invoke(app, ["graph", "validate", str(EXAMPLE_GRAPH_PATH), "--json"])
    assert res_val.exit_code == 0, res_val.output
    assert json.loads(res_val.output)["valid"] is True

    res_pre = runner.invoke(app, ["graph", "preflight", "--target", str(repo), "--fix", "--json"])
    assert res_pre.exit_code == 0, res_pre.output
    assert json.loads(res_pre.output)["ok"] is True

    res_init = runner.invoke(
        app,
        [
            "graph",
            "init",
            str(EXAMPLE_GRAPH_PATH),
            "--target",
            str(repo),
            "--objective",
            "CLI smoke run",
            "--run-id",
            "run-cli-smoke",
            "--json",
        ],
    )
    assert res_init.exit_code == 0, res_init.output
    init_data = json.loads(res_init.output)
    assert init_data["run"]["run_id"] == "run-cli-smoke"
    assert Path(init_data["state_json"]).is_file()

    res_status = runner.invoke(app, ["graph", "status", "run-cli-smoke", "--json"])
    assert res_status.exit_code == 0, res_status.output
    status_data = json.loads(res_status.output)
    assert len(status_data["wave_nodes"]) == 4
