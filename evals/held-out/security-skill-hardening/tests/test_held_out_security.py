"""Held-out verification for security-skill-hardening."""

from pathlib import Path

from forge.gate.redteam import run_skill_redteam
from forge.gate.security import scan_skill_security


def test_held_out_sample_skill_clean() -> None:
    sdir = (
        Path(__file__).resolve().parents[3]
        / "suites"
        / "security-skill-hardening"
        / "fixture"
        / "sample_skill"
    )
    assert scan_skill_security(sdir, run_external=False).safe is True
    assert run_skill_redteam(sdir).safe is True
