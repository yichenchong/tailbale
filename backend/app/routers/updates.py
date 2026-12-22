"""Admin-only updater discovery and durable job submission."""

import time
from http.client import HTTPException as UpstreamHTTPError
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app import self_update
from app.auth import get_current_user
from app.config import settings
from app.fsutil import fsync_directory_strict
from app.version import __version__

router = APIRouter(prefix="/api/updates", tags=["updates"], dependencies=[Depends(get_current_user)])


class UpdateJob(BaseModel):
    id: str
    version: str
    phase: Literal[
        "queued", "pulling", "backing_up", "switching", "rolling_back",
        "succeeded", "rolled_back", "failed",
    ]
    message: str
    updated_at: float
    recovery_required: bool = False


class UpdateStatus(BaseModel):
    enabled: bool
    helper_online: bool
    current_version: str
    job: UpdateJob | None


class AvailableRelease(BaseModel):
    version: str
    url: str


class ReleaseCheck(BaseModel):
    current_version: str
    release: AvailableRelease | None


JobId = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]


class UpdateRequest(BaseModel):
    version: str = Field(max_length=29)
    id: JobId
    prior_job_id: JobId | None


def _enabled() -> bool:
    return settings.self_update_enabled and self_update.HOST_UPDATES_SUPPORTED


def _get_newer_release() -> self_update.Release | None:
    try:
        current = self_update.version_key(__version__)
    except ValueError:
        return None
    try:
        release = self_update.fetch_release()
        if release is not None and self_update.version_key(release.version) > current:
            return release
    except (OSError, UpstreamHTTPError, ValueError) as exc:
        raise HTTPException(502, "Could not check the official Tailbale release") from exc
    return None


def _recovery_required(job: dict) -> bool:
    return job["phase"] == "failed" and bool(job.get("prior_image"))


def _public_job(job: dict) -> UpdateJob:
    return UpdateJob.model_validate(job | {"recovery_required": _recovery_required(job)})


@router.get("", response_model=UpdateStatus)
def update_status() -> UpdateStatus:
    directory = settings.data_dir / "updates"
    enabled = _enabled()
    job = self_update.read_state(directory) if enabled else None
    return UpdateStatus(
        enabled=enabled,
        helper_online=enabled and self_update.helper_online(directory),
        current_version=__version__,
        job=_public_job(job) if job is not None else None,
    )


@router.get("/release", response_model=ReleaseCheck)
def available_release() -> ReleaseCheck:
    release = _get_newer_release()
    return ReleaseCheck(
        current_version=__version__,
        release=AvailableRelease(version=release.version, url=release.url) if release is not None else None,
    )


@router.post("", response_model=UpdateJob, status_code=202)
def queue_update(body: UpdateRequest, request: Request) -> UpdateJob:
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise HTTPException(415, "Content-Type must be application/json")
    if not _enabled():
        raise HTTPException(409, "In-app updates are not enabled for this deployment")
    directory = settings.data_dir / "updates"
    previous_job = self_update.read_state(directory)
    if previous_job is not None and previous_job["id"] == body.id and previous_job["version"] == body.version:
        fsync_directory_strict(directory)
        return _public_job(previous_job)
    if not self_update.helper_online(directory):
        raise HTTPException(503, "The Tailbale host updater is offline")
    release = _get_newer_release()
    try:
        with self_update.queue_lock(directory):
            previous_job = self_update.read_state(directory)
            if previous_job is not None and previous_job["id"] == body.id:
                if previous_job["version"] != body.version:
                    raise HTTPException(409, "Update request ID belongs to a different version")
                fsync_directory_strict(directory)
                return _public_job(previous_job)
            if release is None or body.version != release.version:
                raise HTTPException(410, "Release changed or is no longer available; check for updates again")
            if previous_job is not None:
                if previous_job["phase"] in self_update.ACTIVE_PHASES:
                    raise HTTPException(409, "A Tailbale update is already in progress")
                if _recovery_required(previous_job):
                    raise HTTPException(409, "Resolve the previous update on the Docker host before trying again")
            if body.prior_job_id != (previous_job["id"] if previous_job is not None else None):
                raise HTTPException(409, "Update status changed; check the current job before trying again")
            if not self_update.helper_online(directory):
                raise HTTPException(503, "The Tailbale host updater is offline")
            job = {
                "id": body.id,
                "from_version": __version__,
                "version": release.version,
                "digest": release.digest,
                "phase": "queued",
                "message": "Waiting for the Docker host updater.",
                "updated_at": time.time(),
            }
            # The helper may have just created updates/. Make that directory
            # entry durable before acknowledging a job stored underneath it.
            fsync_directory_strict(directory.parent)
            self_update.write_state(directory, job)
    except BlockingIOError as exc:
        raise HTTPException(503, "The host update queue is busy; retry this request shortly") from exc
    return _public_job(job)
