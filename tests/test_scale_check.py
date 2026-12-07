"""Unit and integration tests for Cold Registry and 0-USD Scalability Health Check."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from forge.config import ForgeConfig
from forge.doctor import run_doctor
from forge.mcp_server import forge_doctor
from forge.scale_check import run_scale_check
from forge.setup.planner import ProjectAssessor
from forge.units.registry import build_cold_registry, match_units_for_stack


def _write_skill(base_dir: Path, name: str, desc: str) -> None:
    sdir = base_dir / name
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {desc}\n---\n\n# {name}\nBody content.\n",
        encoding="utf-8",
        newline="\n",
    )


def test_cold_registry_and_stack_matching(tmp_path: Path) -> None:
    home = tmp_path / "forge-home"
    unit_dir = home / "library" / "units" / "ui-architecture"
    (unit_dir / "skills" / "menu-clarity").mkdir(parents=True)
    (unit_dir / "unit.yaml").write_text(
        "domain: ui-architecture\n"
        "version: 0.1.0\n"
        "description: Minimalist React UI and menu clarity.\n"
        "synergies:\n"
        "  keywords: [react, ui, menu, sidebar]\n",
        encoding="utf-8",
        newline="\n",
    )
    _write_skill(
        unit_dir / "skills",
        "menu-clarity",
        "Use when designing React menus and popovers.",
    )

    cfg = ForgeConfig(root=tmp_path, home_dir=home)
    reg = build_cold_registry(cfg, write=True)
    assert (home / "library" / "registry.json").is_file()
    assert any(u.domain == "ui-architecture" for u in reg.units)

    matched = match_units_for_stack(reg, ["react", "typescript"])
    assert len(matched) == 1
    assert matched[0].domain == "ui-architecture"

    # Also verify ProjectAssessor surfaces recommended_units
    repo = tmp_path / "app"
    repo.mkdir()
    (repo / "package.json").write_text('{"dependencies": {"react": "^19.0.0"}}', encoding="utf-8")
    assessment = ProjectAssessor().assess(repo, config=cfg)
    assert any("ui-architecture" in item for item in assessment.recommended_units)


def test_scale_check_flags_global_bloat_and_duplicate_rules(tmp_path: Path) -> None:
    home = tmp_path / "forge-home"
    gemini_cfg = tmp_path / "gemini-cfg"
    global_skills = tmp_path / "global-skills"
    gemini_cfg.mkdir(parents=True)

    # Create 85 global skills in skills.json path -> triggers global_tier1_budget error
    for idx in range(85):
        _write_skill(
            global_skills,
            f"skill-{idx:03d}",
            "Use when handling a large domain workflow with many triggers and details.",
        )
    (gemini_cfg / "skills.json").write_text(
        json.dumps({"entries": [{"path": str(global_skills)}]}),
        encoding="utf-8",
    )

    # Create valid slim agent-forge plugin (<= 3 skills, < 60L AGENTS.md)
    af_plugin = gemini_cfg / "plugins" / "agent-forge"
    (af_plugin / "rules").mkdir(parents=True)
    (af_plugin / "plugin.json").write_text('{"name": "agent-forge"}', encoding="utf-8")
    (af_plugin / "rules" / "AGENTS.md").write_text("# Core\n- Slim.\n", encoding="utf-8")
    _write_skill(af_plugin / "skills", "core-one", "Core skill.")

    # Create workspace with duplicate rule id in skill-rules.json
    ws = tmp_path / "repo"
    (ws / ".agents" / "state").mkdir(parents=True)
    _write_skill(ws / ".agents" / "skills", "ws-skill", "Workspace skill.")
    (ws / ".agents" / "state" / "metrics.jsonl").write_text(
        json.dumps({"skill_loaded": ".agents/skills/ws-skill/SKILL.md"}) + "\n",
        encoding="utf-8",
    )
    (ws / "library" / "nudges").mkdir(parents=True)
    (ws / "library" / "nudges" / "skill-rules.json").write_text(
        json.dumps({"version": "1.0", "rules": [{"id": "dup"}, {"id": "dup"}]}),
        encoding="utf-8",
    )

    cfg = ForgeConfig(root=ws, home_dir=home)
    res = run_scale_check(cfg, target_dir=ws, gemini_config_dir=gemini_cfg, transcript_paths=[])
    by_name = {m.name: m for m in res.metrics}
    assert by_name["global_tier1_budget"].status == "error"
    assert by_name["global_plugin_freeze"].status == "ok"
    assert by_name["workspace_tier1_budget"].status == "ok"
    assert by_name["overlap_and_triggers"].status == "warning"
    assert len(res.remediations) >= 1

    doc = run_doctor(cfg, target_dir=ws, check_scale=True, gemini_config_dir=gemini_cfg)
    assert doc.scale_check is not None
    assert doc.status == "error"


def test_mcp_and_cli_doctor_scale(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("AGENT_FORGE_HOME", str(tmp_path / "home"))
    raw = forge_doctor(target_path=str(Path(__file__).resolve().parents[1]), check_scale=True)
    parsed = json.loads(raw)
    assert "scale=" in parsed["summary_one_line"]
    assert parsed["metrics"]["scale_check"] is not None

    repo_root = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        [
            sys.executable,
            str(repo_root / "forge.py"),
            "doctor",
            "--scale",
            "--json",
            "--target",
            str(repo_root),
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode in (0, 1)
    payload = json.loads(proc.stdout)
    assert payload["scale_check"] is not None
