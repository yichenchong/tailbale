import json
from http.client import IncompleteRead
from io import BytesIO
from urllib.error import URLError

import pytest

from app import self_update
from app.config import settings
from app.routers import updates

RELEASE = self_update.Release("1.10.0", "sha256:" + "a" * 64, False)
SUBMISSION = {"version": RELEASE.version, "id": "1" * 32, "prior_job_id": None}


@pytest.fixture
def update_dir(tmp_data_dir, monkeypatch):
    monkeypatch.setattr(settings, "self_update_enabled", True)
    monkeypatch.setattr(updates, "__version__", "1.9.9")
    monkeypatch.setattr(self_update, "fetch_release", lambda: RELEASE)
    return tmp_data_dir / "updates"


def test_update_endpoints_require_login(auth_client):
    assert auth_client.get("/api/updates").status_code == 401
    assert auth_client.get("/api/updates/release").status_code == 401
    assert auth_client.post("/api/updates", json=SUBMISSION).status_code == 401


def test_update_status_and_queue_survive_a_restart(client, update_dir):
    self_update.touch_heartbeat(update_dir)
    available = client.get("/api/updates/release")
    assert available.json() == {
        "current_version": "1.9.9", "release": {"version": RELEASE.version, "url": RELEASE.url},
    }
    response = client.post("/api/updates", json=SUBMISSION)
    assert response.status_code == 202
    state = self_update.read_state(update_dir)
    assert state["digest"] == RELEASE.digest
    assert state["from_version"] == "1.9.9"
    assert client.post("/api/updates", json=SUBMISSION | {"id": "2" * 32}).status_code == 409
    self_update.write_state(update_dir, state | {"phase": "succeeded", "message": "Updated"})
    status = client.get("/api/updates").json()
    assert status["helper_online"]
    assert status["current_version"] == "1.9.9"
    assert status["job"]["phase"] == "succeeded"
    assert "digest" not in status["job"]


def test_update_requires_opt_in_online_helper_and_current_offer(client, update_dir, monkeypatch):
    request = SUBMISSION
    assert client.post("/api/updates", json=request).status_code == 503
    self_update.touch_heartbeat(update_dir)
    assert client.post("/api/updates", json=SUBMISSION | {"version": "1.9.8"}).status_code == 410
    with self_update.queue_lock(update_dir):
        response = client.post("/api/updates", json=request)
        assert response.status_code == 503
        assert "queue is busy" in response.json()["detail"]
    assert self_update.read_state(update_dir) is None
    assert client.post("/api/updates", json=request).json()["id"] == request["id"]
    monkeypatch.setattr(settings, "self_update_enabled", False)
    assert client.post("/api/updates", json=request).status_code == 409
    assert client.get("/api/updates").json()["helper_online"] is False


def test_update_cannot_queue_when_helper_stops_during_release_check(client, update_dir, monkeypatch):
    self_update.touch_heartbeat(update_dir)

    def fetch():
        (update_dir / "heartbeat").unlink()
        return RELEASE

    monkeypatch.setattr(self_update, "fetch_release", fetch)
    assert client.post("/api/updates", json=SUBMISSION).status_code == 503
    assert self_update.read_state(update_dir) is None


def test_release_check_hides_older_release_and_reports_network_error(client, update_dir, monkeypatch):
    monkeypatch.setattr(updates, "__version__", "1.10.1")
    assert client.get("/api/updates/release").json() == {"current_version": "1.10.1", "release": None}

    def unavailable():
        raise URLError("unavailable")

    monkeypatch.setattr(self_update, "fetch_release", unavailable)
    assert client.get("/api/updates/release").status_code == 502


def test_failed_switch_preserves_recovery_record(client, update_dir):
    self_update.touch_heartbeat(update_dir)
    assert client.post("/api/updates", json=SUBMISSION).status_code == 202
    state = self_update.read_state(update_dir)
    self_update.write_state(update_dir, state | {
        "phase": "failed", "prior_image": RELEASE.image, "backup_path": "/data/updates/backups/record.db",
    })
    recovery = self_update.read_state(update_dir)
    assert client.get("/api/updates").json()["job"]["recovery_required"] is True
    assert client.post("/api/updates", json=SUBMISSION | {"id": "2" * 32}).status_code == 409
    assert self_update.read_state(update_dir) == recovery

    self_update.write_state(update_dir, recovery | {"recovery_acknowledged": True})
    acknowledged = self_update.read_state(update_dir)
    retry = client.post("/api/updates", json=SUBMISSION)
    assert retry.status_code == 202
    assert retry.json()["phase"] == "failed"
    assert retry.json()["recovery_required"] is False
    assert self_update.read_state(update_dir) == acknowledged
    new_id = {"id": "2" * 32, "prior_job_id": SUBMISSION["id"]}
    assert client.post("/api/updates", json=SUBMISSION | new_id).json()["phase"] == "queued"


def test_incomplete_download_does_not_queue_an_update(client, update_dir, monkeypatch):
    self_update.touch_heartbeat(update_dir)

    def interrupted():
        raise IncompleteRead(b'{')

    monkeypatch.setattr(self_update, "fetch_release", interrupted)
    assert client.get("/api/updates/release").status_code == 502
    assert client.post("/api/updates", json=SUBMISSION).status_code == 502
    assert self_update.read_state(update_dir) is None


def test_retried_submission_cannot_create_a_second_job(client, update_dir):
    self_update.touch_heartbeat(update_dir)
    assert client.post("/api/updates", json=SUBMISSION).status_code == 202
    submitted = self_update.read_state(update_dir)
    self_update.write_state(update_dir, submitted | {"phase": "rolled_back"})
    with self_update.queue_lock(update_dir):
        response = client.post("/api/updates", json=SUBMISSION)
    assert response.status_code == 202
    assert response.json()["phase"] == "rolled_back"

    later = SUBMISSION | {"id": "2" * 32, "prior_job_id": submitted["id"]}
    assert client.post("/api/updates", json=later).status_code == 202
    self_update.write_state(update_dir, self_update.read_state(update_dir) | {"phase": "rolled_back"})
    assert client.post("/api/updates", json=SUBMISSION).status_code == 409
    assert self_update.read_state(update_dir)["id"] == later["id"]


def test_retry_acknowledges_job_committed_while_release_changes(client, update_dir, monkeypatch):
    self_update.touch_heartbeat(update_dir)

    def publish_newer_release():
        self_update.write_state(update_dir, {
            "id": SUBMISSION["id"], "version": RELEASE.version, "from_version": "1.9.9",
            "digest": RELEASE.digest, "phase": "queued", "message": "Accepted by original request",
        })
        return self_update.Release("1.11.0", "sha256:" + "b" * 64, False)

    monkeypatch.setattr(self_update, "fetch_release", publish_newer_release)
    response = client.post("/api/updates", json=SUBMISSION)
    assert response.status_code == 202
    assert response.json()["message"] == "Accepted by original request"


def test_queue_syncs_parent_before_publishing_first_job(client, update_dir, monkeypatch):
    self_update.touch_heartbeat(update_dir)

    def fail_sync(path):
        assert path == update_dir.parent
        raise OSError("parent sync failed")

    with monkeypatch.context() as patch:
        patch.setattr(updates, "fsync_directory_strict", fail_sync)
        with pytest.raises(OSError, match="parent sync failed"):
            client.post("/api/updates", json=SUBMISSION)
    assert self_update.read_state(update_dir) is None
    assert client.post("/api/updates", json=SUBMISSION).status_code == 202


def test_unsupported_host_disables_queue_even_with_opt_in(client, update_dir, monkeypatch):
    self_update.touch_heartbeat(update_dir)
    monkeypatch.setattr(self_update, "HOST_UPDATES_SUPPORTED", False)
    assert client.get("/api/updates").json()["enabled"] is False
    assert client.post("/api/updates", json=SUBMISSION).status_code == 409


@pytest.mark.parametrize("overrides", [{"version": "1.2.3-rc"}, {"digest": "latest"}, {"rollback_safe": "true"}])
def test_release_manifest_rejects_noncanonical_values(monkeypatch, overrides):
    manifest = {"version": RELEASE.version, "digest": RELEASE.digest, "rollback_safe": False}
    content = json.dumps(manifest | overrides).encode()
    monkeypatch.setattr(self_update, "urlopen", lambda *_args, **_kwargs: BytesIO(content))
    with pytest.raises(ValueError):
        self_update.fetch_release()
