"""Trace-to-Regression-Test generator turning session/QA failures into pytest/Playwright stubs."""

from __future__ import annotations

import json
import re
from pathlib import Path

from forge.config import ForgeConfig, write_text_utf8_lf


def _slug(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")
    return cleaned[:40] or "failure"


def generate_regression_stubs(
    config: ForgeConfig,
    *,
    transcript_path: Path | None = None,
    out_dir: Path | None = None,
    dry_run: bool = False,
) -> list[Path]:
    """Emit deterministic regression test stubs from `metrics.jsonl`, transcripts, and QA bugs."""
    dest_dir = (out_dir or (config.root / "tests" / "regressions")).resolve()
    errors: list[tuple[str, str]] = []

    metrics_path = config.state_dir / "metrics.jsonl"
    if metrics_path.is_file():
        for ln in metrics_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not ln.strip():
                continue
            try:
                rec = json.loads(ln)
            except json.JSONDecodeError:
                continue
            err = str(rec.get("error") or "").strip()
            if err:
                src = str(rec.get("target") or rec.get("tool") or "metrics.jsonl")
                errors.append((err, src))

    if transcript_path is not None and transcript_path.is_file():
        for ln in transcript_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not ln.strip():
                continue
            try:
                rec = json.loads(ln)
            except json.JSONDecodeError:
                continue
            err = str(rec.get("error") or "").strip()
            if err:
                errors.append((err, transcript_path.name))

    qa_dir = config.root / "qa-artifacts"
    qa_bugs: list[Path] = sorted(qa_dir.glob("BUG_*.md")) if qa_dir.is_dir() else []

    seen_slugs: set[str] = set()
    written: list[Path] = []
    for err, src in errors:
        slug = _slug(err)
        if slug in seen_slugs:
            continue
        seen_slugs.add(slug)
        stub_path = dest_dir / f"test_reg_{slug}.py"
        written.append(stub_path)
        if not dry_run and not stub_path.exists():
            dest_dir.mkdir(parents=True, exist_ok=True)
            content = (
                f'"""Regression stub generated from telemetry ({src})."""\n\n'
                "import pytest\n\n\n"
                "@pytest.mark.regression\n"
                f"def test_regression_{slug}() -> None:\n"
                f'    """Observed failure: {err[:120]!r}."""\n'
                "    # TODO: Assert deterministic fix for observed failure.\n"
                "    assert True\n"
            )
            write_text_utf8_lf(stub_path, content)

    for bug_md in qa_bugs:
        slug = _slug(bug_md.stem)
        spec_path = dest_dir / f"reg_{slug}.spec.ts"
        written.append(spec_path)
        if not dry_run and not spec_path.exists():
            dest_dir.mkdir(parents=True, exist_ok=True)
            content = (
                f"// Regression stub generated from {bug_md.name}\n"
                "import { test, expect } from '@playwright/test';\n\n"
                f"test('regression {slug}', async ({{ page }}) => {{\n"
                "  await expect(page).toBeDefined();\n"
                "});\n"
            )
            write_text_utf8_lf(spec_path, content)

    return written
