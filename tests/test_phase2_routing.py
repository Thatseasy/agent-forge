"""Tests for Phase 2: Distractor-Aware Trigger Eval and Skill++ Metadata Optimizer."""

from __future__ import annotations

from pathlib import Path

from forge.benchmark.models import EvalSuite, EvalTask
from forge.benchmark.trigger_eval import evaluate_triggers, sample_distractor_dirs
from forge.config import ForgeConfig
from forge.refine.metadata_opt import optimize_skill_metadata


def _mk_skill(base: Path, name: str, desc: str, body: str = "") -> Path:
    sdir = base / name
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {desc}\n---\n\n# {name}\n{body}\n",
        encoding="utf-8",
        newline="\n",
    )
    return sdir


def test_distractor_trigger_eval_and_skillpp_metadata_optimizer(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    home = tmp_path / "home"
    # Target skill initially has vague description so competitor wins & near-miss triggers
    target_skill = _mk_skill(
        ws / ".agents" / "skills",
        "menu-clarity",
        "Use when editing frontend code and python scripts.",
    )
    # Strong distractor competing on frontend menus
    comp_dir = tmp_path / "distractors"
    _mk_skill(
        comp_dir,
        "generic-react-helper",
        "Use when editing frontend code, buttons, dialogs, and popovers in React.",
    )
    for idx in range(5):
        _mk_skill(
            home / "library" / "units" / "misc" / "skills",
            f"cold-skill-{idx}",
            f"Use when handling unrelated domain task {idx}.",
        )

    suite = EvalSuite(
        suite_id="menu-suite",
        domain="ui",
        tasks=[
            EvalTask(
                id="t1",
                prompt="Refactor sidebar drawer popover menu hierarchy for clarity.",
            ),
            EvalTask(
                id="t2",
                prompt="Consolidate toolbar checkboxes into a compact plus action menu.",
            ),
        ],
        near_miss_prompts=[
            "Write python scripts for database migration.",
        ],
    )

    cfg = ForgeConfig(root=ws, home_dir=home)
    sampled = sample_distractor_dirs(cfg, exclude_names={"menu-clarity"}, limit=10)
    assert len(sampled) == 5

    dist_dirs = [comp_dir / "generic-react-helper", *sampled]
    before = evaluate_triggers(suite, [target_skill], distractor_dirs=dist_dirs)[0]
    assert before.distractor_count == 6
    assert before.false_positives == 1

    prop = optimize_skill_metadata(
        target_skill, suite, distractor_dirs=dist_dirs, write_candidate=True
    )
    assert prop.improved is True
    assert prop.f1_after > prop.f1_before
    assert prop.top1_after >= prop.top1_before
    assert (target_skill / "SKILL.meta_opt.md").is_file()
