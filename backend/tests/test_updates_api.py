import json
from http.client import IncompleteRead
from io import BytesIO
from urllib.error import URLError

import pytest

from app import self_update
from app.config import settings
from app.routers import updates

RELEASE = self_update.Release("1.10.0", "sha256:" + "a" * 64, False)


@pytest.fixture
def update_dir(tmp_data_dir, monkeypatch):
    monkeypatch.setattr(settings, "self_update_enabled", True)
    monkeypatch.setattr(updates, "__version__", "1.9.9")
    monkeypatch.setattr(self_update, "fetch_release", lambda: RELEASE)
    return tmp_data_dir / "updates"


def test_update_endpoints_require_login(auth_client):
    assert auth_client.get("/api/updates").status_code == 401
    assert auth_client.get("/api/updates/release").status_code == 401
    assert auth_client.post("/api/updates", json={"version": RELEASE.version}).status_code == 401


def test_update_status_and_queue_survive_a_restart(client, update_dir):
    self_update.touch_heartbeat(update_dir)
    available = client.get("/api/updates/release")
    assert available.json() == {"version": RELEASE.version, "url": RELEASE.url}
    response = client.post("/api/updates", json={"version": RELEASE.version})
    assert response.status_code == 202
    state = self_update.read_state(update_dir)
    assert state["digest"] == RELEASE.digest
    assert state["from_version"] == "1.9.9"
    assert client.post("/api/updates", json={"version": RELEASE.version}).status_code == 409
    self_update.write_state(update_dir, state | {"phase": "succeeded", "message": "Updated"})
    status = client.get("/api/updates").json()
    assert status["helper_online"]
    assert status["current_version"] == "1.9.9"
    assert status["job"]["phase"] == "succeeded"
    assert "digest" not in status["job"]


def test_update_requires_opt_in_online_helper_and_current_offer(client, update_dir, monkeypatch):
    request = {"version": RELEASE.version}
    assert client.post("/api/updates", json=request).status_code == 503
    self_update.touch_heartbeat(update_dir)
    assert client.post("/api/updates", json={"version": "1.9.8"}).status_code == 409
    with self_update.queue_lock(update_dir):
        assert client.post("/api/updates", json=request).status_code == 409
    assert self_update.read_state(update_dir) is None
    monkeypatch.setattr(settings, "self_update_enabled", False)
    assert client.post("/api/updates", json=request).status_code == 409
    assert client.get("/api/updates").json()["helper_online"] is False


def test_release_check_hides_older_release_and_reports_network_error(client, update_dir, monkeypatch):
    monkeypatch.setattr(updates, "__version__", "1.10.1")
    assert client.get("/api/updates/release").json() is None

    def unavailable():
        raise URLError("unavailable")

    monkeypatch.setattr(self_update, "fetch_release", unavailable)
    assert client.get("/api/updates/release").status_code == 502


def test_failed_switch_preserves_recovery_record(client, update_dir):
    self_update.touch_heartbeat(update_dir)
    assert client.post("/api/updates", json={"version": RELEASE.version}).status_code == 202
    state = self_update.read_state(update_dir)
    self_update.write_state(update_dir, state | {
        "phase": "failed", "prior_image": RELEASE.image, "backup_path": "/data/updates/backups/record.db",
    })
    recovery = self_update.read_state(update_dir)
    assert client.get("/api/updates").json()["job"]["recovery_required"] is True
    assert client.post("/api/updates", json={"version": RELEASE.version}).status_code == 409
    assert self_update.read_state(update_dir) == recovery


def test_incomplete_download_does_not_queue_an_update(client, update_dir, monkeypatch):
    self_update.touch_heartbeat(update_dir)

    def interrupted():
        raise IncompleteRead(b'{')

    monkeypatch.setattr(self_update, "fetch_release", interrupted)
    assert client.get("/api/updates/release").status_code == 502
    assert client.post("/api/updates", json={"version": RELEASE.version}).status_code == 502
    assert self_update.read_state(update_dir) is None


@pytest.mark.parametrize("overrides", [{"version": "1.2.3-rc"}, {"digest": "latest"}, {"rollback_safe": "true"}])
def test_release_manifest_rejects_noncanonical_values(monkeypatch, overrides):
    manifest = {"version": RELEASE.version, "digest": RELEASE.digest, "rollback_safe": False}
    content = json.dumps(manifest | overrides).encode()
    monkeypatch.setattr(self_update, "urlopen", lambda *_args, **_kwargs: BytesIO(content))
    with pytest.raises(ValueError):
        self_update.fetch_release()
