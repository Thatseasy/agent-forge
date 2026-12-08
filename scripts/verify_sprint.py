"""Unified local sprint verification runner for agent-forge."""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class GateCheck:
    """Single deterministic verification step."""

    name: str
    cmd: list[str]
    timeout_s: int


FULL_CHECKS: tuple[GateCheck, ...] = (
    GateCheck(
        name="ruff",
        cmd=[
            sys.executable,
            "-m",
            "ruff",
            "check",
            "src",
            "tests",
            ".agents/hooks",
            "forge.py",
            "scripts",
        ],
        timeout_s=60,
    ),
    GateCheck(
        name="mypy",
        cmd=[sys.executable, "-m", "mypy", "src"],
        timeout_s=120,
    ),
    GateCheck(
        name="bandit",
        cmd=[sys.executable, "-m", "bandit", "-r", "src", "-ll"],
        timeout_s=60,
    ),
    GateCheck(
        name="plugin_validate",
        cmd=[sys.executable, "forge.py", "plugin", "validate", "--strict"],
        timeout_s=60,
    ),
    GateCheck(
        name="pytest",
        cmd=[sys.executable, "-m", "pytest", "-q"],
        timeout_s=300,
    ),
)

QUICK_CHECKS: tuple[GateCheck, ...] = (
    FULL_CHECKS[0],
    FULL_CHECKS[1],
    FULL_CHECKS[2],
    GateCheck(
        name="pytest_quick",
        cmd=[
            sys.executable,
            "-m",
            "pytest",
            "tests/test_invariants.py",
            "tests/test_repo_hygiene.py",
            "-q",
        ],
        timeout_s=120,
    ),
)


def _run_check(check: GateCheck) -> tuple[bool, float, str]:
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            check.cmd,
            cwd=REPO_ROOT,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=check.timeout_s,
            check=False,
        )
        elapsed = time.perf_counter() - t0
        output = (proc.stdout + "\n" + proc.stderr).strip()
        return proc.returncode == 0, elapsed, output
    except subprocess.TimeoutExpired:
        elapsed = time.perf_counter() - t0
        return False, elapsed, f"Timed out after {check.timeout_s}s"
    except OSError as exc:
        elapsed = time.perf_counter() - t0
        return False, elapsed, f"Execution error: {exc}"


def main(argv: list[str] | None = None) -> int:
    """Run sprint verification gates and print an ASCII-safe summary."""
    parser = argparse.ArgumentParser(description="Run agent-forge sprint verification gates.")
    parser.add_argument(
        "--quick",
        action="store_true",
        help="Run ruff, mypy, bandit, and invariant/hygiene pytest checks only.",
    )
    args = parser.parse_args(argv)
    checks = QUICK_CHECKS if args.quick else FULL_CHECKS

    all_passed = True
    for check in checks:
        ok, elapsed, output = _run_check(check)
        tag = "[PASS]" if ok else "[FAIL]"
        print(f"{tag} {check.name:<16} ({elapsed:.2f}s)")
        if not ok:
            all_passed = False
            if output:
                tail = "\n".join(output.splitlines()[-25:])
                print(f"--- {check.name} output ---\n{tail}\n--- end {check.name} ---")

    return 0 if all_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
