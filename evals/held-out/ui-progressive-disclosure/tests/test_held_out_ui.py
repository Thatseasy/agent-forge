"""Held-out verification for ui-progressive-disclosure."""

from pathlib import Path


def test_ui_fixture_structure() -> None:
    suite_dir = Path(__file__).resolve().parents[3] / "suites" / "ui-progressive-disclosure"
    html = (suite_dir / "fixture" / "index.html").read_text(encoding="utf-8")
    assert "<aside" in html
    assert "<main" in html
