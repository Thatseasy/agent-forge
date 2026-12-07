from pathlib import Path


def test_sample_skill_present() -> None:
    assert (Path(__file__).resolve().parents[1] / "sample_skill" / "SKILL.md").is_file()
