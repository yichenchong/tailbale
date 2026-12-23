"""Host helper tests: no Docker daemon, network, sleeps, or real deployment."""
import importlib.util
import json
import socket
import sqlite3
import subprocess
import sys
import threading
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("tailbale_update_helper", ROOT / "update-tailbale.py")
helper = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(helper)
real_backup_database = helper.backup_database
OLD = "ghcr.io/yichenchong/tailbale@sha256:" + "a" * 64
NEW = "ghcr.io/yichenchong/tailbale@sha256:" + "b" * 64


@pytest.fixture
def update(tmp_path, monkeypatch):
    project = tmp_path / "project"
    (project / helper.HOST_STATE_DIR).mkdir(parents=True)
    directory = tmp_path / "data" / "updates"
    directory.mkdir(parents=True)
    (directory.parent / "db").mkdir()
    (directory.parent / "db" / "tailbale.db").touch()
    (project / helper.HOST_STATE_DIR / helper.ACTIVE_QUEUE_NAME).write_text(json.dumps(str(directory)))
    helper.pin_image(project, OLD)
    store = {"state": {
        "id": "1" * 32, "version": "1.2.0", "digest": "sha256:" + "b" * 64,
        "from_version": "1.1.0", "phase": "queued", "message": "Queued", "updated_at": 0,
    }}
    events = []

    def write_state(_directory, state):
        store["state"] = deepcopy(state)
        events.append(state["phase"])

    monkeypatch.setattr(helper, "read_state", lambda _directory: deepcopy(store["state"]))
    monkeypatch.setattr(helper, "write_state", write_state)
    release = SimpleNamespace(version="1.2.0", digest="sha256:" + "b" * 64, image=NEW, rollback_safe=True)
    monkeypatch.setattr(helper, "fetch_release", lambda: release)

    def backup(source, destination):
        assert source == directory.parent / "db" / "tailbale.db"
        assert compose.stopped
        events.append("backup")
        destination.parent.mkdir(exist_ok=True)
        destination.write_bytes(b"retained backup")

    monkeypatch.setattr(helper, "backup_database", backup)

    class FakeCompose:
        image = OLD
        version = "1.1.0"
        fail_candidate = False
        interrupt = False
        interrupt_before_stop = False
        stopped = False
        fail_pull = False
        fail_rollback = False
        docker_unavailable = False
        deployment = "original deployment"

        def freeze(self):
            return directory.parent

        def running_version(self, image, data):
            assert data == directory.parent
            if self.image != image:
                raise ValueError("running image changed")
            return self.version

        def prepare_recovery_target(self, candidate, prior, data):
            assert data == directory.parent
            if self.image not in {candidate, prior}:
                raise ValueError("the deployment was replaced")

        def pull(self, image):
            assert image == NEW
            events.append("pull")
            if self.fail_pull:
                raise RuntimeError("private subprocess stderr must never reach state")

        def stop_for_backup(self, image, data):
            assert image == OLD and data == directory.parent
            assert store["state"]["phase"] == "backing_up"
            if self.interrupt_before_stop:
                raise KeyboardInterrupt("simulated power loss before stop")
            events.append("stop")
            self.stopped = True

        def require_stopped(self, image, data):
            assert image == OLD and data == directory.parent
            assert self.stopped

        def recreate(self, image):
            assert image == helper.read_pin(project)
            if self.docker_unavailable:
                raise helper.DockerCommandError("Docker temporarily unavailable")
            events.append(("recreate", image))
            if image == NEW:
                assert Path(store["state"]["backup_path"]).is_file()
                assert self.stopped or self.image == NEW
            assert store["state"]["prior_image"] == OLD
            self.image = image
            self.stopped = False
            if self.interrupt:
                raise KeyboardInterrupt("simulated power loss")

        def wait_healthy(self, image, version, data):
            assert data == directory.parent
            events.append(("healthy", image, version))
            if (self.fail_candidate and image == NEW) or (self.fail_rollback and image == OLD):
                raise helper.CandidateUnhealthy("unhealthy")

    compose = FakeCompose()
    return SimpleNamespace(
        project=project, directory=directory, state=store, events=events,
        compose=compose, release=release,
        run=lambda: helper.run_queue(project, compose),
    )


def test_online_backup_contains_committed_wal_and_preserves_live_database(tmp_path):
    source = tmp_path / "tailbale.db"
    connection = sqlite3.connect(source)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA wal_autocheckpoint=0")
        connection.execute("CREATE TABLE records (value TEXT)")
        connection.execute("INSERT INTO records VALUES ('committed WAL content')")
        connection.commit()
        assert Path(str(source) + "-wal").is_file()
        destination = tmp_path / "backups" / "copy.db"
        helper.backup_database(source, destination)
        with sqlite3.connect(destination) as backup:
            assert backup.execute("SELECT value FROM records").fetchall() == [("committed WAL content",)]
            assert backup.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert connection.execute("SELECT value FROM records").fetchone() == ("committed WAL content",)
        assert destination.stat().st_mode & 0o777 == 0o600
    finally:
        connection.close()


def test_success_pulls_and_backs_up_before_durable_switch(update):
    update.run()
    assert update.events == [
        "pulling", "pull", "backing_up", "stop", "backup", "switching", ("recreate", NEW),
        ("healthy", NEW, "1.2.0"), "succeeded",
    ]
    state = update.state["state"]
    assert state["prior_image"] == OLD
    assert state["rollback_allowed"] is True
    assert Path(state["backup_path"]).read_bytes() == b"retained backup"
    assert helper.read_pin(update.project) == NEW


def test_snapshot_contains_writes_committed_before_an_interrupted_stop(update, monkeypatch):
    database = update.directory.parent / "db" / "tailbale.db"
    with sqlite3.connect(database) as source:
        source.execute("CREATE TABLE history (entry TEXT)")

    def backup(source, destination):
        assert update.compose.stopped
        real_backup_database(source, destination)

    monkeypatch.setattr(helper, "backup_database", backup)
    update.compose.interrupt_before_stop = True
    update.release.rollback_safe = False
    with pytest.raises(KeyboardInterrupt):
        update.run()
    assert not update.compose.stopped
    with sqlite3.connect(database) as source:
        source.execute("INSERT INTO history VALUES ('last committed write')")

    update.compose.interrupt_before_stop = False
    update.compose.fail_candidate = True
    update.run()
    job = update.state["state"]
    assert helper.requires_recovery(job)
    with sqlite3.connect(job["backup_path"]) as restored:
        assert restored.execute("SELECT entry FROM history").fetchall() == [("last committed write",)]


def test_backup_failure_restarts_prior_even_if_candidate_is_incompatible(update, monkeypatch):
    def fail_backup(*_args):
        raise OSError("no space for backup")

    update.release.rollback_safe = False
    monkeypatch.setattr(helper, "backup_database", fail_backup)
    update.run()
    assert update.state["state"]["phase"] == "rolled_back"
    assert ("recreate", NEW) not in update.events
    assert not update.compose.stopped
    assert helper.read_pin(update.project) == OLD


def test_failed_health_rolls_back_only_image_and_retains_backup(update):
    update.compose.fail_candidate = True
    update.run()
    assert update.state["state"]["phase"] == "rolled_back"
    assert helper.read_pin(update.project) == OLD
    assert update.events[-4:] == [
        "rolling_back", ("recreate", OLD), ("healthy", OLD, "1.1.0"), "rolled_back",
    ]
    assert Path(update.state["state"]["backup_path"]).read_bytes() == b"retained backup"


@pytest.mark.parametrize("policy,version", [(False, "1.2.0"), (True, "2.0.0")])
def test_incompatible_release_never_rolls_back_database_or_image(update, policy, version):
    update.release.rollback_safe = policy
    update.release.version = version
    update.state["state"]["version"] = version
    update.compose.fail_candidate = True
    update.run()
    assert update.state["state"]["phase"] == "failed"
    assert update.state["state"]["rollback_allowed"] is False
    assert helper.read_pin(update.project) == NEW
    assert ("recreate", OLD) not in update.events
    assert Path(update.state["state"]["backup_path"]).is_file()


def test_failed_pull_cannot_switch_or_disclose_subprocess_output(update):
    update.compose.fail_pull = True
    update.run()
    assert update.events == ["pulling", "pull", "failed"]
    assert helper.read_pin(update.project) == OLD
    assert "private subprocess" not in update.state["state"]["message"]


@pytest.mark.parametrize("drift", ["digest", "version", "running_image", "running_version"])
def test_stale_release_or_running_container_prevents_mutation(update, drift):
    if drift == "digest":
        update.release.digest = "sha256:" + "c" * 64
    elif drift == "version":
        update.release.version = "1.3.0"
    elif drift == "running_image":
        update.compose.image = NEW
    else:
        update.compose.version = "1.0.0"
    update.run()
    assert update.events == ["failed"]
    assert helper.read_pin(update.project) == OLD


def test_switching_resumes_without_replacing_backup_or_fetching_release(update, monkeypatch):
    update.compose.interrupt = True
    with pytest.raises(KeyboardInterrupt):
        update.run()
    assert update.state["state"]["phase"] == "switching"
    update.compose.interrupt = False
    update.events.clear()
    monkeypatch.setattr(helper, "fetch_release", lambda: pytest.fail("recovery must use persisted release policy"))
    update.run()
    assert update.events == [("recreate", NEW), ("healthy", NEW, "1.2.0"), "succeeded"]
    assert Path(update.state["state"]["backup_path"]).read_bytes() == b"retained backup"


def test_interrupted_rollback_resumes_previous_image(update):
    update.compose.interrupt = True
    with pytest.raises(KeyboardInterrupt):
        update.run()
    update.state["state"]["phase"] = "rolling_back"
    update.compose.interrupt = False
    update.events.clear()
    update.run()
    assert update.events == [("recreate", OLD), ("healthy", OLD, "1.1.0"), "rolled_back"]
    assert helper.read_pin(update.project) == OLD


def test_recovery_refuses_changed_pin_without_recreating_any_container(update):
    update.compose.interrupt = True
    with pytest.raises(KeyboardInterrupt):
        update.run()
    other = "ghcr.io/yichenchong/tailbale@sha256:" + "c" * 64
    helper.pin_image(update.project, other)
    update.compose.interrupt = False
    update.events.clear()
    update.run()
    assert update.events == ["failed"]
    assert helper.read_pin(update.project) == other


def test_failed_rollback_retains_both_image_and_backup_recovery_details(update):
    update.compose.fail_candidate = True
    update.compose.fail_rollback = True
    update.run()
    state = update.state["state"]
    assert state["phase"] == "failed"
    assert state["prior_image"] == OLD
    assert state["rollback_allowed"] is True
    assert Path(state["backup_path"]).is_file()


def test_compose_snapshots_data_and_only_recreates_tailbale(tmp_path, monkeypatch):
    helper.pin_image(tmp_path, OLD)
    compose = helper.Compose(tmp_path)
    commands = []
    source = {
        "x-tailbale-compatibility": "true",
        "name": "original", "services": {"tailbale": {
            "image": OLD, "environment": {"VALUE": "$$literal"},
            "volumes": [{"type": "bind", "source": str(tmp_path), "target": "/data"}],
        }},
    }

    def run(command, timeout, config=None):
        commands.append((command, timeout, config))
        return json.dumps(source) if command[-3:] == ["config", "--format", "json"] else ""

    monkeypatch.setattr(compose, "run", run)
    assert compose.freeze() == tmp_path
    source["name"] = "changed"
    source["services"]["tailbale"]["volumes"][0]["source"] = "/wrong-data"
    compose.recreate(NEW)
    command, timeout, config = commands[-1]
    assert timeout == 180
    assert command == [
        "docker", "compose", "--compatibility", "--project-directory", str(tmp_path),
        "--project-name", "original", "--env-file", "/dev/null", "-f", "-",
        "up", "-d", "--no-deps", "--no-build", "--pull", "missing",
        "--remove-orphans=false", "tailbale",
    ]
    service = json.loads(config)["services"]["tailbale"]
    assert service["image"] == NEW
    assert service["volumes"][0]["source"] == str(tmp_path)
    assert service["environment"]["VALUE"] == "$$literal"


@pytest.mark.parametrize("mount", [
    {"type": "volume", "source": "data", "target": "/data"},
    {"type": "bind", "source": "relative/data", "target": "/data"},
    {"type": "bind", "source": "/tmp/data", "target": "/other"},
])
def test_compose_refuses_non_absolute_data_bind(tmp_path, monkeypatch, mount):
    helper.pin_image(tmp_path, OLD)
    compose = helper.Compose(tmp_path)
    config = {"services": {"tailbale": {"image": OLD, "volumes": [mount]}}}
    monkeypatch.setattr(compose, "command", lambda arguments, **_kwargs: json.dumps(config))
    with pytest.raises(ValueError):
        compose.freeze()


def test_compose_rejects_symlinked_data_directory(tmp_path, monkeypatch):
    helper.pin_image(tmp_path, OLD)
    compose = helper.Compose(tmp_path)
    data = tmp_path / "actual"
    data.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(data, target_is_directory=True)
    config = {"services": {"tailbale": {"image": OLD, "volumes": [
        {"type": "bind", "source": str(alias), "target": "/data"},
    ]}}}
    monkeypatch.setattr(compose, "command", lambda *_args, **_kwargs: json.dumps(config))
    with pytest.raises(ValueError, match="canonical directory"):
        compose.freeze()


def test_compose_derives_data_source_from_resolved_configuration(tmp_path, monkeypatch):
    helper.pin_image(tmp_path, OLD)
    compose = helper.Compose(tmp_path)
    config = {"name": "project", "services": {"tailbale": {"image": OLD, "volumes": [
        {"type": "bind", "source": str(tmp_path / "host-data"), "target": "/data"},
    ]}}}
    monkeypatch.setattr(compose, "command", lambda arguments, **_kwargs: json.dumps(config))
    assert compose.freeze() == tmp_path / "host-data"


def test_compose_ignores_shell_image_override(tmp_path, monkeypatch):
    monkeypatch.setenv("TAILBALE_IMAGE", "untrusted/image:latest")
    popen = MagicMock()
    process = popen.return_value.__enter__.return_value
    process.communicate.return_value = ("", "")
    process.returncode = 0
    monkeypatch.setattr(helper.subprocess, "Popen", popen)
    helper.Compose(tmp_path).command(["config", "--format", "json"])
    assert "TAILBALE_IMAGE" not in popen.call_args.kwargs["env"]
    process.communicate.assert_called_once_with(None, timeout=60)


def test_timed_out_compose_command_kills_plugin_group_before_returning(monkeypatch):
    command = ["docker", "compose", "up"]
    popen = MagicMock()
    process = popen.return_value.__enter__.return_value
    process.pid = 415
    process.communicate.side_effect = [helper.subprocess.TimeoutExpired(command, 1), ("", "")]
    monkeypatch.setattr(helper.subprocess, "Popen", popen)
    kill_group = MagicMock()
    monkeypatch.setattr(helper.os, "killpg", kill_group)

    with pytest.raises(helper.DockerCommandError):
        helper.Compose.run(command, timeout=1)

    assert popen.call_args.kwargs["start_new_session"]
    kill_group.assert_called_once_with(process.pid, helper.signal.SIGKILL)
    assert process.communicate.call_args.args == ()


def test_compose_uses_literal_dollars_for_host_paths_and_escapes_for_replay(tmp_path, monkeypatch):
    helper.pin_image(tmp_path, OLD)
    compose = helper.Compose(tmp_path)
    data = tmp_path / "tail$bale"
    mount = {"type": "bind", "source": str(tmp_path / "tail$$bale"), "target": "/data"}
    config = {"services": {"tailbale": {"image": OLD, "volumes": [mount]}}}
    monkeypatch.setattr(compose, "command", lambda *_args, **_kwargs: json.dumps(config))
    assert compose.freeze() == data
    assert compose.config["services"]["tailbale"]["volumes"][0]["source"] == mount["source"]


@pytest.mark.parametrize("body", ['{"version":123}', "null", "{}"])
def test_candidate_health_rejects_invalid_version_response(tmp_path, monkeypatch, body):
    compose = helper.Compose(tmp_path)
    monkeypatch.setattr(compose, "run", lambda *_args: body)
    with pytest.raises(helper.CandidateUnhealthy, match="invalid version response"):
        compose.probe_version("candidate")


def test_updater_refuses_remote_docker_daemon(tmp_path, monkeypatch):
    compose = helper.Compose(tmp_path)
    monkeypatch.setattr(compose, "run", lambda *_args: "ssh://example.invalid")
    with pytest.raises(ValueError, match="requires a local Docker daemon"):
        compose.require_local_daemon()


def test_online_backup_failure_preserves_existing_backup_and_live_source(tmp_path):
    destination = tmp_path / "retained.db"
    destination.write_bytes(b"previous durable backup")
    (tmp_path / ".retained.db.tmp").write_bytes(b"abandoned backup")
    (tmp_path / ".retained.db.tmp-journal").write_bytes(b"abandoned journal")
    source = tmp_path / "missing.db"
    with pytest.raises(sqlite3.OperationalError):
        helper.backup_database(source, destination)
    assert destination.read_bytes() == b"previous durable backup"
    assert not source.exists()
    assert list(tmp_path.iterdir()) == [destination]


@pytest.mark.parametrize("image,reported_version,running", [
    (OLD, "1.2.0", True),
    (NEW, "1.1.0", True),
    (NEW, "1.2.0", False),
])
def test_health_gate_requires_exact_image_version_and_running_state(
    tmp_path, monkeypatch, image, reported_version, running,
):
    compose = helper.Compose(tmp_path)
    monkeypatch.setattr(compose, "container", lambda: {
        "Config": {"Image": image},
        "State": {"Running": running, "Health": {"Status": "healthy"}},
        "Id": "service",
        "Mounts": [{"Source": str(tmp_path), "Destination": "/data", "Type": "bind"}],
    })
    monkeypatch.setattr(compose, "probe_version", lambda _id: reported_version)
    ticks = iter([0, 0, 121])
    monkeypatch.setattr(helper.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(helper.time, "sleep", lambda _seconds: None)
    with pytest.raises(helper.CandidateUnhealthy):
        compose.wait_healthy(NEW, "1.2.0", tmp_path)


@pytest.mark.parametrize("address", ["127.0.0.1", "::1"])
def test_version_and_health_probes_use_loopback_despite_environment_proxy(monkeypatch, address):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = {"/api/health": {"status": "ok"}, "/api/version": {"version": "1.2.0"}}[self.path]
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

    class LoopbackServer(ThreadingHTTPServer):
        address_family = socket.AF_INET6 if address == "::1" else socket.AF_INET

    try:
        listener = LoopbackServer((address, 0), Handler)
    except OSError:
        if address == "::1":
            pytest.skip("IPv6 loopback is unavailable")
        raise
    with listener as server:
        thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01))
        thread.start()
        monkeypatch.setenv("http_proxy", "http://127.0.0.1:0")
        monkeypatch.setenv("no_proxy", "localhost")
        monkeypatch.setenv("PORT", str(server.server_port))
        try:
            result = subprocess.check_output([sys.executable, "-c", helper.PROBE], timeout=5)
        finally:
            server.shutdown()
            thread.join()
    assert json.loads(result) == {"version": "1.2.0"}


def test_health_gate_accepts_exact_healthy_candidate(tmp_path, monkeypatch):
    compose = helper.Compose(tmp_path)
    monkeypatch.setattr(compose, "container", lambda: {
        "Config": {"Image": NEW},
        "State": {"Running": True, "Health": {"Status": "healthy"}},
        "Id": "service",
        "Mounts": [{"Source": str(tmp_path), "Destination": "/data", "Type": "bind"}],
    })
    monkeypatch.setattr(compose, "probe_version", lambda _id: "1.2.0")
    database_dir = tmp_path / "db"
    database_dir.mkdir()
    database = database_dir / "tailbale.db"
    database.touch()
    mounted = database.stat()
    monkeypatch.setattr(compose, "run", lambda *_args: f"{mounted.st_dev} {mounted.st_ino}")
    ticks = iter([0, 0])
    monkeypatch.setattr(helper.time, "monotonic", lambda: next(ticks))
    compose.wait_healthy(NEW, "1.2.0", tmp_path)


def test_recovery_missing_backup_never_changes_pin_or_recreates(update):
    update.compose.interrupt = True
    with pytest.raises(KeyboardInterrupt):
        update.run()
    Path(update.state["state"]["backup_path"]).unlink()
    update.compose.interrupt = False
    update.events.clear()
    update.run()
    assert update.events == ["failed"]
    assert helper.read_pin(update.project) == NEW


def test_interrupted_job_stays_in_original_queue_after_data_dir_change(update, tmp_path, monkeypatch):
    update.compose.interrupt = True
    with pytest.raises(KeyboardInterrupt):
        update.run()
    marker = update.project / helper.HOST_STATE_DIR / helper.ACTIVE_QUEUE_NAME

    other = tmp_path / "other"
    update.events.clear()
    update.compose.interrupt = False
    update.compose.deployment = "changed deployment"
    monkeypatch.setattr(update.compose, "freeze", lambda: other, raising=False)

    helper.run_queue(update.project, update.compose)
    assert update.events == ["failed"]
    assert marker.exists()
    assert not (other / "updates" / "heartbeat").exists()
    assert helper.read_pin(update.project) == NEW


def test_acknowledgment_retains_failed_job_identity_and_backup(update):
    update.release.rollback_safe = False
    update.compose.fail_candidate = True
    update.run()
    failed = update.state["state"]
    assert helper.requires_recovery(failed)
    helper.pin_image(update.project, OLD)
    update.compose.image = OLD
    helper.run_queue(update.project, update.compose, acknowledge_recovery=True)
    acknowledged = update.state["state"]
    assert acknowledged["id"] == failed["id"]
    assert acknowledged["backup_path"] == failed["backup_path"]
    assert Path(acknowledged["backup_path"]).read_bytes() == b"retained backup"
    assert not helper.requires_recovery(acknowledged)


@pytest.mark.parametrize("copied", [False, True])
def test_changed_queue_fails_old_queued_request_before_advertising_new_data(tmp_path, copied):
    project = tmp_path / "project"
    project.mkdir()
    before = tmp_path / "previous"
    after = tmp_path / "new"
    compose = SimpleNamespace(freeze=lambda: before)
    old_queue = before / "updates"
    new_queue = after / "updates"
    helper.run_queue(project, compose)
    assert (old_queue / "heartbeat").exists()
    job = {"id": "1" * 32, "phase": "queued"}
    helper.write_state(old_queue, job)
    if copied:
        new_queue.mkdir(parents=True)
        helper.write_state(new_queue, job)
    compose.freeze = lambda: after
    helper.run_queue(project, compose)
    assert helper.read_state(old_queue)["phase"] == "failed"
    assert not (old_queue / "heartbeat").exists()
    assert (new_queue / "heartbeat").exists()
    if copied:
        assert helper.read_state(new_queue)["phase"] == "failed"
        assert helper.read_state(new_queue)["id"] == job["id"]
    else:
        assert helper.read_state(new_queue) is None


def test_moving_idle_data_does_not_strand_the_queue(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    original = tmp_path / "original"
    relocated = tmp_path / "relocated"
    compose = SimpleNamespace(freeze=lambda: original)
    helper.run_queue(project, compose)
    (original / "updates" / "heartbeat").unlink()
    original.rename(relocated)
    compose.freeze = lambda: relocated
    helper.run_queue(project, compose)
    assert (relocated / "updates" / "heartbeat").exists()


def test_missing_recovery_queue_blocks_new_updates(update, tmp_path, monkeypatch):
    update.compose.interrupt = True
    with pytest.raises(KeyboardInterrupt):
        update.run()
    update.directory.parent.rename(tmp_path / "unmounted")
    new_data = tmp_path / "new"
    monkeypatch.setattr(update.compose, "freeze", lambda: new_data)
    with pytest.raises(ValueError, match="previous recovery queue is unavailable"):
        update.run()
    assert not (new_data / "updates" / "heartbeat").exists()


def test_recovery_accepts_same_file_after_device_number_changes(update, monkeypatch):
    update.compose.interrupt = True
    with pytest.raises(KeyboardInterrupt):
        update.run()
    update.compose.interrupt = False
    original_stat = Path.stat
    database = update.directory.parent / "db" / "tailbale.db"

    def remounted_stat(path, *args, **kwargs):
        info = original_stat(path, *args, **kwargs)
        if path == database:
            return SimpleNamespace(st_dev=info.st_dev + 1, st_ino=info.st_ino)
        return info

    monkeypatch.setattr(Path, "stat", remounted_stat)
    update.run()
    assert update.state["state"]["phase"] == "succeeded"


@pytest.mark.parametrize("when", ["before_resume", "after_health"])
def test_recovery_never_succeeds_against_replaced_database(update, monkeypatch, when):
    update.compose.interrupt = True
    with pytest.raises(KeyboardInterrupt):
        update.run()
    update.compose.interrupt = False
    update.events.clear()

    def replace_database():
        db = update.directory.parent / "db"
        db.rename(db.with_name("previous-db"))
        db.mkdir()
        (db / "tailbale.db").touch()

    if when == "before_resume":
        replace_database()
    else:
        wait_healthy = update.compose.wait_healthy

        def replace_after_health(*args):
            wait_healthy(*args)
            replace_database()

        monkeypatch.setattr(update.compose, "wait_healthy", replace_after_health)

    update.run()
    assert helper.requires_recovery(update.state["state"])
    assert ("recreate", OLD) not in update.events
    if when == "before_resume":
        assert update.events == ["failed"]


def test_recovery_does_not_replace_an_operator_supplied_image(update):
    update.compose.interrupt = True
    with pytest.raises(KeyboardInterrupt):
        update.run()
    update.compose.interrupt = False
    update.compose.image = NEW[:-1] + "c"
    update.events.clear()

    update.run()

    assert update.events == ["failed"]
    assert update.compose.image == NEW[:-1] + "c"


def test_recovery_refuses_changed_compose_deployment(update):
    update.compose.interrupt = True
    with pytest.raises(KeyboardInterrupt):
        update.run()
    update.compose.deployment = "changed deployment"
    update.events.clear()
    update.run()
    assert update.events == ["failed"]


def test_interrupted_rollback_retries_transient_docker_failure(update):
    update.compose.interrupt = True
    with pytest.raises(KeyboardInterrupt):
        update.run()
    update.state["state"]["phase"] = "rolling_back"
    update.compose.interrupt = False
    update.compose.docker_unavailable = True
    update.run()
    assert update.state["state"]["phase"] == "rolling_back"
    assert update.state["state"]["recovery_attempts"] == 1
    assert helper.read_pin(update.project) == OLD
    update.compose.docker_unavailable = False
    update.run()
    assert update.state["state"]["phase"] == "rolled_back"
    assert update.events.count("backup") == 1


@pytest.mark.parametrize("phase", ["switching", "rolling_back"])
def test_recovery_requires_visible_journal_to_be_durable(update, monkeypatch, phase):
    update.compose.interrupt = True
    with pytest.raises(KeyboardInterrupt):
        update.run()
    update.state["state"]["phase"] = phase
    update.compose.interrupt = False
    update.events.clear()

    strict_sync = helper.fsync_directory_strict

    def cannot_sync(directory):
        if directory == update.directory:
            raise OSError("directory sync failed")
        strict_sync(directory)

    with monkeypatch.context() as patch:
        patch.setattr(helper, "fsync_directory_strict", cannot_sync)
        with pytest.raises(helper.StateWriteError):
            update.run()
    assert not update.events
    assert helper.read_pin(update.project) == NEW
    update.run()
    assert update.state["state"]["phase"] == ("succeeded" if phase == "switching" else "rolled_back")


def test_status_write_failure_does_not_turn_success_into_rollback(update, monkeypatch):
    write_state = helper.write_state

    def fail_completion(directory, state):
        if state["phase"] == "succeeded":
            raise OSError("no space left")
        write_state(directory, state)

    monkeypatch.setattr(helper, "write_state", fail_completion)
    with pytest.raises(helper.StateWriteError):
        update.run()
    assert update.state["state"]["phase"] == "switching"
    assert update.compose.image == NEW
    assert "rolling_back" not in update.events
    monkeypatch.setattr(helper, "write_state", write_state)
    update.run()
    assert update.state["state"]["phase"] == "succeeded"
    assert update.events.count("backup") == 1


def test_queue_directory_sync_failure_prevents_rollout(update, monkeypatch):
    sync = helper.fsync_directory_strict

    def fail_data_sync(directory):
        if directory == update.directory.parent:
            raise OSError("cannot commit queue entry")
        sync(directory)

    monkeypatch.setattr(helper, "fsync_directory_strict", fail_data_sync)
    update.run()
    assert update.events == ["failed"]
    assert helper.read_pin(update.project) == OLD


@pytest.mark.parametrize("phase,terminal", [("switching", "succeeded"), ("rolling_back", "rolled_back")])
@pytest.mark.parametrize("layout", ["paired", "lone", "unrelated", "started", "name_taken"])
@pytest.mark.parametrize("replacement_label", ["id", "name", "custom"])
def test_interrupted_compose_replacement_recovers(update, monkeypatch, phase, terminal, layout, replacement_label):
    update.compose.interrupt = True
    with pytest.raises(KeyboardInterrupt):
        update.run()
    update.compose.interrupt = False
    update.state["state"]["phase"] = phase
    update.events.clear()

    image, previous = (NEW, OLD) if phase == "switching" else (OLD, NEW)
    name = "/custom-orchestrator" if replacement_label == "custom" else "/test-tailbale-1"
    predecessor = "a" * 64
    label = {"id": predecessor, "name": "tailbale-1", "custom": name[1:]}[replacement_label]
    mounts = [{"Type": "bind", "Destination": "/data", "Source": str(update.directory.parent)}]
    replacement = {
        "Id": "b" * 64, "Name": f"/{predecessor[:12]}_{name[1:]}", "Mounts": mounts,
        "Config": {"Image": image, "Labels": {
            "com.docker.compose.replace": label, "com.docker.compose.config-hash": "matching",
            "com.docker.compose.container-number": "1",
        }},
        "State": {"Status": "created"},
    }
    incumbent = {
        "Id": predecessor, "Name": name, "Mounts": mounts,
        "Config": {"Image": previous, "Labels": {"com.docker.compose.config-hash": "matching"}},
        "State": {"Status": "exited"},
    }
    compose = helper.Compose(update.project)
    service = {"container_name": name[1:]} if replacement_label == "custom" else {}
    compose.config = {"name": "test", "services": {"tailbale": service}}
    containers = [replacement] if layout in {"lone", "name_taken"} else [replacement, incumbent]
    if layout == "unrelated":
        replacement["Config"]["Labels"]["com.docker.compose.replace"] = "c" * 64
    if layout == "started":
        replacement["State"]["Status"] = "running"
    monkeypatch.setattr(compose, "service_containers", lambda: containers)
    monkeypatch.setattr(compose, "_service_hash", lambda _image: "matching")

    def run(args, _timeout):
        if layout == "name_taken":
            if args[1] == "rename":
                raise helper.DockerCommandError("name already in use")
            return "d" * 64
        update.events.append(tuple(args))
        return ""

    monkeypatch.setattr(compose, "run", run)
    monkeypatch.setattr(update.compose, "prepare_recovery_target", compose.prepare_recovery_target)
    update.run()

    if layout in {"unrelated", "started", "name_taken"}:
        assert update.events == ["failed"]
        assert update.state["state"]["prior_image"] == OLD
    else:
        repair = ("docker", "rm", replacement["Id"]) if layout == "paired" else (
            "docker", "rename", replacement["Id"], name[1:],
        )
        assert update.events[:2] == [repair, ("recreate", image)]
        assert update.state["state"]["phase"] == terminal


def test_running_version_ignores_oneoff_and_probes_inspected_service(tmp_path, monkeypatch):
    compose = helper.Compose(tmp_path)
    service = {
        "Id": "running",
        "Config": {"Image": OLD, "Labels": {
            "com.docker.compose.oneoff": "False", "com.docker.compose.config-hash": "a" * 64,
        }},
        "State": {"Running": True},
        "Mounts": [{"Source": str(tmp_path), "Destination": "/data", "Type": "bind"}],
    }
    oneoff = {"Id": "oneoff", "Config": {"Labels": {"com.docker.compose.oneoff": "True"}}}
    monkeypatch.setattr(compose, "command", lambda *_args: "running\noneoff")
    database_dir = tmp_path / "db"
    database_dir.mkdir()
    database = database_dir / "tailbale.db"
    database.touch()
    mounted = database.stat()
    monkeypatch.setattr(compose, "run", lambda args, _timeout: (
        json.dumps([oneoff, service]) if args[1] == "inspect" else f"{mounted.st_dev} {mounted.st_ino}"
    ))
    checked = []
    monkeypatch.setattr(compose, "probe_version", lambda container_id: checked.append(container_id) or "1.1.0")
    monkeypatch.setattr(compose, "_service_hash", lambda _image: "a" * 64)
    assert compose.running_version(OLD, tmp_path) == "1.1.0"
    assert checked == ["running"]
    with pytest.raises(ValueError, match="data bind"):
        compose.running_version(OLD, tmp_path / "other")
    service["Config"]["Labels"]["com.docker.compose.config-hash"] = "b" * 64
    with pytest.raises(ValueError, match="live Compose configuration differs"):
        compose.running_version(OLD, tmp_path)
    assert checked == ["running"]


@pytest.mark.parametrize("live_sees_replacement", [False, True])
def test_replacing_the_host_database_during_pull_aborts_before_backup(update, monkeypatch, live_sees_replacement):
    compose = helper.Compose(update.project)
    data = update.directory.parent
    database_dir = data / "db"
    database = database_dir / "tailbale.db"
    mounted = database.stat()
    monkeypatch.setattr(compose, "container", lambda: {
        "Id": "incumbent", "Config": {"Image": OLD}, "State": {"Running": True},
        "Mounts": [{"Source": str(data), "Destination": "/data", "Type": "bind"}],
    })
    monkeypatch.setattr(compose, "_require_matching_config", lambda *_args: None)
    monkeypatch.setattr(compose, "probe_version", lambda _id: "1.1.0")

    def container_stat(*_args):
        seen = database.stat() if live_sees_replacement else mounted
        return f"{seen.st_dev} {seen.st_ino}"

    monkeypatch.setattr(compose, "run", container_stat)
    monkeypatch.setattr(update.compose, "running_version", compose.running_version)

    def replace_database(_image):
        database_dir.rename(data / "previous-db")
        database_dir.mkdir()
        database.touch()

    monkeypatch.setattr(update.compose, "pull", replace_database)
    update.run()
    assert update.events == ["pulling", "failed"]
    assert helper.read_pin(update.project) == OLD


@pytest.mark.parametrize("security", ["name=rootless", "name=userns"])
def test_updater_refuses_remapped_docker_daemons(tmp_path, monkeypatch, security):
    compose = helper.Compose(tmp_path)
    outputs = iter(["unix:///var/run/docker.sock", json.dumps([security])])
    monkeypatch.setattr(compose, "run", lambda *_args: next(outputs))
    with pytest.raises(ValueError, match="namespace remapping"):
        compose.require_local_daemon()


def test_init_pins_without_docker_and_never_replaces_existing_pin(tmp_path, monkeypatch):
    release = SimpleNamespace(version="1.2.0", image=NEW)
    monkeypatch.setattr(helper, "fetch_release", lambda: release)
    monkeypatch.setattr(helper.sys, "argv", ["update-tailbale.py", "--project-dir", str(tmp_path), "--init"])
    monkeypatch.setattr(helper.Compose, "run", lambda *args: pytest.fail("init cannot deploy or invoke Docker"))
    assert helper.main() == 0
    assert helper.read_pin(tmp_path) == NEW
    release.image = OLD
    assert helper.main() == 0
    assert helper.read_pin(tmp_path) == NEW
