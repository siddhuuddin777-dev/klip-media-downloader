"""In-memory job tracker with isolated temp directories and automatic cleanup."""

from __future__ import annotations

import logging
import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from app.config import settings
from app.models import (
    AudioBitrate,
    AudioFormat,
    ErrorCode,
    JobResponse,
    JobStatus,
    MediaMode,
    VideoQuality,
)
from app.security import format_bytes

logger = logging.getLogger("klip.jobs")


@dataclass
class JobRecord:
    """Internal mutable job state."""

    job_id: str
    url: str
    mode: MediaMode
    quality: VideoQuality
    audio_format: AudioFormat
    bitrate: AudioBitrate
    job_dir: Path
    format_id: str | None = None
    format_selector: str | None = None
    fallback_selector: str | None = None
    requested_format_label: str | None = None
    stream_url: str | None = None
    title_hint: str | None = None
    is_muxed_audio: bool = False
    status: JobStatus = JobStatus.QUEUED
    progress: float = 0.0
    phase_label: str = "Queued..."
    title: str | None = None
    filename: str | None = None
    format_label: str | None = None
    file_path: Path | None = None
    size_bytes: int | None = None
    speed_text: str | None = None
    eta_text: str | None = None
    extractor: str | None = None
    error: ErrorCode | None = None
    error_message: str | None = None
    error_detail: str | None = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def to_response(self) -> JobResponse:
        return JobResponse(
            job_id=self.job_id,
            status=self.status,
            progress=round(self.progress, 1),
            phase_label=self.phase_label,
            title=self.title,
            filename=self.filename,
            format_label=self.format_label,
            size_bytes=self.size_bytes,
            size_text=format_bytes(self.size_bytes) if self.size_bytes else None,
            speed_text=self.speed_text,
            eta_text=self.eta_text,
            extractor=self.extractor,
            download_url=f"/api/download/file/{self.job_id}" if self.status == JobStatus.READY else None,
            error=self.error,
            error_message=self.error_message,
            error_detail=self.error_detail,
        )


class JobManager:
    """Thread-safe manager for download jobs and temporary file lifecycles."""

    def __init__(self, temp_root: Path) -> None:
        self._temp_root = temp_root
        self._temp_root.mkdir(parents=True, exist_ok=True)
        self._jobs: dict[str, JobRecord] = {}
        self._lock = threading.Lock()

    def create(
        self,
        url: str,
        mode: MediaMode,
        quality: VideoQuality,
        audio_format: AudioFormat,
        bitrate: AudioBitrate,
        *,
        format_id: str | None = None,
        format_selector: str | None = None,
        fallback_selector: str | None = None,
        requested_format_label: str | None = None,
        stream_url: str | None = None,
        title_hint: str | None = None,
        is_muxed_audio: bool = False,
    ) -> JobRecord:
        self.cleanup_expired()
        job_id = uuid.uuid4().hex[:16]
        job_dir = self._temp_root / job_id
        record = JobRecord(
            job_id=job_id,
            url=url,
            mode=mode,
            quality=quality,
            audio_format=audio_format,
            bitrate=bitrate,
            job_dir=job_dir,
            format_id=format_id,
            format_selector=format_selector,
            fallback_selector=fallback_selector,
            requested_format_label=requested_format_label,
            stream_url=stream_url,
            title_hint=title_hint,
            is_muxed_audio=is_muxed_audio,
        )
        with self._lock:
            self._jobs[job_id] = record
        return record

    def get(self, job_id: str) -> JobRecord | None:
        with self._lock:
            return self._jobs.get(job_id)

    def update(
        self,
        job_id: str,
        *,
        status: JobStatus | None = None,
        progress: float | None = None,
        phase_label: str | None = None,
        speed_text: str | None = None,
        eta_text: str | None = None,
        title: str | None = None,
        filename: str | None = None,
        format_label: str | None = None,
        file_path: Path | None = None,
        size_bytes: int | None = None,
        extractor: str | None = None,
        error: ErrorCode | None = None,
        error_message: str | None = None,
        error_detail: str | None = None,
    ) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return
            if status is not None:
                job.status = status
            if progress is not None:
                job.progress = progress
            if phase_label is not None:
                job.phase_label = phase_label
            job.speed_text = speed_text
            job.eta_text = eta_text
            if title is not None:
                job.title = title
            if filename is not None:
                job.filename = filename
            if format_label is not None:
                job.format_label = format_label
            if file_path is not None:
                job.file_path = file_path
            if size_bytes is not None:
                job.size_bytes = size_bytes
            if extractor is not None:
                job.extractor = extractor
            if error is not None:
                job.error = error
            if error_message is not None:
                job.error_message = error_message
            if error_detail is not None:
                job.error_detail = error_detail
            job.updated_at = time.time()

    def cleanup_job_files(self, job_id: str, *, remove_record: bool = False) -> None:
        job_dir: Path | None = None
        with self._lock:
            job = self._jobs.get(job_id)
            if job:
                job_dir = job.job_dir
                job.file_path = None
                if remove_record:
                    self._jobs.pop(job_id, None)
        if job_dir and job_dir.exists():
            shutil.rmtree(job_dir, ignore_errors=True)
            logger.debug("Cleaned temp dir for job %s", job_id)

    def cleanup_expired(self) -> None:
        now = time.time()
        ttl = settings.temp_ttl_seconds
        expired: list[str] = []
        with self._lock:
            for jid, job in self._jobs.items():
                if now - job.updated_at > ttl and job.status in {
                    JobStatus.READY,
                    JobStatus.FAILED,
                }:
                    expired.append(jid)
        for jid in expired:
            self.cleanup_job_files(jid, remove_record=True)

        # Also sweep orphaned temp folders on disk
        if self._temp_root.exists():
            for child in self._temp_root.iterdir():
                if child.is_dir():
                    try:
                        if now - child.stat().st_mtime > ttl:
                            shutil.rmtree(child, ignore_errors=True)
                    except OSError:
                        pass

    def cleanup_all(self) -> None:
        with self._lock:
            self._jobs.clear()
        if self._temp_root.exists():
            shutil.rmtree(self._temp_root, ignore_errors=True)


job_manager = JobManager(settings.temp_dir)
