"""Deterministic tests for Stage 4 Paket 3 (#25 & #27): context routing, cache compiler, CLI."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from forge.cli import app
from forge.graphs import (
    GraphManifest,
    SkillStateModel,
    compile_node_briefing,
    compile_wave_briefings,
    decide_context_contract,
    load_and_filter_tacit_fragments,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
UNIT_DIR = REPO_ROOT / "library" / "units" / "example-python-cli"
GRAPH_PATH = UNIT_DIR / "graph.yaml"
ADAPTER_PATH = REPO_ROOT / "src" / "forge" / "hooks_runtime" / "adapter.py"


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    for cmd in (
        ["git", "init", "-b", "main"],
        ["git", "config", "--local", "user.name", "forge-test"],
        ["git", "config", "--local", "user.email", "forge-test@local"],
    ):
        subprocess.run(cmd, cwd=repo, stdin=subprocess.DEVNULL, check=True, capture_output=True)
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8", newline="\n")
    subprocess.run(
        ["git", "add", "-A"], cwd=repo, stdin=subprocess.DEVNULL, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=repo,
        stdin=subprocess.DEVNULL,
        check=True,
        capture_output=True,
    )


def test_static_superset_prefix_is_byte_identical_across_distinct_nodes(tmp_path: Path) -> None:
    manifest = GraphManifest.load(GRAPH_PATH)
    contract = decide_context_contract(
        manifest,
        objective="Add a Typer CLI subcommand",
        archetype="cli_tool",
        unit_dir=UNIT_DIR,
    )
    home = tmp_path / "forge_home"

    b1 = compile_node_briefing(
        manifest,
        run_id="run-cache-1",
        wave_id="wave_1_plan",
        node_id="plan_scope",
        node_index=0,
        objective="Add a Typer CLI subcommand",
        skill_state=SkillStateModel(known_facts={"step": 1}),
        contract=contract,
        unit_dir=UNIT_DIR,
        target_repo=tmp_path,
        home_dir=home,
    )
    b2 = compile_node_briefing(
        manifest,
        run_id="run-cache-2",
        wave_id="wave_2_implement",
        node_id="implement_cli_module",
        node_index=1,
        objective="Implement CLI subcommand with tests",
        skill_state=SkillStateModel(
            known_facts={"step": 2, "plan_ready": True},
            open_tasks={"t": "impl"},
        ),
        contract=contract,
        unit_dir=UNIT_DIR,
        target_repo=tmp_path,
        home_dir=home,
    )

    assert b1.static_prefix == b2.static_prefix
    assert b1.static_prefix_sha256 == b2.static_prefix_sha256
    assert "run-cache-1" not in b1.static_prefix
    assert "plan_scope" not in b1.static_prefix
    assert "implement_cli_module" not in b2.static_prefix
    assert b1.scaffolding_mode == "structured"  # lower_tier
    assert b2.scaffolding_mode == "freehand_perimeter"  # frontier
    assert b1.ttl_tier == "5m"
    assert b2.ttl_tier == "5m"


def test_context_fidelity_tacit_filtering_and_epistemic_vigilance(tmp_path: Path) -> None:
    manifest = GraphManifest.load(GRAPH_PATH)

    c_cli = decide_context_contract(
        manifest,
        objective="Implement a new cli subcommand with typer",
        unit_dir=UNIT_DIR,
    )
    assert c_cli.archetype == "cli_tool"
    assert c_cli.rubric_ref == "domain/rubrics/cli_tool.md"

    t_cli = load_and_filter_tacit_fragments(UNIT_DIR, c_cli)
    assert [f.id for f in t_cli.matched] == ["cli-utf8-lf-output"]
    assert "sdk-public-api-stability" in t_cli.rejected_ids
    assert t_cli.epistemic_vigilance_escalation is False

    c_sdk = decide_context_contract(
        manifest,
        objective="Design a reusable library sdk package api",
        unit_dir=UNIT_DIR,
    )
    assert c_sdk.archetype == "library_sdk"
    assert c_sdk.rubric_ref == "domain/rubrics/library_sdk.md"

    t_sdk = load_and_filter_tacit_fragments(UNIT_DIR, c_sdk)
    assert [f.id for f in t_sdk.matched] == ["sdk-public-api-stability"]
    assert "cli-utf8-lf-output" in t_sdk.rejected_ids

    # High-risk + out-of-envelope triggers epistemic_vigilance_escalation=True and 1h TTL
    c_high = decide_context_contract(
        manifest,
        objective="Irreversible production migration",
        archetype="unknown_archetype",
        risk_class="high",
        unit_dir=UNIT_DIR,
    )
    t_high = load_and_filter_tacit_fragments(UNIT_DIR, c_high)
    assert t_high.matched == []
    assert t_high.epistemic_vigilance_escalation is True

    # Copy unit to temp dir with missing rubric_ref -> raises FileNotFoundError
    bad_unit = tmp_path / "bad_unit"
    shutil.copytree(UNIT_DIR, bad_unit)
    (bad_unit / "domain" / "rubrics" / "cli_tool.md").unlink()
    with pytest.raises(FileNotFoundError, match="rubric_ref"):
        decide_context_contract(
            manifest,
            objective="cli command",
            archetype="cli_tool",
            unit_dir=bad_unit,
        )

    b_esc = compile_node_briefing(
        manifest,
        run_id="run-esc",
        wave_id="wave_1_plan",
        node_id="plan_scope",
        objective="Irreversible production migration",
        skill_state=SkillStateModel(),
        contract=c_high,
        unit_dir=UNIT_DIR,
        home_dir=tmp_path / "forge_home",
    )
    assert b_esc.epistemic_vigilance_escalation is True
    assert b_esc.ttl_tier == "1h"


def test_parallel_wave_manifests_are_isolated_and_hook_adapter_compatible(tmp_path: Path) -> None:
    manifest = GraphManifest.model_validate(
        {
            "schema_version": "agent-forge.graph/v1",
            "unit": "parallel-test",
            "waves": [
                {
                    "id": "w_par",
                    "execution": "parallel",
                    "max_parallel": 3,
                    "nodes": ["n1", "n2", "n3"],
                }
            ],
            "nodes": {
                nid: {
                    "runner": "native_coding_agent",
                    "backend": "claude_code",
                    "model": "claude-sonnet-4-6",
                    "owned_paths": [f"src/{nid}/**"],
                    "side_effect_class": "COMPENSABLE",
                    "compensation": {"strategy": "git", "action": "abandon"},
                    "idempotency_key_template": "{run_id}:{wave_id}:{node_id}:attempt-{attempt}",
                    "tagout": {
                        "allowed_tools": ["write_file"],
                        "late_bound_redirect": f"Write only inside src/{nid}/**.",
                    },
                    "ect_contract": {
                        "required_slots": [
                            {
                                "name": "ok",
                                "evidence_tool": "gate",
                                "transform": "exact_bool_true",
                            }
                        ]
                    },
                }
                for nid in ("n1", "n2", "n3")
            },
        }
    )
    home = tmp_path / "forge_home"
    contract = decide_context_contract(manifest, objective="Parallel impl")
    briefings = compile_wave_briefings(
        manifest,
        run_id="run-par-3",
        wave_id="w_par",
        node_ids=["n1", "n2", "n3"],
        objective="Parallel impl",
        skill_state=SkillStateModel(),
        contract=contract,
        target_repo=tmp_path,
        home_dir=home,
    )
    assert len(briefings) == 3
    manifest_paths = {b.manifest_path for b in briefings}
    port_bases = {b.env_overrides["FORGE_PORT_BASE"] for b in briefings}
    assert len(manifest_paths) == 3
    assert len(port_bases) == 3

    for b in briefings:
        assert Path(b.manifest_path).is_file()
        env = {
            **os.environ,
            "FORGE_ACTIVE_NODE_MANIFEST": b.manifest_path,
            "PYTHONUTF8": "1",
        }
        payload = json.dumps(
            {"toolCall": {"name": "write_file", "args": {"Path": f"src/{b.node_id}/mod.py"}}}
        ).encode("utf-8")
        proc = subprocess.run(
            [sys.executable, "-I", "-X", "utf8", str(ADAPTER_PATH), "--harness", "antigravity"],
            cwd=tmp_path,
            input=payload,
            capture_output=True,
            env=env,
            timeout=5,
            check=True,
        )
        assert json.loads(proc.stdout.decode("utf-8"))["decision"] == "allow"


def test_cli_graph_plan_and_resume_smoke(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "cli_home"
    repo = tmp_path / "cli_repo"
    _init_git_repo(repo)
    monkeypatch.setenv("AGENT_FORGE_HOME", str(home))
    monkeypatch.delenv("FORGE_ROOT", raising=False)

    runner = CliRunner()
    res_init = runner.invoke(
        app,
        [
            "graph",
            "init",
            str(GRAPH_PATH),
            "--target",
            str(repo),
            "--objective",
            "Build typer cli command",
            "--run-id",
            "run-cli-plan",
            "--json",
        ],
    )
    assert res_init.exit_code == 0, res_init.output

    res_plan = runner.invoke(app, ["graph", "plan", "run-cli-plan", "--dry-run", "--json"])
    assert res_plan.exit_code == 0, res_plan.output
    plan_data = json.loads(res_plan.output)
    assert plan_data["wave_id"] == "wave_1_plan"
    assert plan_data["node_ids"] == ["plan_scope"]

    res_resume = runner.invoke(app, ["graph", "resume", "run-cli-plan", "--json"])
    assert res_resume.exit_code == 0, res_resume.output
    resume_data = json.loads(res_resume.output)
    assert "plan_scope" in resume_data["remaining_nodes"]
