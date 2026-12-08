"""Deterministic verification tests for editorial-paper-video suite."""

import re
from pathlib import Path

PAPER = Path(__file__).resolve().parents[1] / "paper.html"


def test_monochrome_ieee_canvas() -> None:
    html = PAPER.read_text(encoding="utf-8")
    assert "#FFFFFF" in html or "#ffffff" in html
    assert "#111111" in html
    assert "two-col" in html
    assert "Algorithm 1" in html
    assert "prefers-reduced-motion" in html
    assert "opacity: 0" not in html.lower()


def test_synchronized_heartbeat() -> None:
    html = PAPER.read_text(encoding="utf-8")
    assert "<svg" in html
    assert "<title>" in html and "<desc>" in html
    assert "function tick(" in html


def test_plain_language_and_coverage() -> None:
    html = PAPER.read_text(encoding="utf-8")
    assert "Beispiel" in html
    # No unexplained raw jargon terms without context
    for banned in ("egress", "tainted", "schema-bloat", "context-bloat"):
        assert not re.search(rf"\b{banned}\b", html, re.IGNORECASE)
