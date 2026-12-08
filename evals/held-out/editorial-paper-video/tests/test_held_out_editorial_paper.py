"""Held-out verification for editorial-paper-video against the v3 reference paper."""

import re
from pathlib import Path


def test_held_out_paper_v3_quality() -> None:
    repo_root = Path(__file__).resolve().parents[4]
    paper = repo_root / "examples" / "agent-forge-overview-video" / "paper-v3.html"
    assert paper.is_file(), f"Missing reference paper: {paper}"
    html = paper.read_text(encoding="utf-8")

    # 1. Strict monochrome IEEE canvas + zero fade-in/out
    assert "#FFFFFF" in html
    assert "#111111" in html
    assert "two-col" in html
    assert "Algorithm 1" in html
    assert "prefers-reduced-motion" in html
    assert "opacity: 0" not in html.lower()

    # 2. Synchronized multi-chart heartbeat + accessible SVGs
    assert "<title" in html and "<desc" in html
    assert "function tick(" in html
    assert "stepChart" in html or "step-chart" in html
    assert "cand-bars" in html
    assert "version-strip" in html

    # 3. Process coverage & plain-language lint (no unexplained jargon)
    assert "Beispiel" in html
    for banned in ("ablation", "egress", "tainted", "schema-bloat", "context-bloat"):
        assert not re.search(rf"\b{banned}\b", html, re.IGNORECASE)
