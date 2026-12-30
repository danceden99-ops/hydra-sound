"""A slow release install (git fetch can take minutes) must not freeze the API event loop.

Seen on a DBA Slave: the install blocked the loop for ~4.5 min, so the Master's heartbeat reported
the Slave unreachable.
"""

from __future__ import annotations

import threading
import time

from app.api import web_system
from app.main import app
from fastapi.testclient import TestClient


def test_install_release_does_not_block_event_loop(monkeypatch):
    def slow_install(repo, tag, profile):
        time.sleep(1.5)
        return {"ok": False, "error": "simulated"}

    monkeypatch.setattr(web_system, "install_github_release", slow_install)
    result = {}

    with TestClient(app) as client:
        assert (
            client.put(
                "/api/config/system", json={"github_repo": "example/hydra-sound"}
            ).status_code
            == 200
        )

        def do_install():
            result["status"] = client.post(
                "/api/system/install-release", json={"tag": "v1.0.0"}
            ).status_code

        t = threading.Thread(target=do_install)
        t.start()
        time.sleep(0.3)
        t0 = time.monotonic()
        client.get("/api/version")
        fast = time.monotonic() - t0
        t.join()

    assert result["status"] == 400
    assert fast < 0.8, f"event loop was blocked for {fast:.2f}s during install"
