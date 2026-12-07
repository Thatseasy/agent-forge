"""Tests for Phase 1: Resource-Inspection Telemetry, HarnessTax-%, and Freehand Budget Meter."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from forge.benchmark.scoring import harness_tax_pct, resource_utilization_rate
from forge.config import ForgeConfig
from forge.refine.pruner import propose_skill_pruning
from forge.refine.usage_audit import audit_and_prune_skills
from forge.scale_check import run_scale_check

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_harness_tax_and_resource_utilization_math() -> None:
    assert harness_tax_pct(2000, 10000) == 20.0
    assert harness_tax_pct(0, 10000) == 0.0
    assert harness_tax_pct(5000, 0) == 0.0
    assert resource_utilization_rate(2, 4) == 0.5
    assert resource_utilization_rate(0, 0) == 1.0


def test_global_tracker_logs_bundled_resources_and_local_budget_meter(tmp_path: Path) -> None:
    home_dir = tmp_path / "forge_home"
    tracker = REPO_ROOT / "src" / "forge" / "hooks_global" / "tracker.py"
    env = {**os.environ, "AGENT_FORGE_HOME": str(home_dir)}

    ref_path = tmp_path / ".agents" / "skills" / "demo-skill" / "references" / "guide.md"
    payload = {
        "workspacePath": str(tmp_path),
        "toolCall": {
            "name": "read_file",
            "args": {"Path": str(ref_path)},
        },
    }
    proc = subprocess.run(
        [sys.executable, str(tracker)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=5,
        check=True,
    )
    assert json.loads(proc.stdout.strip()) == {}
    gm = home_dir / "state" / "global_metrics.jsonl"
    assert gm.is_file()
    rec = json.loads(gm.read_text(encoding="utf-8").strip())
    assert rec["skill_name"] == "demo-skill"
    assert rec["resource_kind"] == "reference"
    assert rec["resource_rel"] == "references/guide.md"

    # Local post_tool_tracker + stop_quality_nudge Freehand retry/budget meter
    ws = tmp_path / "ws"
    (ws / ".agents" / "state").mkdir(parents=True)
    hooks_dir = REPO_ROOT / ".agents" / "hooks"
    hook_env = {**os.environ, "FORGE_HOOK_ROOT": str(ws)}
    for _ in range(4):
        subprocess.run(
            [sys.executable, str(hooks_dir / "post_tool_tracker.py")],
            input=json.dumps(
                {
                    "conversationId": "c1",
                    "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest -q"}},
                    "error": "exit 1",
                }
            ),
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=hook_env,
            timeout=5,
            check=True,
        )
    stop_proc = subprocess.run(
        [sys.executable, str(hooks_dir / "stop_quality_nudge.py")],
        input=json.dumps({"conversationId": "c1", "fullyIdle": True}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=hook_env,
        timeout=5,
        check=True,
    )
    stop_out = json.loads(stop_proc.stdout.strip())
    assert stop_out["decision"] == "continue"
    assert "streak=4" in stop_out["reason"]


def test_usage_audit_and_pruner_detect_unused_bundled_resources(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    sdir = ws / ".agents" / "skills" / "alpha-skill"
    (sdir / "references").mkdir(parents=True)
    (sdir / "SKILL.md").write_text(
        "---\nname: alpha-skill\ndescription: Use when testing alpha.\n---\n\n# Alpha\n",
        encoding="utf-8",
        newline="\n",
    )
    (sdir / "references" / "orphan.md").write_text("Unused ref\n", encoding="utf-8")
    (ws / ".agents" / "state").mkdir(parents=True)
    (ws / ".agents" / "state" / "metrics.jsonl").write_text(
        "\n".join(
            json.dumps({"skill_loaded": ".agents/skills/alpha-skill/SKILL.md"})
            for _ in range(3)
        )
        + "\n",
        encoding="utf-8",
    )

    cfg = ForgeConfig(root=ws, home_dir=tmp_path / "home")
    report = audit_and_prune_skills(cfg, days=30)
    rec = next(r for r in report.records if r.skill_name == "alpha-skill")
    assert rec.bundled_resource_count == 1
    assert rec.unused_resources == ["references/orphan.md"]
    assert rec.resource_utilization_rate == 0.0
    assert any("dead bundled resources" in f for f in rec.flagged_reasons)

    proposal = propose_skill_pruning(sdir, write_pruned=False)
    assert proposal.unused_bundled_resources == ["references/orphan.md"]

    sc = run_scale_check(
        cfg, target_dir=ws, gemini_config_dir=tmp_path / "empty_gem", transcript_paths=[]
    )
    assert any(m.name == "harness_tax_estimate" for m in sc.metrics)
    assert sc.harness_tax_pct > 0.0
