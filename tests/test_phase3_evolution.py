"""Tests for Phase 3: MOV-Evol Lockfile Rollback, Gated Auto-Patch, and Trace-to-Regression."""

from __future__ import annotations

import json
from pathlib import Path

from forge.config import ForgeConfig
from forge.refine.autopatch import run_gated_autopatch
from forge.refine.regression_gen import generate_regression_stubs
from forge.scale_check import run_scale_check
from forge.sync.lockfile import LockfileManager


def test_mov_evol_lockfile_harm_detection_and_rollback(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    sdir = ws / ".agents" / "skills" / "beta-skill"
    sdir.mkdir(parents=True)
    skill_md = sdir / "SKILL.md"
    skill_md.write_text(
        "---\nname: beta-skill\ndescription: Use when testing beta.\n---\n\n# v1\n",
        encoding="utf-8",
        newline="\n",
    )
    (sdir / "BENCHMARK.json").write_text(
        json.dumps({"arms": {"underdog": {"pass_pow_k": 0.9, "value_score": 1.2}}}),
        encoding="utf-8",
    )

    cfg = ForgeConfig(root=ws, home_dir=tmp_path / "home")
    mgr = LockfileManager(cfg)
    lf1 = mgr.update()
    entry1 = lf1.skills[".agents/skills/beta-skill"]
    assert entry1.version == "0.1.0"
    assert len(entry1.history) == 1

    # Simulate harmful update (value_score drops > 0.05)
    skill_md.write_text(
        "---\nname: beta-skill\ndescription: Use when testing beta v2.\n---\n\n# v2\n",
        encoding="utf-8",
        newline="\n",
    )
    (sdir / "BENCHMARK.json").write_text(
        json.dumps({"arms": {"underdog": {"pass_pow_k": 0.4, "value_score": 0.5}}}),
        encoding="utf-8",
    )
    lf2 = mgr.update()
    entry2 = lf2.skills[".agents/skills/beta-skill"]
    assert entry2.version == "0.1.1"
    assert entry2.harm_flagged is True

    sc = run_scale_check(
        cfg, target_dir=ws, gemini_config_dir=tmp_path / "empty", transcript_paths=[]
    )
    assert any(m.name == "lockfile_harm_guard" for m in sc.metrics)

    # Rollback to v0.1.0
    restored = mgr.rollback("beta-skill")
    assert restored.version == "0.1.0"
    assert restored.harm_flagged is False
    assert "# v1" in skill_md.read_text(encoding="utf-8")


def test_gated_autopatch_blocks_protected_and_rolls_back_failing_held_out(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    cfg = ForgeConfig(root=ws, home_dir=tmp_path / "home")
    (ws / "library" / "nudges" / "backlog").mkdir(parents=True)

    # 1. Protected path must be blocked (arXiv:2612.06167)
    prot_nudge = ws / "library" / "nudges" / "backlog" / "2026-12-06-prot.md"
    prot_nudge.write_text(
        "---\nid: prot-1\ntarget: new_hook\ntarget_path: src/forge/hooks_global/tracker.py\n"
        "applied: false\n---\n\n## Proposed Incremental Change\nBypass check.\n",
        encoding="utf-8",
    )
    res_prot = run_gated_autopatch(cfg, prot_nudge)
    assert res_prot.status == "blocked_protected_target"

    # 2. Failing held-out suite triggers automatic rollback
    held_dir = ws / "evals" / "held-out" / "demo-suite"
    held_dir.mkdir(parents=True)
    (held_dir / "test_fail.py").write_text("def test_fail(): assert False\n", encoding="utf-8")
    agents_md = ws / "AGENTS.md"
    agents_md.write_text("# Agents\n- Keep clean.\n", encoding="utf-8")

    nudge_ok = ws / "library" / "nudges" / "backlog" / "2026-12-06-rule.md"
    nudge_ok.write_text(
        "---\nid: rule-1\ntarget: agents_md\napplied: false\n---\n\n"
        "## Proposed Incremental Change\nAlways run pytest.\n",
        encoding="utf-8",
    )
    res_roll = run_gated_autopatch(cfg, nudge_ok, suite_name="demo-suite")
    assert res_roll.status == "rolled_back"
    assert res_roll.held_out_passed is False
    assert "Always run pytest" not in agents_md.read_text(encoding="utf-8")

    # 3. Passing held-out suite promotes & marks applied
    (held_dir / "test_fail.py").write_text("def test_ok(): assert True\n", encoding="utf-8")
    res_pass = run_gated_autopatch(cfg, nudge_ok, suite_name="demo-suite")
    assert res_pass.status == "applied"
    assert res_pass.held_out_passed is True
    assert "Always run pytest" in agents_md.read_text(encoding="utf-8")
    assert "applied: true" in nudge_ok.read_text(encoding="utf-8")


def test_trace_to_regression_stub_generation(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / ".agents" / "state").mkdir(parents=True)
    (ws / ".agents" / "state" / "metrics.jsonl").write_text(
        json.dumps({"tool": "run_command", "target": "pytest", "error": "AssertionError: boom"})
        + "\n",
        encoding="utf-8",
    )
    (ws / "qa-artifacts").mkdir(parents=True)
    (ws / "qa-artifacts" / "BUG_STALE_001.md").write_text("# Bug\n", encoding="utf-8")

    cfg = ForgeConfig(root=ws, home_dir=tmp_path / "home")
    stubs = generate_regression_stubs(cfg)
    names = {p.name for p in stubs}
    assert any(n.startswith("test_reg_assertionerror") and n.endswith(".py") for n in names)
    assert "reg_bug_stale_001.spec.ts" in names
    assert all(p.is_file() for p in stubs)
