from service import health_status


def test_health_status() -> None:
    assert health_status("agent-forge") == {"service": "agent-forge", "status": "ok"}
