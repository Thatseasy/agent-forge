"""Tests for Team & Playbook Memory (`PLAYBOOK.md`, `INDEX.md`, `retro --team`, reuse)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from forge.cli import app
from forge.config import ForgeConfig, estimate_tokens
from forge.discovery import DiscoveryCollector
from forge.mcp_server import forge_evolve
from forge.sourcer import run_sourcing
from forge.sync import CloudExporter
from forge.units import (
    MAX_PLAYBOOK_TOKENS,
    UnitManager,
    UnitManifest,
    lookup_team_playbooks,
    record_team_playbook,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _prepare_unit_sandbox(tmp_path: Path) -> ForgeConfig:
    root = tmp_path / "forge-ws"
    (root / "library" / "profiles").mkdir(parents=True)
    (root / "library" / "skills").mkdir(parents=True)
    (root / "library" / "nudges").mkdir(parents=True)
    (root / ".agents" / "hooks").mkdir(parents=True)
    (root / ".agents" / "skills").mkdir(parents=True)
    shutil.copytree(
        REPO_ROOT / "library" / "profiles", root / "library" / "profiles", dirs_exist_ok=True
    )
    shutil.copytree(
        REPO_ROOT / "library" / "skills", root / "library" / "skills", dirs_exist_ok=True
    )
    shutil.copytree(
        REPO_ROOT / ".agents" / "skills", root / ".agents" / "skills", dirs_exist_ok=True
    )
    shutil.copy2(
        REPO_ROOT / "library" / "nudges" / "skill-rules.json",
        root / "library" / "nudges" / "skill-rules.json",
    )
    shutil.copy2(
        REPO_ROOT / "library" / "nudges" / "discovery_sources.yaml",
        root / "library" / "nudges" / "discovery_sources.yaml",
    )
    shutil.copy2(REPO_ROOT / ".agents" / "hooks.json", root / ".agents" / "hooks.json")
    for hook_py in (REPO_ROOT / ".agents" / "hooks").glob("*.py"):
        shutil.copy2(hook_py, root / ".agents" / "hooks" / hook_py.name)
    return ForgeConfig(root=root, home_dir=root)


def test_unit_init_creates_compact_playbook_and_sync_deploys_on_demand(tmp_path: Path) -> None:
    cfg = _prepare_unit_sandbox(tmp_path)
    mgr = UnitManager(cfg)
    udir = mgr.init_unit(
        "desktop-ui",
        description="Desktop React/Tauri UI Overhaul — Progressive Disclosure",
        profile="core-minimal",
    )
    pb_file = udir / "PLAYBOOK.md"
    assert pb_file.is_file()
    pb_text = pb_file.read_text(encoding="utf-8")
    assert estimate_tokens(pb_text) < MAX_PLAYBOOK_TOKENS
    assert "Progressive Disclosure" in pb_text

    target = tmp_path / "target-app"
    rep = mgr.sync_unit("desktop-ui", target, dry_run=False)
    assert rep.playbook_synced is True
    assert "Desktop React/Tauri UI Overhaul" in rep.playbook_summary
    synced_pb = target / ".agents" / "unit-desktop-ui-PLAYBOOK.md"
    assert synced_pb.is_file()
    raw = synced_pb.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" not in raw


def test_record_team_playbook_from_benchmark_respects_600_token_cap_and_updates_index(
    tmp_path: Path,
) -> None:
    cfg = _prepare_unit_sandbox(tmp_path)
    mgr = UnitManager(cfg)
    udir = mgr.init_unit("tauri-overhaul", description="Desktop UI Overhaul")

    bench_path = udir / "BENCHMARK.json"
    bench_path.write_text(
        json.dumps(
            {
                "suite_id": "ui-overhaul-suite",
                "timestamp": "2026-12-01T10:00:00Z",
                "arms": {
                    "underdog": {
                        "skill_name": "impeccable",
                        "passes": 11,
                        "trials": 12,
                        "pass_pow_k": 0.84,
                        "value_score": 0.72,
                    }
                },
                "judge": {"winner": "underdog"},
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )

    verbose_note = " ".join(["Detail"] * 220)
    rec = record_team_playbook(
        cfg,
        domain="tauri-overhaul",
        problem_class="Desktop React/Tauri UI Overhaul — Progressive Disclosure",
        team_roles={
            "impeccable": f"Visual restraint & anti-clutter ({verbose_note})",
            "composition-patterns": f"React compound components & context ({verbose_note})",
            "information-architecture-navigation": "Menu taxonomy & breadcrumbs",
        },
        synergies=[
            f"Visual restraint prevents clutter in compound slots ({verbose_note}).",
            "IA taxonomy stabilizes modal vs route boundaries.",
        ],
        blind_spots=[
            "Tauri drag-regions and OS window chrome",
            f"Mica translucency & native desktop hotkeys ({verbose_note})",
        ],
        benchmark_path=bench_path,
        keywords=["react", "tauri", "desktop", "ui"],
        unit_dir=udir,
    )

    assert rec.token_estimate < MAX_PLAYBOOK_TOKENS
    assert rec.unit_manifest_updated is True
    pb_path = Path(rec.playbook_path)
    idx_path = Path(rec.index_path)
    assert pb_path.is_file()
    assert idx_path.is_file()
    for p in (pb_path, idx_path):
        raw = p.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf")
        assert b"\r\n" not in raw

    pb_text = pb_path.read_text(encoding="utf-8")
    assert "ui-overhaul-suite" in pb_text
    assert "impeccable" in pb_text
    assert "composition-patterns" in pb_text
    assert "Tauri drag-regions" in pb_text

    manifest = UnitManifest.load(udir)
    assert manifest.synergies is not None
    assert "impeccable" in manifest.synergies.team_roles

    matches = lookup_team_playbooks(cfg, ["tauri", "react"])
    assert matches and matches[0].domain == "tauri-overhaul"
    assert set(matches[0].skills) == {
        "impeccable",
        "composition-patterns",
        "information-architecture-navigation",
    }


def test_discover_sourcer_and_cloud_sync_reuse_playbook_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _prepare_unit_sandbox(tmp_path)
    record_team_playbook(
        cfg,
        domain="web-cro-seo",
        problem_class="High-converting local business web UI & technical SEO",
        team_roles={
            "cro": "Conversion copy & hero hierarchy",
            "seo-audit": "Technical sitemap, robots, schema.org checks",
            "playwright-triage": "Live console/layout verification",
        },
        synergies=["CRO copy aligns above-the-fold layout while SEO keeps semantic structure."],
        blind_spots=["Server-side caching headers require host config inspection."],
        keywords=["nextjs", "react", "seo", "cro", "web"],
    )

    # Discover reuses INDEX.md cleanly
    collector = DiscoveryCollector(cfg)
    cands = collector.collect(dry_run=True, query_terms=["react", "seo"])
    assert len(cands) == 1
    assert any(t.domain == "web-cro-seo" for t in collector.last_team_recommendations)

    # Intelligence-Sourcer surfaces team recommendations alongside primary docs
    web_proj = tmp_path / "web-site"
    web_proj.mkdir()
    (web_proj / "package.json").write_text(
        json.dumps({"name": "web-site", "dependencies": {"next": "16.0.0", "react": "19.0.0"}})
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    src_report = run_sourcing(web_proj, config=cfg, dry_run=True, write_artifacts=True)
    assert any(t["domain"] == "web-cro-seo" for t in src_report.recommended_teams)
    rec_md = (web_proj / "SOURCES_RECOMMENDATION.md").read_text(encoding="utf-8")
    assert "Recommended Skill Teams" in rec_md
    assert "web-cro-seo" in rec_md

    # CloudExporter mirrors playbooks to Obsidian & Notion dry-run payloads
    monkeypatch.setenv("AGENT_FORGE_HOME", str(cfg.root))
    exporter = CloudExporter(cfg)
    obs = exporter.export_obsidian(dry_run=True)
    assert any("Playbooks" in p and p.endswith("INDEX.md") for p in obs.exported_files)
    assert any(p.endswith("web-cro-seo-PLAYBOOK.md") for p in obs.exported_files)

    noti = exporter.export_notion(dry_run=True)
    payload = json.loads(Path(noti.exported_files[0]).read_text(encoding="utf-8"))
    assert any(
        item["properties"]["Name"]["title"][0]["text"]["content"] == "Playbook: web-cro-seo"
        for item in payload
    )


def test_cli_retro_team_unit_record_list_and_mcp_evolve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home_dir = _prepare_unit_sandbox(tmp_path).root
    monkeypatch.delenv("FORGE_ROOT", raising=False)
    monkeypatch.setenv("AGENT_FORGE_HOME", str(home_dir))
    ext_ws = tmp_path / "ext_ws"
    ext_ws.mkdir()
    monkeypatch.chdir(ext_ws)

    runner = CliRunner()
    res_retro = runner.invoke(
        app,
        [
            "retro",
            "--team",
            "--unit",
            "python-cli-team",
            "--problem-class",
            "Deterministic Python CLI architecture",
            "--role",
            "python-cli-clean=Small cohesive CLI commands",
            "--role",
            "uv-project-setup=Isolated uv test runner",
            "--synergy",
            "Tight CLI boundaries + reproducible uv runs keep tests fast.",
            "--blind-spot",
            "GUI event loops require async host integration.",
            "--keyword",
            "python",
            "--keyword",
            "cli",
        ],
    )
    assert res_retro.exit_code == 0, res_retro.output
    assert "Recorded team playbook" in res_retro.output

    res_record = runner.invoke(
        app,
        [
            "unit",
            "record",
            "python-cli-team",
            "--problem-class",
            "Deterministic Python CLI architecture v2",
            "--role",
            "python-cli-clean=CLI command wrappers",
            "--synergy",
            "Minimal diff discipline pairs cleanly with strict mypy.",
            "--blind-spot",
            "Native OS installers remain out of scope.",
        ],
    )
    assert res_record.exit_code == 0, res_record.output

    res_list = runner.invoke(app, ["unit", "list"])
    assert res_list.exit_code == 0, res_list.output
    assert "python-cli-team" in res_list.output
    assert "Deterministic Python CLI architecture v2" in res_list.output

    mcp_res = json.loads(
        forge_evolve(
            action="retro",
            target_path=str(ext_ws),
            options_json=json.dumps(
                {
                    "mode": "team",
                    "unit": "mcp-team-smoke",
                    "problem_class": "MCP slim smoke team",
                    "dry_run": True,
                }
            ),
        )
    )
    assert mcp_res["status"] == "ok"
    assert mcp_res["metrics"]["domain"] == "mcp-team-smoke"
    assert mcp_res["metrics"]["token_estimate"] < MAX_PLAYBOOK_TOKENS
