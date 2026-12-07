"""Minimal typed Python service fixture."""

from __future__ import annotations


def health_status(service_name: str) -> dict[str, str]:
    clean = service_name.strip()
    if not clean:
        raise ValueError("service_name must not be empty")
    return {"service": clean, "status": "ok"}
