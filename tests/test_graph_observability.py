"""Deterministic tests for Stage 4 Paket 4 (#28): OTel, Git bundles, MASH attribution, gate."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import anyio
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from forge.config import estimate_tokens
from forge.graphs import (
    EctReceipt,
    GraphManifest,
    McpProvenance,
    RunStateStore,
    attribute_run_failures,
    build_diagnostic_case_index,
    commit_run_trace_to_git,
    compare_monolith_vs_graph,
    export_run_trace_bundle,
    normalize_otel_span,
    run_unit_regression_gate,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
UNIT_DIR = REPO_ROOT / "library" / "units" / "example-python-cli"
GRAPH_PATH = UNIT_DIR / "graph.yaml"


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


def _init_git_repo(tmp_path: Path, name: str = "obs_repo") -> tuple[Path, str]:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "--local", "user.name", "forge-test")
    _git(repo, "config", "--local", "user.email", "forge-test@local")
    (repo / "README.md").write_text("# Obs Repo\n", encoding="utf-8", newline="\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    return repo, _git(repo, "rev-parse", "HEAD")


# ---------------------------------------------------------------------------
# 1. OTel-GenAI Normalizer, 3-Role MCP Provenance & <= 2700-Token Index
# ---------------------------------------------------------------------------


def test_otel_normalizer_cache_fields_provenance_pii_scrub_and_index(tmp_path: Path) -> None:
    span_new = normalize_otel_span(
        {
            "span_id": "sp-1",
            "parent_span_id": "sp-0",
            "trace_id": "tr-1",
            "attributes": {
                "gen_ai.operation.name": "execute_tool",
                "gen_ai.conversation.id": "conv-1",
                "gen_ai.tool.name": "forge_eval",
                "mcp.method.name": "tools/call",
                "mcp.session.id": "sess-1",
                "mcp.protocol.version": "2025-03-26",
                "gen_ai.usage.input_tokens": 100,
                "gen_ai.usage.cache_read.input_tokens": 800,
                "gen_ai.usage.cache_write.input_tokens": 100,
                "gen_ai.input.messages": (
                    "Contact max@real-customer.de with sk-proj-1234567890abcdef1234"
                ),
                "mcp.provenance": {
                    "initiator_span_id": "sp-init",
                    "executor_call_id": "call-exec",
                    "receiver_node_id": "plan_scope",
                    "cache_coalesced": True,
                },
            },
        }
    )
    assert span_new.cache_usage.cache_write_input_tokens == 100
    assert span_new.cache_usage.cache_hit_rate == 0.8
    assert span_new.mcp_provenance.initiator_span_id == "sp-init"
    assert span_new.mcp_provenance.executor_call_id == "call-exec"
    assert span_new.mcp_provenance.receiver_node_id == "plan_scope"
    assert span_new.mcp_provenance.cache_coalesced is True
    assert "max@real-customer.de" not in span_new.input_messages
    assert "sk-proj-" not in span_new.input_messages

    # Legacy cache_creation field also normalizes to cache_write_input_tokens
    span_legacy = normalize_otel_span(
        {
            "span_id": "sp-2",
            "attributes": {
                "gen_ai.operation.name": "chat",
                "gen_ai.usage.input_tokens": 200,
                "gen_ai.usage.cache_read.input_tokens": 600,
                "gen_ai.usage.cache_creation.input_tokens": 200,
            },
        }
    )
    assert span_legacy.cache_usage.cache_write_input_tokens == 200
    assert span_legacy.cache_usage.cache_hit_rate == 0.6

    # Build DiagnosticCaseIndex with many actions -> strictly capped <= 2700 tokens
    manifest = GraphManifest.load(GRAPH_PATH)
    store = RunStateStore("run-diag-cap", home_dir=tmp_path / "forge_home")
    store.init_run(manifest, objective="Diag cap test", base_commit_sha="deadbeef")
    for idx in range(80):
        store.append_ect_receipt(
            EctReceipt(
                receipt_id=f"rcpt-{idx:03d}",
                node_id="plan_scope",
                tool="read_file",
                args_sha256="a" * 64,
                response_sha256="b" * 64,
                blob_uri=f"blob://{'c' * 64}" if idx == 0 else "",
                mcp_provenance=McpProvenance(
                    initiator_span_id="sp-0",
                    executor_call_id=f"c-{idx}",
                    receiver_node_id="plan_scope",
                ),
                validated=True,
                scope="node",
            )
        )
    diag = build_diagnostic_case_index(store, spans=[span_new, span_legacy])
    assert diag.estimated_tokens <= 2700
    assert f"blob://{'c' * 64}" in diag.blob_refs
    assert len(diag.receipt_ids) == 80


# ---------------------------------------------------------------------------
# 2. Git-Native Shadow-Index Trace Bundles (clean git status + INDETERMINATE)
# ---------------------------------------------------------------------------


def test_git_shadow_trace_commit_and_bundle_on_indeterminate_timeout(tmp_path: Path) -> None:
    repo, base_sha = _init_git_repo(tmp_path, "trace_repo")
    manifest = GraphManifest.load(GRAPH_PATH)
    home = tmp_path / "forge_home"
    store = RunStateStore("run-bundle-timeout", home_dir=home)
    store.init_run(manifest, objective="Timeout trace test", base_commit_sha=base_sha)
    store.update_wave_node(
        "implement_cli_module",
        status="INDETERMINATE_TIMEOUT",
        error_class="INDETERMINATE_TIMEOUT",
    )

    span = normalize_otel_span(
        {
            "span_id": "sp-to",
            "status_code": "ERROR",
            "error_message": "INDETERMINATE_TIMEOUT",
            "attributes": {
                "gen_ai.operation.name": "execute_tool",
                "forge.node_id": "implement_cli_module",
                "gen_ai.tool.name": "run_command",
            },
        }
    )
    bundle_res = export_run_trace_bundle(repo, store, spans=[span], events=[{"type": "timeout"}])
    assert bundle_res.verified is True
    assert bundle_res.git_ref == "refs/harness/runs/run-bundle-timeout"
    assert Path(bundle_res.bundle_path).is_file()
    assert bundle_res.size_bytes > 0

    # Working tree and regular .git/index remain 100% clean
    assert _git(repo, "status", "--porcelain") == ""
    _git(repo, "bundle", "verify", bundle_res.bundle_path)
    assert store.get_rollback_metadata().trace_bundle_ref == bundle_res.bundle_path

    # Direct commit_run_trace_to_git smoke
    c_res = commit_run_trace_to_git(repo, store.run_dir, "run-bundle-timeout-2", spans=[span])
    assert c_res.git_ref == "refs/harness/runs/run-bundle-timeout-2"
    assert _git(repo, "status", "--porcelain") == ""


# ---------------------------------------------------------------------------
# 3. 4-Class Error Attribution & MASH Tuple Deduplication
# ---------------------------------------------------------------------------


def test_four_class_attribution_priority_dedup_and_false_claim_detection(tmp_path: Path) -> None:
    manifest = GraphManifest.load(GRAPH_PATH)
    home = tmp_path / "forge_home"

    # Case A: infra_error + simultaneous node_error -> infra wins, skill_edit_allowed is False!
    s_infra = RunStateStore("run-attr-infra", home_dir=home)
    s_infra.init_run(manifest, objective="Infra + Node cascade", base_commit_sha="deadbeef")
    s_infra.update_wave_node(
        "implement_cli_module",
        status="INDETERMINATE_TIMEOUT",
        error_class="INDETERMINATE_TIMEOUT",
    )
    cascading_spans = [
        normalize_otel_span(
            {
                "span_id": f"sp-{i}",
                "status_code": "ERROR",
                "error_message": "schema mismatch",
                "attributes": {
                    "gen_ai.operation.name": "execute_tool",
                    "forge.node_id": "plan_scope",
                    "gen_ai.tool.name": "write_file",
                    "gen_ai.tool.call.arguments": '{"path":"a.py"}',
                },
            }
        )
        for i in range(3)
    ]
    rep_infra = attribute_run_failures(s_infra, spans=cascading_spans)
    assert rep_infra.primary_error_class == "infra_error"
    assert rep_infra.skill_edit_allowed is False
    assert rep_infra.owner == "harness_or_runtime"
    assert rep_infra.unique_root_cause_count < rep_infra.raw_finding_count
    assert rep_infra.dedup_reduction_ratio > 0.0

    # Case B: Pure node_error (doom loop) -> skill_edit_allowed is True
    s_node = RunStateStore("run-attr-node", home_dir=home)
    s_node.init_run(manifest, objective="Node doom loop", base_commit_sha="deadbeef")
    rep_node = attribute_run_failures(s_node, spans=cascading_spans)
    assert rep_node.primary_error_class == "node_error"
    assert rep_node.skill_edit_allowed is True

    # Case C: Agent claims success while ECT failed -> edge_error (never trust self-report)
    s_edge = RunStateStore("run-attr-edge", home_dir=home)
    s_edge.init_run(manifest, objective="False success claim", base_commit_sha="deadbeef")
    rep_edge = attribute_run_failures(
        s_edge,
        events=[{"node_id": "plan_scope", "agent_claimed_success": True}],
    )
    assert rep_edge.primary_error_class == "edge_error"
    assert rep_edge.skill_edit_allowed is False

    # Case D: Local nodes clean, exit goal_gate fails -> graph_error
    s_graph = RunStateStore("run-attr-graph", home_dir=home)
    s_graph.init_run(manifest, objective="Goal gate failure", base_commit_sha="deadbeef")
    rep_graph = attribute_run_failures(s_graph, goal_gate_failed=True)
    assert rep_graph.primary_error_class == "graph_error"
    assert rep_graph.skill_edit_allowed is False


# ---------------------------------------------------------------------------
# 4. Anti-Forgetting Gate, Graph Bench & Slim-MCP Stdio Actions
# ---------------------------------------------------------------------------


def test_regression_gate_domain_isolation_and_graph_bench(tmp_path: Path) -> None:
    unit_copy = tmp_path / "example-python-cli"
    shutil.copytree(UNIT_DIR, unit_copy)

    ok_rep = run_unit_regression_gate(
        unit_copy,
        changed_paths=["units/example-python-cli/graph.yaml"],
        baseline_scores={"t1": 0.8},
        candidate_scores={"t1": 0.9},
        rollback_ref="refs/harness/runs/base",
    )
    assert ok_rep.approved is True

    # Out-of-unit modification blocked
    bad_scope = run_unit_regression_gate(
        unit_copy,
        changed_paths=["src/forge/cli.py"],
    )
    assert bad_scope.approved is False
    assert bad_scope.out_of_unit_paths == ["src/forge/cli.py"]

    # Cross-task regression blocked with rollback_ref
    bad_reg = run_unit_regression_gate(
        unit_copy,
        baseline_scores={"t1": 0.9},
        candidate_scores={"t1": 0.7},
        rollback_ref="refs/harness/runs/clean-1",
    )
    assert bad_reg.approved is False
    assert bad_reg.stage3_passed is False
    assert bad_reg.rollback_ref == "refs/harness/runs/clean-1"

    bench = compare_monolith_vs_graph(GRAPH_PATH, dry_run=True)
    assert bench.winner == "graph"
    assert bench.graph.cache_hit_rate > bench.monolith.cache_hit_rate


def test_stdio_mcp_graph_bundle_and_diagnose_keep_5_tools_within_budget(tmp_path: Path) -> None:
    repo, _ = _init_git_repo(tmp_path, "mcp_obs_repo")
    forge_home = tmp_path / "forge_home"
    env = {
        **os.environ,
        "AGENT_FORGE_HOME": str(forge_home),
        "PYTHONUTF8": "1",
    }
    env.pop("FORGE_ROOT", None)
    server_params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "forge.mcp_server"],
        env=env,
        cwd=repo,
    )

    async def _exercise() -> dict[str, Any]:
        async with stdio_client(server_params) as (r, w):
            async with ClientSession(r, w) as session:
                await session.initialize()
                tools_res = await session.list_tools()
                tools_payload = [
                    t.model_dump(mode="json", by_alias=True, exclude_none=True)
                    for t in tools_res.tools
                ]
                tok_count = estimate_tokens(json.dumps(tools_payload))
                assert len(tools_res.tools) == 5
                assert tok_count <= 1200

                await session.call_tool(
                    "forge_workspace",
                    {
                        "action": "graph_init",
                        "target_path": str(repo),
                        "options_json": json.dumps(
                            {
                                "graph_path": str(GRAPH_PATH),
                                "objective": "MCP bundle/diagnose test",
                                "run_id": "run-mcp-obs",
                            }
                        ),
                    },
                )
                diag_res = await session.call_tool(
                    "forge_evolve",
                    {
                        "action": "graph_diagnose",
                        "options_json": json.dumps(
                            {"run_id": "run-mcp-obs", "goal_gate_failed": True}
                        ),
                    },
                )
                diag_json = json.loads(diag_res.content[0].text)  # type: ignore[union-attr]
                assert diag_json["status"] == "ok"
                assert diag_json["metrics"]["primary_error_class"] == "graph_error"

                bnd_res = await session.call_tool(
                    "forge_evolve",
                    {
                        "action": "graph_bundle",
                        "options_json": json.dumps({"run_id": "run-mcp-obs"}),
                    },
                )
                bnd_json = json.loads(bnd_res.content[0].text)  # type: ignore[union-attr]
                assert bnd_json["status"] == "ok"
                assert bnd_json["metrics"]["verified"] is True
                return {"tokens": tok_count}

    res = anyio.run(_exercise)
    assert res["tokens"] <= 1200
