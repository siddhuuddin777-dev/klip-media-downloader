"""Pydantic schemas and domain error types for Klip API."""

from __future__ import annotations

from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field, field_validator


class ErrorCode(str, Enum):
    """Structured error codes returned to the frontend."""

    INVALID_URL = "INVALID_URL"
    PRIVATE_OR_AUTH = "PRIVATE_OR_AUTH"
    NOT_FOUND = "NOT_FOUND"
    DRM_PROTECTED = "DRM_PROTECTED"
    GEO_RESTRICTED = "GEO_RESTRICTED"
    UNSUPPORTED_URL = "UNSUPPORTED_URL"
    NO_STREAM_FOUND = "NO_STREAM_FOUND"
    TIMEOUT = "TIMEOUT"
    NETWORK_ERROR = "NETWORK_ERROR"
    MISSING_DEPENDENCY = "MISSING_DEPENDENCY"
    FILE_TOO_LARGE = "FILE_TOO_LARGE"
    FETCH_FAILED = "FETCH_FAILED"
    DOWNLOAD_FAILED = "DOWNLOAD_FAILED"


class MediaError(Exception):
    """Domain exception carrying a user-friendly message and HTTP status."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        status_code: int = 422,
        detail: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.detail = detail


class ErrorResponse(BaseModel):
    """JSON error payload returned by all API endpoints."""

    error: ErrorCode
    message: str
    detail: str | None = None


class InfoRequest(BaseModel):
    """Request payload for POST /api/info."""

    url: str = Field(..., min_length=4, max_length=2048, description="Public media URL")

    @field_validator("url")
    @classmethod
    def strip_url(cls, v: str) -> str:
        return v.strip()


class VideoOption(BaseModel):
    """A single real video quality option parsed from yt-dlp or HLS metadata."""

    id: str
    label: str
    height: int | None = None
    width: int | None = None
    actual_height: int | None = None
    fps: int | None = None
    ext: str = "mp4"
    codec: str | None = None
    has_audio: bool = False
    selector: str | None = None
    fallback_selector: str | None = None
    stream_url: str | None = None
    filesize: int | None = None
    detail: str | None = None


class AudioOption(BaseModel):
    """A single real audio quality/format option parsed from yt-dlp or HLS metadata."""

    id: str
    label: str
    bitrate: int | None = None
    ext: str = "m4a"
    codec: str = "M4A"
    selector: str | None = None
    fallback_selector: str | None = None
    stream_url: str | None = None
    filesize: int | None = None
    is_muxed: bool = False
    detail: str | None = None


class FormatSummary(BaseModel):
    """Available real stream options detected for a media item."""

    video_options: list[VideoOption] = Field(default_factory=list)
    audio_options: list[AudioOption] = Field(default_factory=list)
    video_qualities: list[str] = Field(default_factory=list)
    audio_formats: list[str] = Field(default_factory=list)
    audio_bitrates: list[str] = Field(default_factory=list)


class MediaInfoResponse(BaseModel):
    """Normalized metadata returned by /api/info."""

    url: str
    title: str
    thumbnail: str | None = None
    duration: float | None = None
    duration_text: str | None = None
    platform: str
    extractor: Literal["yt-dlp", "playwright"]
    stream_type: str | None = None  # e.g. "mp4", "hls", "dash", "adaptive"
    uploader: str | None = None
    stream_url: str | None = None
    is_live: bool = False
    formats: FormatSummary = Field(default_factory=FormatSummary)


MediaMode = Literal["video", "audio"]
VideoQuality = str
AudioFormat = str
AudioBitrate = str


class DownloadRequest(BaseModel):
    """Request payload for POST /api/download."""

    url: str = Field(..., min_length=4, max_length=2048)
    mode: MediaMode = "video"
    quality: VideoQuality = ""
    audio_format: AudioFormat = ""
    bitrate: AudioBitrate = ""
    format_id: str | None = Field(default=None, max_length=128)
    format_selector: str | None = Field(default=None, max_length=256)
    fallback_selector: str | None = Field(default=None, max_length=256)
    format_label: str | None = Field(default=None, max_length=80)
    stream_url: str | None = Field(default=None, max_length=4096)
    title: str | None = Field(default=None, max_length=200)
    is_muxed_audio: bool = False

    @field_validator("url")
    @classmethod
    def strip_url(cls, v: str) -> str:
        return v.strip()

    @field_validator("stream_url")
    @classmethod
    def strip_stream_url(cls, v: str | None) -> str | None:
        if v is None:
            return None
        s = v.strip()
        return s or None


class JobStatus(str, Enum):
    """Lifecycle states of a background download/merge job."""

    QUEUED = "queued"
    EXTRACTING = "extracting"
    SNIFFING = "sniffing"
    DOWNLOADING = "downloading"
    MERGING = "merging"
    READY = "ready"
    FAILED = "failed"


class JobResponse(BaseModel):
    """Snapshot of a download job for UI polling and SSE updates."""

    job_id: str
    status: JobStatus
    progress: float = 0.0  # 0..100
    phase_label: str = "Queued"
    title: str | None = None
    filename: str | None = None
    format_label: str | None = None
    size_bytes: int | None = None
    size_text: str | None = None
    speed_text: str | None = None
    eta_text: str | None = None
    extractor: str | None = None
    download_url: str | None = None
    error: ErrorCode | None = None
    error_message: str | None = None
    error_detail: str | None = None


class HealthResponse(BaseModel):
    """Environment diagnostics returned by GET /api/health."""

    status: str
    ffmpeg: bool
    ffprobe: bool
    js_runtime: str | None
    yt_dlp_version: str
    plugins_dir: str
    plugins_found: list[str]
