"""FastAPI server for Klip — Personal Media Downloader PWA."""

from __future__ import annotations

import asyncio
import logging
import mimetypes
import shutil
import tempfile
import urllib.parse
from contextlib import asynccontextmanager
from pathlib import Path

import yt_dlp
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask

from app.config import settings
from app.extractor import (
    ensure_plugin_path,
    execute_download_pipeline,
    fetch_media_info,
)
from app.jobs import job_manager
from app.models import (
    AudioBitrate,
    AudioFormat,
    DownloadRequest,
    ErrorCode,
    ErrorResponse,
    HealthResponse,
    InfoRequest,
    JobResponse,
    JobStatus,
    MediaError,
    MediaInfoResponse,
    MediaMode,
    VideoQuality,
)
from app.security import validate_public_url

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("klip.api")


@asynccontextmanager
async def lifespan(_: FastAPI):
    ensure_plugin_path()
    settings.temp_dir.mkdir(parents=True, exist_ok=True)
    job_manager.cleanup_expired()
    logger.info(
        "In started | yt-dlp=%s | js_runtime=%s | ffmpeg=%s",
        yt_dlp.version.__version__,
        settings.js_runtime_name or "none",
        "ok" if settings.ffmpeg_path else "missing",
    )
    yield
    job_manager.cleanup_all()


app = FastAPI(
    title="In",
    description="Lightweight mobile-first PWA for public, non-DRM video & audio URLs.",
    version="1.2.4",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST", "DELETE", "HEAD", "OPTIONS"],
    allow_headers=["*"],
)


@app.exception_handler(MediaError)
async def handle_media_error(_, exc: MediaError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content=ErrorResponse(
            error=exc.code,
            message=exc.message,
            detail=exc.detail,
        ).model_dump(),
    )


@app.exception_handler(RequestValidationError)
async def handle_validation_error(_, exc: RequestValidationError) -> JSONResponse:
    return JSONResponse(
        status_code=400,
        content=ErrorResponse(
            error=ErrorCode.INVALID_URL,
            message="Please check your input and try again.",
            detail=str(exc.errors()[0].get("msg")) if exc.errors() else None,
        ).model_dump(),
    )


@app.exception_handler(TimeoutError)
async def handle_timeout_error(_, __: TimeoutError) -> JSONResponse:
    return JSONResponse(
        status_code=504,
        content=ErrorResponse(
            error=ErrorCode.TIMEOUT,
            message="The source site took too long to respond. Please try again.",
        ).model_dump(),
    )


def _content_disposition(filename: str) -> str:
    """Build RFC 5987 safe Content-Disposition attachment header."""
    ascii_fallback = filename.encode("ascii", "ignore").decode("ascii").strip() or "media.mp4"
    ascii_fallback = ascii_fallback.replace('"', "")
    encoded = urllib.parse.quote(filename, safe="")
    return f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded}'


def _run_download_job(job_id: str) -> None:
    job = job_manager.get(job_id)
    if not job:
        return

    job_manager.update(
        job_id,
        status=JobStatus.EXTRACTING,
        progress=3.0,
        phase_label="Extracting with yt-dlp...",
    )

    def _progress(pct: float, label: str, speed: str | None, eta: str | None) -> None:
        lower = label.lower()
        if "scanning" in lower:
            st = JobStatus.SNIFFING
        elif "merging" in lower or "processing" in lower:
            st = JobStatus.MERGING
        elif "download" in lower:
            st = JobStatus.DOWNLOADING
        else:
            st = JobStatus.EXTRACTING
        job_manager.update(
            job_id,
            status=st,
            progress=pct,
            phase_label=label,
            speed_text=speed,
            eta_text=eta,
        )

    try:
        artifact = execute_download_pipeline(
            url=job.url,
            job_dir=job.job_dir,
            mode=job.mode,
            quality=job.quality,
            audio_format=job.audio_format,
            bitrate=job.bitrate,
            on_progress=_progress,
            format_id=job.format_id,
            format_selector=job.format_selector,
            fallback_selector=job.fallback_selector,
            requested_format_label=job.requested_format_label,
            stream_url=job.stream_url,
            title_hint=job.title_hint,
            is_muxed_audio=job.is_muxed_audio,
        )
        job_manager.update(
            job_id,
            status=JobStatus.READY,
            progress=100.0,
            phase_label="Ready to download",
            title=artifact.title,
            filename=artifact.filename,
            format_label=artifact.format_label,
            file_path=artifact.path,
            size_bytes=artifact.size_bytes,
            extractor=artifact.extractor,
        )
    except MediaError as exc:
        job_manager.cleanup_job_files(job_id)
        job_manager.update(
            job_id,
            status=JobStatus.FAILED,
            progress=0.0,
            phase_label="Failed",
            error=exc.code,
            error_message=exc.message,
            error_detail=exc.detail,
        )
    except Exception as exc:
        logger.exception("Unhandled error in download job %s", job_id)
        job_manager.cleanup_job_files(job_id)
        job_manager.update(
            job_id,
            status=JobStatus.FAILED,
            progress=0.0,
            phase_label="Failed",
            error=ErrorCode.DOWNLOAD_FAILED,
            error_message="Something went wrong while preparing your download.",
        )


# ---------------------------------------------------------------------------
# Health & Diagnostics
# ---------------------------------------------------------------------------
@app.get("/api/health", response_model=HealthResponse)
async def health_check() -> HealthResponse:
    plugins = ensure_plugin_path()
    return HealthResponse(
        status="ok",
        ffmpeg=bool(settings.ffmpeg_path),
        ffprobe=bool(settings.ffprobe_path),
        js_runtime=settings.js_runtime_name,
        yt_dlp_version=yt_dlp.version.__version__,
        plugins_dir=str(settings.plugin_dir),
        plugins_found=plugins,
    )


# ---------------------------------------------------------------------------
# Metadata Preview (/api/info)
# ---------------------------------------------------------------------------
@app.post("/api/info", response_model=MediaInfoResponse)
async def info_post(payload: InfoRequest) -> MediaInfoResponse:
    """Fetch normalized media metadata via yt-dlp -> Playwright fallback."""
    return await asyncio.wait_for(
        asyncio.to_thread(fetch_media_info, payload.url),
        timeout=settings.info_timeout_seconds,
    )


@app.get("/api/info", response_model=MediaInfoResponse)
async def info_get(url: str = Query(..., min_length=4, max_length=2048)) -> MediaInfoResponse:
    """GET convenience variant for /api/info."""
    return await asyncio.wait_for(
        asyncio.to_thread(fetch_media_info, url),
        timeout=settings.info_timeout_seconds,
    )


# ---------------------------------------------------------------------------
# Download Pipeline (/api/download)
# ---------------------------------------------------------------------------
@app.post("/api/download", response_model=JobResponse, status_code=202)
async def start_download(payload: DownloadRequest) -> JobResponse:
    """Validate URL, queue background extraction/merge job, and return job snapshot."""
    validated_url = validate_public_url(payload.url)
    validated_stream = validate_public_url(payload.stream_url) if payload.stream_url else None
    record = job_manager.create(
        url=validated_url,
        mode=payload.mode,
        quality=payload.quality,
        audio_format=payload.audio_format,
        bitrate=payload.bitrate,
        format_id=payload.format_id,
        format_selector=payload.format_selector,
        fallback_selector=payload.fallback_selector,
        requested_format_label=payload.format_label,
        stream_url=validated_stream,
        title_hint=payload.title,
        is_muxed_audio=payload.is_muxed_audio,
    )
    asyncio.create_task(asyncio.to_thread(_run_download_job, record.job_id))
    return record.to_response()


@app.get("/api/download")
async def direct_download(
    url: str = Query(..., min_length=4, max_length=2048),
    mode: MediaMode = Query("video"),
    quality: VideoQuality = Query(""),
    audio_format: AudioFormat = Query(""),
    bitrate: AudioBitrate = Query(""),
    format_id: str | None = Query(None, max_length=128),
    format_selector: str | None = Query(None, max_length=256),
    fallback_selector: str | None = Query(None, max_length=256),
    format_label: str | None = Query(None, max_length=80),
    stream_url: str | None = Query(None, max_length=4096),
) -> FileResponse:
    """Direct streaming/download endpoint with automatic temp cleanup after transfer."""
    validated_url = validate_public_url(url)
    validated_stream = validate_public_url(stream_url) if stream_url else None
    tmp_dir = Path(tempfile.mkdtemp(prefix="klip_direct_", dir=str(settings.temp_dir)))

    def _noop(*_args) -> None:
        return None

    try:
        artifact = await asyncio.wait_for(
            asyncio.to_thread(
                execute_download_pipeline,
                validated_url,
                tmp_dir,
                mode,
                quality,
                audio_format,
                bitrate,
                _noop,
                format_id=format_id,
                format_selector=format_selector,
                fallback_selector=fallback_selector,
                requested_format_label=format_label,
                stream_url=validated_stream,
            ),
            timeout=settings.download_timeout_seconds,
        )
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise

    media_type = mimetypes.guess_type(artifact.filename)[0] or "application/octet-stream"
    return FileResponse(
        path=str(artifact.path),
        media_type=media_type,
        headers={
            "Content-Disposition": _content_disposition(artifact.filename),
            "X-Klip-Extractor": artifact.extractor,
            "Cache-Control": "no-store",
        },
        background=BackgroundTask(shutil.rmtree, str(tmp_dir), True),
    )


@app.get("/api/jobs/{job_id}", response_model=JobResponse)
async def get_job_status(job_id: str) -> JobResponse:
    """Return live progress snapshot for a download job."""
    job = job_manager.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Download job not found or expired.")
    return job.to_response()


@app.delete("/api/jobs/{job_id}")
async def cancel_job(job_id: str) -> dict[str, bool]:
    """Cancel/clean up a job's temporary files."""
    job_manager.cleanup_job_files(job_id, remove_record=True)
    return {"ok": True}


@app.api_route("/api/download/file/{job_id}", methods=["GET", "HEAD"])
async def serve_job_file(job_id: str, request: Request) -> FileResponse:
    """Stream the finished media file and automatically delete its temp directory after transfer."""
    job = job_manager.get(job_id)
    if not job or job.status != JobStatus.READY or not job.file_path or not job.file_path.exists():
        raise HTTPException(status_code=404, detail="File is not ready or has already been cleaned up.")

    filename = job.filename or job.file_path.name
    media_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    path = job.file_path
    file_size = path.stat().st_size

    # Avoid deleting the temp file during HEAD or tiny initial Range probes from mobile browsers
    is_head = request.method == "HEAD"
    range_header = request.headers.get("range", "")
    is_partial_probe = False
    if range_header.startswith("bytes="):
        spec = range_header[6:].split(",", 1)[0].strip()
        if "-" in spec:
            _, end_str = spec.split("-", 1)
            if end_str.isdigit() and int(end_str) < max(file_size - 1, 0):
                is_partial_probe = True

    def _cleanup() -> None:
        job_manager.cleanup_job_files(job_id, remove_record=False)

    return FileResponse(
        path=str(path),
        media_type=media_type,
        headers={
            "Content-Disposition": _content_disposition(filename),
            "Cache-Control": "no-store",
        },
        background=None if (is_head or is_partial_probe) else BackgroundTask(_cleanup),
    )


# ---------------------------------------------------------------------------
# Static Frontend & PWA Assets
# ---------------------------------------------------------------------------
@app.get("/favicon.ico", include_in_schema=False)
async def favicon() -> FileResponse:
    return FileResponse(
        settings.static_dir / "icons" / "icon-192.png",
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/sw.js", include_in_schema=False)
async def service_worker() -> FileResponse:
    return FileResponse(
        settings.static_dir / "sw.js",
        media_type="application/javascript",
        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"},
    )


@app.get("/manifest.json", include_in_schema=False)
async def web_manifest() -> FileResponse:
    return FileResponse(
        settings.static_dir / "manifest.json",
        media_type="application/manifest+json",
    )


@app.get("/", include_in_schema=False)
async def index() -> FileResponse:
    return FileResponse(settings.static_dir / "index.html")


app.mount("/static", StaticFiles(directory=str(settings.static_dir)), name="static")
