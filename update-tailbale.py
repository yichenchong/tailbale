#!/usr/bin/env python3
"""Opt-in Linux host updater. Run periodically as a systemd oneshot."""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "backend"))
from app.fsutil import atomic_write_text, fsync_directory_strict, fsync_file
from app.self_update import (
    ACTIVE_PHASES,
    IMAGE_REPOSITORY,
    fetch_release,
    queue_lock,
    read_state,
    touch_heartbeat,
    valid_image,
    version_key,
    write_state,
)

LOG = logging.getLogger("tailbale.update")
PIN_NAME = ".tailbale-image.env"
PROBE = """import json, os, urllib.request
base = 'http://127.0.0.1:' + os.environ.get('PORT', '8080')
with urllib.request.urlopen(base + '/api/health', timeout=5) as response:
    health = json.load(response)
if health.get('status') != 'ok':
    raise RuntimeError('Application health check failed')
with urllib.request.urlopen(base + '/api/version', timeout=5) as response:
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


def backup_database(source: Path, destination: Path) -> None:
    """SQLite's online backup includes committed WAL data; never copy live files."""
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent)
    os.close(fd)
    temporary = Path(name)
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


class Compose:
    def __init__(self, project: Path):
        self.project = project
        self.prefix = [
            "docker", "compose", "--project-directory", str(project),
            "--env-file", str(project / ".env"),
            "--env-file", str(project / PIN_NAME),
            "-f", str(project / "docker-compose.prod.yml"),
            "-f", str(project / "docker-compose.update.yml"),
        ]

    def command(self, arguments: list[str], timeout: int = 60) -> str:
        return self.run(self.prefix + arguments, timeout)

    @staticmethod
    def run(arguments: list[str], timeout: int) -> str:
        LOG.info("Running %s", " ".join(arguments))
        environment = os.environ.copy()
        # Compose gives shell variables priority over --env-file; the durable pin wins.
        environment.pop("TAILBALE_IMAGE", None)
        result = subprocess.run(
            arguments, text=True, capture_output=True, timeout=timeout,
            check=False, env=environment,
        )
        if result.returncode:
            LOG.error("Command failed (%s): %s", result.returncode, result.stderr)
            raise RuntimeError("Docker command failed; see host logs")
        return result.stdout

    def data_directory(self) -> Path:
        config = json.loads(self.command(["config", "--format", "json"]))
        service = config["services"]["tailbale"]
        if service.get("image") != read_pin(self.project) or service.get("build"):
            raise ValueError("Compose must use the pinned image without a build")
        mounts = [volume for volume in service.get("volumes", []) if volume.get("target") == "/data"]
        if len(mounts) != 1 or mounts[0].get("type") != "bind":
            raise ValueError("The /data volume must be one absolute host bind mount")
        source = mounts[0].get("source", "")
        if not source or not Path(source).is_absolute():
            raise ValueError("The /data bind mount source must be absolute")
        return Path(source).resolve()

    def require_local_daemon(self) -> None:
        endpoint = self.run(
            ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"], 10,
        ).strip()
        if not endpoint.startswith("unix:///"):
            raise ValueError("The updater requires a local Docker daemon and host data bind")

    def container(self) -> dict:
        identifiers = self.command(["ps", "--all", "--quiet", "tailbale"]).split()
        if len(identifiers) != 1:
            raise RuntimeError("Expected exactly one tailbale container")
        return json.loads(self.run(["docker", "inspect", identifiers[0]], 30))[0]

    def running_image(self) -> str:
        container = self.container()
        if not container["State"].get("Running"):
            raise RuntimeError("The current tailbale container is not running")
        return container["Config"]["Image"]

    def probe_version(self) -> str:
        response = json.loads(self.command(["exec", "-T", "tailbale", "python", "-c", PROBE], 20))
        version = response["version"]
        version_key(version)
        return version

    def pull(self, image: str) -> None:
        if not valid_image(image):
            raise ValueError("Invalid image")
        self.run(["docker", "pull", image], 600)

    def recreate(self) -> None:
        self.command(["up", "-d", "--no-deps", "--no-build", "--pull", "never", "tailbale"], 180)

    def wait_healthy(self, image: str, version: str) -> None:
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            try:
                container = self.container()
                if (container["Config"]["Image"] == image
                        and container["State"].get("Running")
                        and container["State"].get("Health", {}).get("Status") == "healthy"
                        and version_key(self.probe_version()) == version_key(version)):
                    return
            except (RuntimeError, ValueError, KeyError, subprocess.SubprocessError):
                LOG.exception("Waiting for the candidate's health and version checks")
            time.sleep(2)
        raise TimeoutError("The candidate did not pass health and version checks")


class Updater:
    def __init__(self, project: Path, compose: Compose, directory: Path):
        self.project = project
        self.compose = compose
        self.directory = directory
        self.state: dict = {}

    def phase(self, phase: str, message: str) -> None:
        self.state.update(phase=phase, message=message)
        write_state(self.directory, self.state)
        LOG.info("Update %s: %s", self.state.get("id"), message)

    def rollback(self) -> None:
        self.phase("rolling_back", "Restoring the previous compatible application image.")
        pin_image(self.project, self.state["prior_image"])
        self.compose.recreate()
        self.compose.wait_healthy(self.state["prior_image"], self.state["from_version"])
        self.phase("rolled_back", "Update failed; the previous application image is healthy. Database backup retained.")

    def recovery_fields(self) -> None:
        if not valid_image(self.state.get("prior_image", "")):
            raise ValueError("Recovery state has no valid prior image")
        version_key(self.state["from_version"])
        expected = self.directory / "backups" / (self.state["id"] + ".db")
        if self.state.get("backup_path") != str(expected) or not expected.is_file():
            raise ValueError("Recovery database backup is missing")
        allowed = (self.state.get("rollback_safe") is True
                   and version_key(self.state["from_version"])[0] == version_key(self.state["version"])[0])
        if self.state.get("rollback_allowed") is not allowed:
            raise ValueError("Recovery rollback policy is inconsistent")

    def process(self) -> None:
        state = read_state(self.directory)
        if not state or state.get("phase") not in ACTIVE_PHASES:
            return
        self.state = state
        can_rollback = False
        try:
            if not re.fullmatch(r"[0-9a-f]{32}", self.state["id"]):
                raise ValueError("Invalid update job identifier")
            image = f"{IMAGE_REPOSITORY}@{self.state['digest']}"
            if not valid_image(image):
                raise ValueError("Invalid requested digest")
            version_key(self.state["version"])
            phase = self.state["phase"]
            if phase in {"switching", "rolling_back"}:
                self.recovery_fields()
                if read_pin(self.project) not in {image, self.state["prior_image"]}:
                    raise ValueError("The pin changed outside the updater")
                if phase == "rolling_back":
                    if not self.state["rollback_allowed"]:
                        raise ValueError("Rollback is not compatible")
                    self.rollback()
                    return
                # The candidate was validated before the durable switching marker.
                can_rollback = self.state["rollback_allowed"]
                pin_image(self.project, image)
                self.compose.recreate()
            else:
                prior = read_pin(self.project)
                if self.compose.running_image() != prior:
                    raise ValueError("The running image does not match the image pin")
                current_version = self.compose.probe_version()
                if version_key(current_version) != version_key(self.state["from_version"]):
                    raise ValueError("The running version changed after the request")
                release = fetch_release()
                if (release is None or release.version != self.state["version"]
                        or release.digest != self.state["digest"]
                        or release.image != image
                        or version_key(release.version) <= version_key(current_version)):
                    raise ValueError("The queued release is not the latest official upgrade")
                self.phase("pulling", "Pulling the official immutable release image.")
                self.compose.pull(image)
                self.phase("backing_up", "Saving an online SQLite backup before switching images.")
                backup = self.directory / "backups" / (self.state["id"] + ".db")
                backup_database(self.directory.parent / "db" / "tailbale.db", backup)
                self.state.update(
                    prior_image=prior, backup_path=str(backup), rollback_safe=release.rollback_safe,
                    rollback_allowed=(release.rollback_safe is True
                                      and version_key(current_version)[0] == version_key(release.version)[0]),
                )
                self.phase("switching", "Switching to the release image and checking application health.")
                can_rollback = self.state["rollback_allowed"]
                pin_image(self.project, image)
                self.compose.recreate()
            self.compose.wait_healthy(image, self.state["version"])
            self.phase("succeeded", "Update completed; application health and version verified. Database backup retained.")
        except Exception:
            LOG.exception("Host update failed")
            if self.state.get("phase") == "switching" and can_rollback:
                try:
                    self.recovery_fields()
                    self.rollback()
                    return
                except Exception:
                    LOG.exception("Compatible image rollback failed")
            if self.state.get("phase") in {"switching", "rolling_back"}:
                self.phase(
                    "failed",
                    "Update failed; manual recovery required. Inspect host updater logs. "
                    "The database backup and recovery details are retained. No database was restored.",
                )
            else:
                self.phase("failed", "Update stopped before switching images. Inspect host updater logs.")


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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-dir", required=True, type=Path)
    parser.add_argument("--init", action="store_true", help="Pin the latest official release without deploying it")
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
        directory = compose.data_directory() / "updates"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with queue_lock(directory), heartbeat(directory):
            Updater(project, compose, directory).process()
        return 0
    except BlockingIOError:
        LOG.info("Another updater or request is holding the queue lock")
        return 0
    except Exception:
        LOG.exception("Host updater could not run")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
