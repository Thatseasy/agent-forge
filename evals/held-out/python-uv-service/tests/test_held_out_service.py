"""Held-out verification for python-uv-service."""

from pathlib import Path
import sys


def test_held_out_service_contract() -> None:
    fixture = Path(__file__).resolve().parents[3] / "suites" / "python-uv-service" / "fixture"
    sys.path.insert(0, str(fixture))
    try:
        from service import health_status

        assert health_status("api")["status"] == "ok"
    finally:
        sys.path.pop(0)
