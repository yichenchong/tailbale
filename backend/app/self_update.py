"""Disk and release protocol shared with the stdlib-only Linux host updater."""

import json
import re
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from app.fsutil import atomic_write_text, fsync_directory_strict

REPOSITORY = "yichenchong/tailbale"
IMAGE_REPOSITORY = f"ghcr.io/{REPOSITORY}"
RELEASE_ASSET = "tailbale-update.json"
HOST_UPDATES_SUPPORTED = sys.platform == "linux"
ACTIVE_PHASES = frozenset({"queued", "pulling", "backing_up", "switching", "rolling_back"})
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_VERSION = re.compile(r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})")


def version_key(version: str) -> tuple[int, int, int]:
    match = _VERSION.fullmatch(version)
    if match is None:
        raise ValueError("Invalid Tailbale version")
    major, minor, patch = (int(part) for part in match.groups())
    return major, minor, patch


def valid_image(image: str) -> bool:
    repository, _, digest = image.partition("@")
    return repository == IMAGE_REPOSITORY and _DIGEST.fullmatch(digest) is not None


@dataclass(frozen=True)
class Release:
    version: str
    digest: str
    rollback_safe: bool

    @property
    def image(self) -> str:
        return f"{IMAGE_REPOSITORY}@{self.digest}"

    @property
    def url(self) -> str:
        return f"https://github.com/{REPOSITORY}/releases/tag/v{self.version}"


def fetch_release() -> Release | None:
    """Fetch only the publisher's stable release manifest, never a caller URL."""
    url = f"https://github.com/{REPOSITORY}/releases/latest/download/{RELEASE_ASSET}"
    request = Request(url, headers={"User-Agent": "tailbale-update"})
    try:
        with urlopen(request, timeout=8) as response:
            raw = response.read(4097)
    except HTTPError as exc:
        if exc.code == 404:
            return None
        raise
    if len(raw) > 4096:
        raise ValueError("Oversized Tailbale release manifest")
    manifest = json.loads(raw)
    if not isinstance(manifest, dict):
        raise ValueError("Invalid Tailbale release manifest")
    version, digest, rollback = (manifest.get(key) for key in ("version", "digest", "rollback_safe"))
    if not isinstance(version, str) or not isinstance(digest, str) or not isinstance(rollback, bool):
        raise ValueError("Invalid Tailbale release manifest")
    version_key(version)
    if not _DIGEST.fullmatch(digest):
        raise ValueError("Invalid Tailbale image digest")
    return Release(version, digest, rollback)


def read_state(directory: Path) -> dict | None:
    try:
        state = json.loads((directory / "job.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(state, dict):
        raise ValueError("Invalid Tailbale update job")
    return state


def requires_recovery(job: dict) -> bool:
    return job["phase"] == "failed" and bool(job.get("prior_image")) and not job.get("recovery_acknowledged")


def write_state(directory: Path, state: dict) -> None:
    atomic_write_text(
        directory / "job.json",
        json.dumps(state | {"updated_at": time.time()}),
        fsync_dir=False,
    )
    fsync_directory_strict(directory)


@contextmanager
def queue_lock(directory: Path) -> Iterator[None]:
    import fcntl

    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / "queue.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def touch_heartbeat(directory: Path) -> None:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic_write_text(directory / "heartbeat", "")


def helper_online(directory: Path) -> bool:
    try:
        age = time.time() - (directory / "heartbeat").stat().st_mtime
    except FileNotFoundError:
        return False
    return 0 <= age < 180
