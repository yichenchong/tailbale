#!/usr/bin/env python3
"""Opt-in Linux host updater. Run periodically as a systemd oneshot."""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from hashlib import sha256
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "backend"))
from app.fsutil import atomic_write_text, fsync_directory_strict, fsync_file
from app.self_update import (
    ACTIVE_PHASES,
    IMAGE_REPOSITORY,
    fetch_release,
    queue_lock,
    read_state,
    requires_recovery,
    touch_heartbeat,
    valid_image,
    version_key,
    write_state,
)

LOG = logging.getLogger("tailbale.update")
PIN_NAME = ".tailbale-image.env"
HOST_STATE_DIR = ".tailbale-update"
ACTIVE_QUEUE_NAME = "active-queue"
RECOVERY_MARKER = "recovery-needed"
RECOVERY_ATTEMPTS = 3
PROBE = """import json, os, urllib.request
base = 'http://localhost:' + os.environ.get('PORT', '8080')
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
with opener.open(base + '/api/health', timeout=5) as response:
    health = json.load(response)
if health.get('status') != 'ok':
    raise RuntimeError('Application health check failed')
with opener.open(base + '/api/version', timeout=5) as response:
    print(json.dumps(json.load(response)))
"""


def read_pin(project: Path) -> str:
    text = (project / PIN_NAME).read_text().strip()
    prefix = "TAILBALE_IMAGE="
    if not text.startswith(prefix) or not valid_image(text[len(prefix):]):
        raise ValueError("The image pin must contain one official immutable image")
    return text[len(prefix):]


def pin_image(project: Path, image: str) -> None:
    if not valid_image(image):
        raise ValueError("Refusing an unofficial or mutable image")
    atomic_write_text(project / PIN_NAME, "TAILBALE_IMAGE=" + image + "\n", fsync_dir=False)
    fsync_directory_strict(project)


def database_identity(data: Path) -> list[int]:
    # The filesystem ID survives changes in mount-time device numbering.
    path = data / "db" / "tailbale.db"
    return [os.statvfs(path).f_fsid, path.stat().st_ino]


def backup_database(source: Path, destination: Path) -> None:
    """SQLite's online backup includes committed WAL data; never copy live files."""
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fsync_directory_strict(destination.parent.parent)
    # The queue lock makes this staging name exclusive to the current job.
    # A previous process may have died before cleaning it or its journal up.
    temporary = destination.with_name(f".{destination.name}.tmp")
    for suffix in ("", "-journal", "-wal", "-shm"):
        temporary.with_name(temporary.name + suffix).unlink(missing_ok=True)
    os.close(os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    deadline = time.monotonic() + 60

    def progress(_status: int, _remaining: int, _total: int) -> None:
        if time.monotonic() >= deadline:
            raise TimeoutError("SQLite backup exceeded its deadline")

    try:
        with (
            closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=5)) as original,
            closing(sqlite3.connect(temporary, timeout=5)) as backup,
        ):
            original.backup(backup, pages=128, progress=progress, sleep=0.1)
        fsync_file(temporary)
        os.replace(temporary, destination)
        fsync_directory_strict(destination.parent)
    finally:
        temporary.unlink(missing_ok=True)


class DockerCommandError(RuntimeError):
    """Docker could not complete an operation; retry interrupted recovery."""


class StateWriteError(RuntimeError):
    """A journal transition failed; leave the last durable step recoverable."""


class CandidateUnhealthy(RuntimeError):
    """The container did not become healthy with the expected version."""


class Compose:
    def __init__(self, project: Path):
        self.project = project
        self.docker = ["docker"]
        self.config: dict | None = None
        self.compatibility: list[str] = []
        self.deployment = ""
        self.prefix = [
            "compose", "--project-directory", str(project),
            "--env-file", str(project / ".env"),
            "--env-file", str(project / PIN_NAME),
            "-f", str(project / "docker-compose.prod.yml"),
            "-f", str(project / "docker-compose.update.yml"),
        ]

    def command(self, arguments: list[str], timeout: int = 60, *, overlay: str | None = None) -> str:
        if self.config is None:
            files = [*self.prefix, "-f", "-"] if overlay is not None else self.prefix
            return self.run(self.docker + files + arguments, timeout, overlay)
        frozen = [
            "compose", *self.compatibility, "--project-directory", str(self.project),
            "--project-name", self.config["name"], "--env-file", "/dev/null", "-f", "-",
        ]
        return self.run(self.docker + frozen + arguments, timeout, json.dumps(self.config, ensure_ascii=False))

    @staticmethod
    def run(arguments: list[str], timeout: int, config: str | None = None) -> str:
        LOG.info("Running %s", " ".join(arguments))
        environment = os.environ.copy()
        # Compose gives shell variables priority over --env-file; the durable pin wins.
        environment.pop("TAILBALE_IMAGE", None)
        if "--host" in arguments[:2]:
            environment.pop("DOCKER_CONTEXT", None)
            environment.pop("DOCKER_HOST", None)
        environment["COMPOSE_REMOVE_ORPHANS"] = "false"
        try:
            with subprocess.Popen(
                arguments, encoding="utf-8", env=environment, start_new_session=True,
                stdin=subprocess.PIPE if config is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ) as process:
                try:
                    stdout, stderr = process.communicate(config, timeout=timeout)
                except (subprocess.TimeoutExpired, KeyboardInterrupt):
                    # Killing only the Docker CLI could leave its Compose child
                    # racing recovery after the queue lock is released.
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.communicate()
                    raise
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise DockerCommandError("Docker command did not complete") from exc
        if process.returncode:
            LOG.error("Command failed (%s): %s", process.returncode, stderr)
            raise DockerCommandError("Docker command failed; see host logs")
        return stdout

    def freeze(self) -> Path:
        # Interpolate this metadata with the original project, then remove it.
        # Older supported Compose versions do not have config --environment.
        config = json.loads(self.command(
            ["config", "--format", "json"],
            overlay='x-tailbale-compatibility: "${COMPOSE_COMPATIBILITY-}"\n',
        ))
        service = config["services"]["tailbale"]
        if service.get("image") != read_pin(self.project) or service.get("build"):
            raise ValueError("Compose must use the pinned image without a build")
        mounts = [volume for volume in service.get("volumes", []) if volume.get("target") == "/data"]
        if len(mounts) != 1 or mounts[0].get("type") != "bind":
            raise ValueError("The /data volume must be one absolute host bind mount")
        # Compose escapes literal dollars in rendered config for reuse.
        source = mounts[0].get("source", "").replace("$$", "$")
        if not source or not Path(source).is_absolute():
            raise ValueError("The /data bind mount source must be absolute")
        data = Path(source).resolve()
        if Path(source) != data:
            raise ValueError("Set HOST_DATA_DIR to the canonical directory, not a symlink")
        compatibility = config.pop("x-tailbale-compatibility", "").strip().lower()
        self.compatibility = ["--compatibility"] if compatibility in {"true", "t", "1", "y"} else []
        image = service.pop("image")
        snapshot = [self.docker, self.compatibility, config]
        self.deployment = sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
        service["image"] = image
        self.config = config
        return data

    def require_local_daemon(self) -> None:
        endpoint = self.run(
            ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"], 10,
        ).strip()
        if not endpoint.startswith("unix:///"):
            raise ValueError("The updater requires a local Docker daemon and host data bind")
        self.docker = ["docker", "--host", endpoint]
        security = json.loads(self.run([*self.docker, "info", "--format", "{{json .SecurityOptions}}"], 10))
        if any(option in {"name=userns", "name=rootless"} for option in (security or [])):
            raise ValueError("Host updates do not support rootless Docker or Docker user namespace remapping")

    def service_containers(self) -> list[dict]:
        identifiers = self.command(["ps", "--all", "--quiet", "tailbale"]).split()
        if not identifiers:
            return []
        inspected = json.loads(self.run([*self.docker, "inspect", *identifiers], 30))
        return [
            item for item in inspected
            if item["Config"]["Labels"].get("com.docker.compose.oneoff", "").lower() == "false"
        ]

    def container(self) -> dict | None:
        services = self.service_containers()
        if len(services) > 1:
            raise ValueError("Expected at most one Tailbale service container")
        return services[0] if services else None

    @staticmethod
    def _has_data_bind(container: dict, data: Path) -> bool:
        return any(
            mount["Type"] == "bind" and mount["Destination"] == "/data"
            and Path(mount["Source"]).resolve() == data
            for mount in container["Mounts"]
        )

    def _service_hash(self, image: str) -> str:
        assert self.config is not None
        service = self.config["services"]["tailbale"]
        original = service["image"]
        try:
            service["image"] = image
            name, digest = self.command(["config", "--hash", "tailbale"]).split()
            if name != "tailbale" or not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise ValueError("Compose did not return the Tailbale configuration hash")
            return digest
        finally:
            service["image"] = original

    def _require_matching_config(self, container: dict, image: str) -> None:
        if container["Config"]["Labels"].get("com.docker.compose.config-hash") != self._service_hash(image):
            raise ValueError("The live Compose configuration differs from disk; apply host changes separately")

    def prepare_recovery_target(self, candidate: str, prior: str, data: Path) -> None:
        containers = self.service_containers()
        for container in containers:
            image = container["Config"]["Image"]
            if image not in {candidate, prior} or not self._has_data_bind(container, data):
                raise ValueError("The live deployment was replaced outside the updater")
            self._require_matching_config(container, image)

        # Compose creates an unstarted temporary container, then stops and
        # removes its predecessor, then renames and starts the replacement.
        # Repair only a verified intermediate step of that sequence.
        for replacement in containers:
            match = re.fullmatch(r"/([0-9a-f]{12})_(.+)", replacement.get("Name", ""))
            if replacement["State"].get("Status") != "created" or match is None:
                continue
            prefix, name = match.groups()
            labels = replacement["Config"]["Labels"]
            number = labels.get("com.docker.compose.container-number", "")
            if not re.fullmatch(r"[1-9][0-9]*", number):
                continue
            assert self.config is not None
            custom = self.config["services"]["tailbale"].get("container_name")
            expected = {custom: custom} if custom else {
                f"{self.config['name']}{sep}tailbale{sep}{number}": f"tailbale{sep}{number}"
                for sep in ("-", "_")
            }
            if name not in expected:
                continue
            predecessor = labels.get("com.docker.compose.replace", "")
            # Older Compose recorded the full ID; newer versions record the
            # custom name or service name and instance number.
            by_id = re.fullmatch(r"[0-9a-f]{64}", predecessor) is not None and predecessor.startswith(prefix)
            if not by_id and predecessor != expected[name]:
                continue
            if len(containers) == 1:
                try:
                    self.run([*self.docker, "rename", replacement["Id"], name], 30)
                except DockerCommandError:
                    owners = self.run([
                        *self.docker, "container", "ls", "--all", "--quiet", "--no-trunc",
                        "--filter", f"name=^/{re.escape(name)}$",
                    ], 30).split()
                    if any(owner != replacement["Id"] for owner in owners):
                        raise ValueError(f"Another container occupies the recovery name {name}") from None
                    raise
                return
            if len(containers) == 2 and any(
                other["Id"].startswith(prefix) and (not by_id or other["Id"] == predecessor)
                and other["Name"] == "/" + name for other in containers
            ):
                self.run([*self.docker, "rm", replacement["Id"]], 30)
                return
        if len(containers) > 1:
            raise ValueError("Expected at most one Tailbale service container")

    def running_version(self, image: str, data: Path) -> str:
        container = self.container()
        if container is None or not container["State"].get("Running"):
            raise ValueError("The current Tailbale container is not running")
        if container["Config"]["Image"] != image or not self._has_data_bind(container, data):
            raise ValueError("The running Tailbale image or data bind does not match the Compose configuration")
        self._require_matching_config(container, image)
        self._require_live_database(container["Id"], data)
        return self.probe_version(container["Id"])

    def _backup_container(self, image: str, data: Path) -> dict:
        container = self.container()
        if (container is None or container["Config"]["Image"] != image
                or not self._has_data_bind(container, data)):
            raise ValueError("The previous Tailbale container changed before backup")
        self._require_matching_config(container, image)
        return container

    def stop_for_backup(self, image: str, data: Path) -> None:
        container = self._backup_container(image, data)
        if container["State"].get("Running"):
            self._require_live_database(container["Id"], data)
            self.run([*self.docker, "stop", container["Id"]], 60)
        self.require_stopped(image, data)

    def require_stopped(self, image: str, data: Path) -> None:
        state = self._backup_container(image, data)["State"]
        if state.get("Status") != "exited":
            raise ValueError("The previous Tailbale container is not stopped")

    def _require_live_database(self, container_id: str, data: Path) -> None:
        local = (data / "db" / "tailbale.db").stat()
        mounted = self.run([
            *self.docker, "exec", container_id, "python", "-c",
            "import os; s = os.stat('/data/db/tailbale.db'); print(s.st_dev, s.st_ino)",
        ], 20).strip()
        if mounted != f"{local.st_dev} {local.st_ino}":
            raise ValueError("The live database does not match the host backup source")

    def probe_version(self, container_id: str) -> str:
        response = json.loads(self.run([*self.docker, "exec", container_id, "python", "-c", PROBE], 20))
        version = response.get("version") if isinstance(response, dict) else None
        if not isinstance(version, str):
            raise CandidateUnhealthy("The application returned an invalid version response")
        version_key(version)
        return version

    def pull(self, image: str) -> None:
        if not valid_image(image):
            raise ValueError("Invalid image")
        self.run([*self.docker, "pull", image], 600)

    def recreate(self, image: str) -> None:
        assert self.config is not None
        # The digest is immutable; pull it only if Compose finds it missing.
        # This also repairs a cache miss after an image prune or interruption.
        self.config["services"]["tailbale"]["image"] = image
        self.command([
            "up", "-d", "--no-deps", "--no-build", "--pull", "missing",
            "--remove-orphans=false", "tailbale",
        ], 180)

    def wait_healthy(self, image: str, version: str, data: Path) -> None:
        deadline = time.monotonic() + 120
        docker_error = None
        expected = version_key(version)
        while time.monotonic() < deadline:
            try:
                container = self.container()
                if container is not None and container["Config"]["Image"] == image:
                    if not self._has_data_bind(container, data):
                        raise ValueError("The candidate is not using the backed-up database mount")
                    if (container["State"].get("Running")
                            and container["State"].get("Health", {}).get("Status") == "healthy"
                            and version_key(self.probe_version(container["Id"])) == expected):
                        self._require_live_database(container["Id"], data)
                        return
                docker_error = None
            except DockerCommandError as exc:
                docker_error = exc
                LOG.warning("Docker unavailable while checking the candidate: %s", exc)
            time.sleep(2)
        if docker_error is not None:
            raise docker_error
        raise CandidateUnhealthy("The candidate did not pass health and version checks")


class Updater:
    def __init__(self, project: Path, compose: Compose, directory: Path):
        self.project = project
        self.compose = compose
        self.directory = directory
        self.state: dict = {}

    def phase(self, phase: str, message: str, **fields: object) -> None:
        state = self.state | fields | {"phase": phase, "message": message}
        try:
            write_state(self.directory, state)
        except OSError as exc:
            raise StateWriteError("Could not save update progress") from exc
        self.state = state
        LOG.info("Update %s: %s", state.get("id"), message)

    def recovery_fields(self, candidate: str) -> None:
        if self.state.get("deployment") != self.compose.deployment:
            raise ValueError("The Compose configuration changed since the update began")
        if not valid_image(self.state.get("prior_image", "")):
            raise ValueError("Recovery state has no valid prior image")
        version_key(self.state["from_version"])
        expected = self.directory / "backups" / (self.state["id"] + ".db")
        backup = self.state.get("backup_path")
        if backup is not None and (backup != str(expected) or not expected.is_file()):
            raise ValueError("Recovery database backup is missing")
        if backup is None and self.state["phase"] == "switching":
            raise ValueError("Recovery database backup is missing")
        self.require_database_identity()
        allowed = (self.state.get("rollback_safe") is True
                   and version_key(self.state["from_version"])[0] == version_key(self.state["version"])[0])
        if self.state.get("rollback_allowed") is not allowed:
            raise ValueError("Recovery rollback policy is inconsistent")
        allowed_pins = {self.state["prior_image"]} if backup is None else {candidate, self.state["prior_image"]}
        if read_pin(self.project) not in allowed_pins:
            raise ValueError("The pin changed outside the updater")

    def require_database_identity(self) -> None:
        if self.state.get("database_identity") != database_identity(self.directory.parent):
            raise ValueError("The live database no longer matches the recovery backup source")

    def acknowledge_recovery(self) -> None:
        self.state = read_state(self.directory) or {}
        if not self.state or not requires_recovery(self.state):
            raise ValueError("There is no failed update requiring manual recovery")
        prior = self.state["prior_image"]
        if read_pin(self.project) != prior or (
            self.compose.running_version(prior, self.directory.parent) != self.state["from_version"]
        ):
            raise ValueError("Restore the prior release and verify its health before acknowledging recovery")
        self.phase(
            "failed", "Manual recovery confirmed; the previous application image is healthy.",
            recovery_acknowledged=True,
        )

    def _fail_recovery(self) -> None:
        detail = "The database backup is retained." if self.state.get("backup_path") else "No backup was recorded."
        self.phase(
            "failed", f"Update failed; manual recovery required. Inspect host updater logs. {detail}",
        )

    def _recover(self, candidate: str) -> None:
        # A previous atomic rename can be visible even if its directory sync
        # failed. Commit the recovery record before touching the deployment.
        try:
            fsync_directory_strict(self.directory)
        except OSError as exc:
            raise StateWriteError("Could not make update recovery progress durable") from exc
        # Keep a guard outside the data mount before touching the deployment.
        # An absent old queue is harmless only if this guard is absent too.
        host_state = self.project / HOST_STATE_DIR
        guard = host_state / RECOVERY_MARKER
        if not guard.exists():
            atomic_write_text(guard, "", fsync_dir=False)
        fsync_directory_strict(host_state)
        phase = self.state["phase"]
        rolling_back = phase == "rolling_back"
        try:
            self.recovery_fields(candidate)
            if rolling_back and self.state.get("backup_path") and not self.state["rollback_allowed"]:
                raise ValueError("Rollback is not compatible")
        except (OSError, ValueError, KeyError):
            LOG.exception("Cannot establish a safe update recovery target")
            self._fail_recovery()
            return

        prior = self.state["prior_image"]
        if phase == "backing_up":
            self._finish_backup(candidate, prior)
            return
        image = prior if rolling_back else candidate
        version = self.state["from_version"] if rolling_back else self.state["version"]
        try:
            allowed_candidate = candidate if self.state.get("backup_path") else prior
            self.compose.prepare_recovery_target(allowed_candidate, prior, self.directory.parent)
        except (ValueError, KeyError):
            LOG.exception("The live deployment no longer matches update recovery")
            self._fail_recovery()
            return
        except DockerCommandError:
            LOG.exception("Cannot inspect the live deployment; leaving recovery pending")
            return
        try:
            pin_image(self.project, image)
            self.compose.recreate(image)
            self.compose.wait_healthy(image, version, self.directory.parent)
            self.require_database_identity()
        except (OSError, DockerCommandError):
            LOG.exception("Update recovery did not complete")
            attempts = self.state["recovery_attempts"] + 1
            if attempts < RECOVERY_ATTEMPTS:
                self.phase(
                    phase, "The host could not complete this step. Retrying shortly.",
                    recovery_attempts=attempts,
                )
                return
        except (CandidateUnhealthy, ValueError, KeyError):
            LOG.exception("Candidate health or version verification failed")
        else:
            if rolling_back:
                detail = " Database backup retained." if self.state.get("backup_path") else ""
                self.phase("rolled_back", "Update failed; the previous application image is healthy." + detail)
            else:
                self.phase("succeeded", "Update completed; application health and version verified. Database backup retained.")
            return

        if not rolling_back and self.state["rollback_allowed"]:
            self.phase(
                "rolling_back", "Restoring the previous compatible application image.",
                recovery_attempts=0,
            )
            self._recover(candidate)
        else:
            self._fail_recovery()

    def _finish_backup(self, candidate: str, prior: str) -> None:
        data = self.directory.parent
        backup = self.directory / "backups" / (self.state["id"] + ".db")
        try:
            self.compose.stop_for_backup(prior, data)
            self.require_database_identity()
            backup_database(data / "db" / "tailbale.db", backup)
            self.compose.require_stopped(prior, data)
            self.require_database_identity()
        except DockerCommandError:
            attempts = self.state["recovery_attempts"] + 1
            if attempts < RECOVERY_ATTEMPTS:
                self.phase("backing_up", "Could not stop or inspect tailBale. Retrying shortly.", recovery_attempts=attempts)
                return
            LOG.exception("Could not verify the previous container was stopped")
            self.phase("rolling_back", "Restarting the previous application without switching images.", recovery_attempts=0)
        except OSError:
            LOG.exception("Could not save the pre-update backup")
            self.phase("rolling_back", "Restarting the previous application without switching images.", recovery_attempts=0)
        except (ValueError, KeyError):
            LOG.exception("The prior container or database changed during backup")
            self._fail_recovery()
            return
        else:
            self.phase(
                "switching", "Switching to the release image and checking application health.",
                backup_path=str(backup), recovery_attempts=0,
            )
        self._recover(candidate)

    def process(self, configured_data: Path) -> None:
        state = read_state(self.directory)
        if not state or state.get("phase") not in ACTIVE_PHASES:
            return
        self.state = state
        quiescing = bool(state.get("prior_image"))
        if configured_data != self.directory.parent and not quiescing:
            self.phase("failed", "The host data directory changed before switching. No container was changed.")
            return
        try:
            if not re.fullmatch(r"[0-9a-f]{32}", self.state["id"]):
                raise ValueError("Invalid update job identifier")
            image = f"{IMAGE_REPOSITORY}@{self.state['digest']}"
            if not valid_image(image):
                raise ValueError("Invalid requested digest")
            version_key(self.state["version"])
        except (KeyError, TypeError, ValueError):
            LOG.exception("Invalid host update job")
            if quiescing:
                self._fail_recovery()
            else:
                self.phase("failed", "The update request is invalid. No container was changed.")
            return

        if not quiescing:
            try:
                self._prepare(image)
            except StateWriteError:
                raise
            except Exception:
                LOG.exception("Host update stopped before switching images")
                self.phase("failed", "Update stopped before switching images. Inspect host updater logs.")
                return
        self._recover(image)

    def _prepare(self, image: str) -> None:
        data = self.directory.parent
        fsync_directory_strict(data)
        prior = read_pin(self.project)
        identity = database_identity(data)
        current_version = self.compose.running_version(prior, data)
        if current_version != self.state["from_version"]:
            raise ValueError("The running version changed after the request")
        release = fetch_release()
        if (release is None or release.version != self.state["version"]
                or release.digest != self.state["digest"] or release.image != image
                or version_key(release.version) <= version_key(current_version)):
            raise ValueError("The queued release is not the latest official upgrade")
        self.phase("pulling", "Pulling the official immutable release image.")
        self.compose.pull(image)
        if self.compose.running_version(prior, data) != current_version or database_identity(data) != identity:
            raise ValueError("The running deployment or its database changed during the pull")
        self.phase(
            "backing_up", "Stopping tailBale and saving a final SQLite backup before switching images.",
            deployment=self.compose.deployment, prior_image=prior,
            database_identity=identity,
            rollback_safe=release.rollback_safe,
            rollback_allowed=(release.rollback_safe is True
                              and version_key(current_version)[0] == version_key(release.version)[0]),
            recovery_attempts=0,
        )


@contextmanager
def heartbeat(directory: Path) -> Iterator[None]:
    stop = threading.Event()
    touch_heartbeat(directory)

    def refresh() -> None:
        while not stop.wait(10):
            try:
                touch_heartbeat(directory)
            except OSError:
                LOG.exception("Unable to refresh updater heartbeat")

    thread = threading.Thread(target=refresh, daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=1)


def run_queue(project: Path, compose: Compose, *, acknowledge_recovery: bool = False) -> None:
    host_state = project / HOST_STATE_DIR
    marker = host_state / ACTIVE_QUEUE_NAME
    guard = host_state / RECOVERY_MARKER

    def clear_guard_if_resolved(queue: Path) -> None:
        if not guard.exists():
            return
        job = read_state(queue)
        if not job or (job["phase"] in ACTIVE_PHASES and not job.get("prior_image")):
            (queue / "heartbeat").unlink(missing_ok=True)
            fsync_directory_strict(queue)
            raise ValueError("The recovery journal is missing; restore it before continuing")
        if job["phase"] not in ACTIVE_PHASES and not requires_recovery(job):
            fsync_directory_strict(queue)
            guard.unlink()
            fsync_directory_strict(host_state)

    with queue_lock(host_state):
        try:
            recorded = Path(json.loads(marker.read_text()))
        except FileNotFoundError:
            recorded = None
        configured = compose.freeze()
        directory = configured / "updates"
        if recorded is not None and not recorded.is_dir() and guard.exists():
            raise ValueError("The previous recovery queue is unavailable; restore it before continuing")
        if acknowledge_recovery:
            if recorded != directory:
                raise ValueError("Restore the original Compose data path before acknowledging recovery")
            with queue_lock(directory):
                Updater(project, compose, directory).acknowledge_recovery()
                clear_guard_if_resolved(directory)
            return

        retired = None
        if recorded is not None and recorded != directory and recorded.is_dir():
            with queue_lock(recorded):
                (recorded / "heartbeat").unlink(missing_ok=True)
                fsync_directory_strict(recorded)
                clear_guard_if_resolved(recorded)
                Updater(project, compose, recorded).process(configured)
                retired = read_state(recorded)
                if retired and (retired["phase"] in ACTIVE_PHASES or requires_recovery(retired)):
                    return
                clear_guard_if_resolved(recorded)

        with queue_lock(directory):
            # Remember the queue before any API can see a live heartbeat.
            fsync_directory_strict(project)
            if recorded != directory:
                fsync_directory_strict(directory.parent)
                copied = read_state(directory)
                if copied and copied["phase"] in ACTIVE_PHASES:
                    terminal = retired if retired and retired["id"] == copied["id"] else copied | {
                        "phase": "failed",
                        "message": "A queued job was copied to a new data directory. No update was started there.",
                    }
                    if requires_recovery(terminal):
                        atomic_write_text(guard, "", fsync_dir=False)
                        fsync_directory_strict(host_state)
                    write_state(directory, terminal)
                atomic_write_text(marker, json.dumps(str(directory)), fsync_dir=False)
            fsync_directory_strict(host_state)
            clear_guard_if_resolved(directory)
            with heartbeat(directory):
                Updater(project, compose, directory).process(configured)
                clear_guard_if_resolved(directory)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-dir", required=True, type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--init", action="store_true", help="Pin the latest official release without deploying it")
    mode.add_argument("--acknowledge-recovery", action="store_true", help="Verify and record completed manual recovery")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    project = args.project_dir.resolve()
    try:
        if args.init:
            if (project / PIN_NAME).exists():
                read_pin(project)
                LOG.info("Keeping the existing image pin; nothing was deployed")
                return 0
            release = fetch_release()
            if release is None:
                raise RuntimeError("No official release is published")
            if not valid_image(release.image):
                raise ValueError("The release image is invalid")
            # Atomically publish without replacing an existing or concurrently created pin.
            fd, name = tempfile.mkstemp(prefix=PIN_NAME + ".", dir=project)
            temporary = Path(name)
            try:
                with os.fdopen(fd, "w") as stream:
                    stream.write("TAILBALE_IMAGE=" + release.image + "\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                try:
                    os.link(temporary, project / PIN_NAME)
                except FileExistsError:
                    read_pin(project)
                fsync_directory_strict(project)
            finally:
                temporary.unlink(missing_ok=True)
            LOG.info("Pinned release %s; nothing was deployed", release.version)
            return 0
        compose = Compose(project)
        compose.require_local_daemon()
        run_queue(project, compose, acknowledge_recovery=args.acknowledge_recovery)
        return 0
    except BlockingIOError:
        LOG.info("Another updater or request is holding the queue lock")
        return 1 if args.acknowledge_recovery else 0
    except Exception:
        LOG.exception("Host updater could not run")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
