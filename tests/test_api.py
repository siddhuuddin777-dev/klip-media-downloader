"""Tests for Klip API validation, security guards, error classification, and cleanup."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.extractor import classify_yt_dlp_error, fetch_media_info
from app.jobs import job_manager
from app.main import app
from app.models import ErrorCode, JobStatus, MediaError, MediaInfoResponse
from app.security import format_bytes, format_duration, sanitize_filename, validate_public_url


@pytest.fixture()
def client() -> TestClient:
    return TestClient(app)


# ---------------------------------------------------------------------------
# Health & PWA Assets
# ---------------------------------------------------------------------------
def test_health_endpoint(client: TestClient) -> None:
    resp = client.get("/api/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert data["ffmpeg"] is True
    assert data["js_runtime"] in {"deno", "node"}
    assert isinstance(data["plugins_found"], list)


def test_pwa_shell_assets(client: TestClient) -> None:
    for path, expected_type in [
        ("/", "text/html"),
        ("/manifest.json", "manifest"),
        ("/sw.js", "javascript"),
        ("/static/styles.css", "text/css"),
        ("/static/app.js", "javascript"),
        ("/static/icons/icon-192.png", "image/png"),
        ("/static/icons/icon-512.png", "image/png"),
    ]:
        resp = client.get(path)
        assert resp.status_code == 200, f"{path} returned {resp.status_code}"
        assert expected_type in resp.headers.get("content-type", "")


# ---------------------------------------------------------------------------
# URL Validation / SSRF Guards
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "not-a-url",
        "file:///etc/passwd",
        "ftp://example.com/video.mp4",
        "javascript:alert(1)",
        "http://localhost:8000/secret",
        "http://127.0.0.1/admin",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/internal.mp4",
        "http://192.168.1.10/cam.m3u8",
    ],
)
def test_validate_public_url_blocks_unsafe_targets(bad_url: str) -> None:
    with pytest.raises(MediaError) as exc_info:
        validate_public_url(bad_url, allow_private=False)
    assert exc_info.value.code == ErrorCode.INVALID_URL


def test_api_info_rejects_invalid_and_private_urls(client: TestClient) -> None:
    r1 = client.post("/api/info", json={"url": "file:///etc/passwd"})
    assert r1.status_code == 400
    assert r1.json()["error"] == ErrorCode.INVALID_URL.value

    r2 = client.post("/api/info", json={"url": "http://127.0.0.1:8000/test.mp4"})
    assert r2.status_code == 400
    assert r2.json()["error"] == ErrorCode.INVALID_URL.value

    r3 = client.post("/api/info", json={"url": "   "})
    assert r3.status_code == 400
    assert r3.json()["error"] == ErrorCode.INVALID_URL.value


def test_api_download_rejects_private_urls(client: TestClient) -> None:
    resp = client.post(
        "/api/download",
        json={"url": "http://192.168.0.1/video.mp4", "mode": "video", "quality": "720"},
    )
    assert resp.status_code == 400
    assert resp.json()["error"] == ErrorCode.INVALID_URL.value


# ---------------------------------------------------------------------------
# Error Classification & Friendly Messages
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("raw_msg", "expected_code"),
    [
        ("ERROR: This video is DRM protected.", ErrorCode.DRM_PROTECTED),
        ("ERROR: Widevine license required", ErrorCode.DRM_PROTECTED),
        ("ERROR: Private video. Sign in if you've been granted access", ErrorCode.PRIVATE_OR_AUTH),
        ("ERROR: HTTP Error 403: Forbidden", ErrorCode.PRIVATE_OR_AUTH),
        ("ERROR: Video unavailable. This video has been removed", ErrorCode.NOT_FOUND),
        ("ERROR: HTTP Error 404: Not Found", ErrorCode.NOT_FOUND),
        ("ERROR: This video is not available in your country", ErrorCode.GEO_RESTRICTED),
        ("ERROR: Unsupported URL: https://example.com/page", ErrorCode.UNSUPPORTED_URL),
    ],
)
def test_classify_yt_dlp_error(raw_msg: str, expected_code: ErrorCode) -> None:
    err = classify_yt_dlp_error(Exception(raw_msg))
    assert err.code == expected_code
    assert len(err.message) > 10


def test_api_info_surfaces_drm_error_without_fallback(client: TestClient) -> None:
    drm_error = MediaError(
        ErrorCode.DRM_PROTECTED,
        "This media is DRM-protected and cannot be downloaded.",
        status_code=422,
    )
    with (
        patch("app.extractor.validate_public_url", return_value="https://example.com/drm"),
        patch("app.extractor._extract_with_yt_dlp", side_effect=drm_error),
        patch("app.extractor._sniff_stream_with_playwright") as mock_sniffer,
    ):
        resp = client.post("/api/info", json={"url": "https://example.com/drm"})
        assert resp.status_code == 422
        assert resp.json()["error"] == ErrorCode.DRM_PROTECTED.value
        mock_sniffer.assert_not_called()


def test_fetch_media_info_falls_back_to_playwright_on_unsupported() -> None:
    unsupported = MediaError(
        ErrorCode.UNSUPPORTED_URL,
        "Direct extractor did not recognize this URL.",
        status_code=422,
    )
    from app.extractor import SniffedStream

    fake_sniffed = SniffedStream(
        url="https://cdn.example.com/video/master.m3u8",
        stream_type="hls",
        score=120,
        title="Demo HLS Clip",
        thumbnail="https://cdn.example.com/poster.jpg",
        duration=95.0,
        platform="example.com",
    )
    with (
        patch("app.extractor.validate_public_url", return_value="https://example.com/watch"),
        patch("app.extractor._extract_with_yt_dlp", side_effect=unsupported),
        patch("app.extractor._sniff_stream_with_playwright", return_value=fake_sniffed),
    ):
        info = fetch_media_info("https://example.com/watch")
        assert isinstance(info, MediaInfoResponse)
        assert info.extractor == "playwright"
        assert info.stream_type == "hls"
        assert info.duration_text == "1:35"


def test_api_info_mocked_success(client: TestClient) -> None:
    fake = MediaInfoResponse(
        url="https://example.com/video",
        title="Sample Public Video",
        thumbnail=None,
        duration=125.0,
        duration_text="2:05",
        platform="Example",
        extractor="yt-dlp",
        stream_type="mp4",
    )
    with patch("app.main.fetch_media_info", return_value=fake):
        resp = client.post("/api/info", json={"url": "https://example.com/video"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["title"] == "Sample Public Video"
        assert body["duration_text"] == "2:05"
        assert body["extractor"] == "yt-dlp"


# ---------------------------------------------------------------------------
# Helpers & Temp File Cleanup
# ---------------------------------------------------------------------------
def test_sanitize_filename_and_formatters() -> None:
    assert sanitize_filename('../../bad:name*?.mp4', 'mp4') == "bad name .mp4".replace(" .", ".") or "/" not in sanitize_filename('../../bad:name*?', 'mp4')
    safe = sanitize_filename('Cool / Video: "Test"?', "MP3")
    assert "/" not in safe and ":" not in safe and '"' not in safe
    assert safe.endswith(".mp3")
    assert format_duration(65) == "1:05"
    assert format_duration(3661) == "1:01:01"
    assert format_bytes(1024 * 1024 * 3.5) == "3.5 MB"


def test_job_file_serving_cleans_up_temp_dir(client: TestClient, tmp_path: Path) -> None:
    job = job_manager.create("https://example.com/v", "video", "720", "mp3", "320")
    job.job_dir.mkdir(parents=True, exist_ok=True)
    dummy = job.job_dir / "sample.mp4"
    dummy.write_bytes(b"fake-mp4-content-12345")
    job_manager.update(
        job.job_id,
        status=JobStatus.READY,
        progress=100.0,
        phase_label="Ready",
        title="Sample",
        filename="Sample.mp4",
        format_label="MP4 · 720p",
        file_path=dummy,
        size_bytes=dummy.stat().st_size,
        extractor="yt-dlp",
    )

    resp = client.get(f"/api/download/file/{job.job_id}")
    assert resp.status_code == 200
    assert resp.content == b"fake-mp4-content-12345"
    assert "attachment" in resp.headers.get("content-disposition", "")
    # Background cleanup deletes the temporary directory immediately after transfer
    assert not job.job_dir.exists()

    # Subsequent fetch returns 404 since temp file was cleaned up
    resp2 = client.get(f"/api/download/file/{job.job_id}")
    assert resp2.status_code == 404


# ---------------------------------------------------------------------------
# Regression Tests for Bugs Fixed After Review
# ---------------------------------------------------------------------------
def test_extract_url_and_strip_tracking() -> None:
    from app.security import extract_url_from_text, strip_tracking_params

    caption = "Check this reel! https://www.instagram.com/reel/AbCd123/?igsh=xyz&utm_source=ig_web_copy_link!"
    extracted = extract_url_from_text(caption)
    assert extracted == "https://www.instagram.com/reel/AbCd123/?igsh=xyz&utm_source=ig_web_copy_link"
    cleaned = strip_tracking_params(extracted)
    assert cleaned == "https://www.instagram.com/reel/AbCd123/"

    # Preserve non-tracking query params like YouTube ?v=
    yt = "https://www.youtube.com/watch?v=dQw4w9WgXcQ&utm_medium=share&fbclid=123"
    assert strip_tracking_params(yt) == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


def test_classify_social_and_fetch_errors() -> None:
    rate_err = classify_yt_dlp_error(
        Exception("ERROR: [Instagram] abc: Requested content is not available, rate-limit reached or login required")
    )
    assert rate_err.code == ErrorCode.PRIVATE_OR_AUTH

    empty_err = classify_yt_dlp_error(Exception("ERROR: Instagram sent an empty media response"))
    assert empty_err.code == ErrorCode.PRIVATE_OR_AUTH

    img_err = classify_yt_dlp_error(Exception("ERROR: There's no video in this post"))
    assert img_err.code == ErrorCode.NO_STREAM_FOUND

    unknown_fetch = classify_yt_dlp_error(
        Exception("Some completely unexpected extractor error"),
        default_code=ErrorCode.FETCH_FAILED,
    )
    assert unknown_fetch.code == ErrorCode.FETCH_FAILED


def test_resolve_public_redirects_blocks_ssrf_hop() -> None:
    import io
    import urllib.error
    from email.message import Message
    from app.security import resolve_public_redirects

    hdrs = Message()
    hdrs["Location"] = "http://127.0.0.1:8000/internal.mp4"
    redirect_exc = urllib.error.HTTPError(
        "https://www.instagram.com/share/reel/abc/", 302, "Found", hdrs, io.BytesIO()
    )

    with (
        patch("app.security.validate_public_url", side_effect=lambda u, **kw: (
            (_ for _ in ()).throw(MediaError(ErrorCode.INVALID_URL, "blocked", status_code=400))
            if "127.0.0.1" in u else u
        )),
        patch("urllib.request.build_opener") as mock_opener,
    ):
        mock_opener.return_value.open.side_effect = redirect_exc
        with pytest.raises(MediaError) as exc_info:
            resolve_public_redirects("https://www.instagram.com/share/reel/abc/")
        assert exc_info.value.code == ErrorCode.INVALID_URL


def test_favicon_head_and_delete_job(client: TestClient) -> None:
    fav = client.get("/favicon.ico")
    assert fav.status_code == 200
    assert "image/png" in fav.headers.get("content-type", "")

    job = job_manager.create("https://example.com/v2", "video", "720", "mp3", "320")
    job.job_dir.mkdir(parents=True, exist_ok=True)
    dummy = job.job_dir / "keep.mp4"
    dummy.write_bytes(b"video-bytes")
    job_manager.update(
        job.job_id,
        status=JobStatus.READY,
        progress=100.0,
        phase_label="Ready",
        filename="keep.mp4",
        file_path=dummy,
        size_bytes=dummy.stat().st_size,
    )

    # HEAD probe must NOT delete the temp file
    h = client.head(f"/api/download/file/{job.job_id}")
    assert h.status_code == 200
    assert dummy.exists()

    # DELETE cleans up the job and temp directory
    d = client.delete(f"/api/jobs/{job.job_id}")
    assert d.status_code == 200
    assert not job.job_dir.exists()


def test_info_timeout_returns_friendly_504(client: TestClient) -> None:
    with patch("app.main.fetch_media_info", side_effect=TimeoutError("slow host")):
        resp = client.post("/api/info", json={"url": "https://example.com/slow"})
        assert resp.status_code == 504
        assert resp.json()["error"] == ErrorCode.TIMEOUT.value


def test_instagram_share_canonical_html_extraction() -> None:
    from app.security import _extract_canonical_from_html

    html = '<html><head><meta property="og:url" content="https://www.instagram.com/reel/DN5uoz-CS3g/?igsh=abc" /></head></html>'
    assert (
        _extract_canonical_from_html("https://www.instagram.com/share/reel/xyz/", html)
        == "https://www.instagram.com/reel/DN5uoz-CS3g/"
    )
    assert _extract_canonical_from_html("https://example.com/page", html) is None


def test_instagram_embed_fallback_used_on_rate_limit() -> None:
    from app.extractor import SniffedStream

    rate_limit = MediaError(
        ErrorCode.PRIVATE_OR_AUTH,
        "Rate-limited",
        status_code=422,
    )
    fake_ig = SniffedStream(
        url="https://cdn.example.com/reel.mp4",
        stream_type="mp4",
        score=130,
        title="Public Reel",
        thumbnail="https://cdn.example.com/thumb.jpg",
        duration=22.0,
        platform="Instagram",
    )
    with (
        patch("app.extractor.validate_public_url", return_value="https://www.instagram.com/reel/DN5uoz-CS3g/"),
        patch("app.extractor.resolve_public_redirects", return_value="https://www.instagram.com/reel/DN5uoz-CS3g/"),
        patch("app.extractor._extract_with_yt_dlp", side_effect=rate_limit),
        patch("app.extractor._extract_instagram_embed", return_value=fake_ig),
    ):
        info = fetch_media_info("https://www.instagram.com/reel/DN5uoz-CS3g/")
        assert info.platform == "Instagram"
        assert info.title == "Public Reel"
        assert info.duration_text == "0:22"


def test_sniffer_ignores_preview_loops() -> None:
    from app.extractor import _is_ad_url

    assert _is_ad_url("https://cdn.example.com/videos/preview/clip.mp4") is True
    assert _is_ad_url("https://cdn.example.com/videos/thumb_video.mp4") is True
    assert _is_ad_url("https://cdn.example.com/videos/full_1080p.mp4") is False


def test_pk_to_shortcode_and_json_scanner() -> None:
    import json
    from app.extractor import _extract_json_string_field
    from app.security import _extract_canonical_from_html, pk_to_instagram_shortcode

    assert pk_to_instagram_shortcode("3709200882836516320") == "DN5uoz-CS3g"

    # Reserved word must NOT match as a reel shortcode
    bad_html = '<a href="https://www.instagram.com/reel/explore">Explore</a>'
    assert _extract_canonical_from_html("https://www.instagram.com/share/abc/", bad_html) is None

    # media?id= fallback resolves cleanly
    ios_html = '<meta property="al:ios:url" content="instagram://media?id=3709200882836516320" />'
    assert (
        _extract_canonical_from_html("https://www.instagram.com/share/abc/", ios_html)
        == "https://www.instagram.com/reel/DN5uoz-CS3g/"
    )

    # Zero-recursion JSON scanner handles very large (>50KB) strings without backtracking
    big_inner = json.dumps({"padding": "x" * 60000, "video_url": "https://cdn.example.com/v.mp4"})
    payload = '{"contextJSON": ' + json.dumps(big_inner) + "}"
    extracted = _extract_json_string_field(payload, "contextJSON")
    assert extracted is not None
    assert json.loads(json.loads(extracted))["video_url"] == "https://cdn.example.com/v.mp4"


# ---------------------------------------------------------------------------
# Dynamic Quality Selector Tests
# ---------------------------------------------------------------------------
def test_build_format_summary_from_yt_dlp_dedups_sorts_and_binds_ids() -> None:
    from app.extractor import _build_format_summary_from_yt_dlp

    fake_info = {
        "duration": 100.0,
        "formats": [
            # Storyboard & DRM must be skipped
            {"format_id": "sb0", "ext": "mhtml", "protocol": "mhtml", "format_note": "storyboard"},
            {"format_id": "drm1", "ext": "mp4", "vcodec": "avc1", "width": 1920, "height": 1080, "has_drm": True},
            # Codecless sizeless HLS audio must be skipped
            {"format_id": "233", "ext": "mp4", "vcodec": "none", "acodec": None, "abr": None, "tbr": None},
            # Audio dedicated (with DRC duplicates)
            {"format_id": "139-drc", "ext": "m4a", "vcodec": "none", "acodec": "mp4a.40.5", "abr": 49.0, "format_note": "low, DRC"},
            {"format_id": "139", "ext": "m4a", "vcodec": "none", "acodec": "mp4a.40.5", "abr": 49.1, "filesize": 610_000},
            {"format_id": "251", "ext": "webm", "vcodec": "none", "acodec": "opus", "abr": 132.4, "filesize": 1_650_000},
            {"format_id": "140", "ext": "m4a", "vcodec": "none", "acodec": "mp4a.40.2", "abr": 129.0, "filesize": 1_610_000},
            # Video: portrait 720x1280, duplicate 1080p webm vs mp4/avc1, and 4K
            {"format_id": "134", "ext": "mp4", "vcodec": "avc1.4d401e", "acodec": "none", "width": 640, "height": 360, "tbr": 400},
            {"format_id": "247", "ext": "webm", "vcodec": "vp9", "acodec": "none", "width": 720, "height": 1280, "tbr": 900},
            {"format_id": "136", "ext": "mp4", "vcodec": "avc1.4d401f", "acodec": "none", "width": 720, "height": 1280, "tbr": 850},
            {"format_id": "248", "ext": "webm", "vcodec": "vp9", "acodec": "none", "width": 1920, "height": 1080, "tbr": 2500},
            {"format_id": "137", "ext": "mp4", "vcodec": "avc1.640028", "acodec": "none", "width": 1920, "height": 1080, "tbr": 2200, "filesize": 27_000_000},
            {"format_id": "313", "ext": "webm", "vcodec": "vp9", "acodec": "none", "width": 3840, "height": 2160, "tbr": 9000},
        ],
    }

    summary = _build_format_summary_from_yt_dlp(fake_info)
    assert [v.label for v in summary.video_options] == ["360p", "720p", "1080p", "4K"]
    assert "Best" not in [v.label for v in summary.video_options]
    # MP4/H.264 wins over WebM/VP9 for 720p and 1080p
    assert summary.video_options[1].id == "136"
    assert summary.video_options[1].selector == "136+bestaudio[ext=m4a]/136+bestaudio/136"
    assert summary.video_options[2].id == "137"
    assert summary.video_options[3].id == "313"

    # DRC duplicate excluded; sorted lowest -> highest by bitrate
    assert [a.id for a in summary.audio_options] == ["139", "140", "251"]
    assert [a.label for a in summary.audio_options] == ["49 kbps · M4A", "129 kbps · M4A", "132 kbps · Opus"]
    assert summary.audio_options[-1].selector == "251"


def test_parse_hls_master_and_single_stream_formats() -> None:
    import io
    from app.extractor import _build_format_summary_for_stream, _parse_hls_master

    playlist = (
        "#EXTM3U\n"
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="English",URI="en.m3u8"\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=600000,RESOLUTION=426x240,CODECS="avc1.4d4015,mp4a.40.2"\n'
        "240p.m3u8\n"
        '#EXT-X-STREAM-INF:BANDWIDTH=2600000,RESOLUTION=1280x720,CODECS="avc1.4d401f,mp4a.40.2"\n'
        "720p.m3u8\n"
        '#EXT-X-STREAM-INF:BANDWIDTH=2100000,RESOLUTION=1280x720,CODECS="avc1.4d401f,mp4a.40.2"\n'
        "720p_low.m3u8\n"
    )

    class _FakeResp(io.BytesIO):
        def __enter__(self):
            return self
        def __exit__(self, *_):
            return None

    with (
        patch("urllib.request.urlopen", return_value=_FakeResp(playlist.encode())),
        patch("app.extractor.validate_public_url", side_effect=lambda u: u),
    ):
        hls, drm = _parse_hls_master("https://cdn.example.com/hls/master.m3u8")
        assert drm is False
        assert hls is not None
        assert [v.label for v in hls.video_options] == ["240p", "720p"]
        assert hls.video_options[1].stream_url == "https://cdn.example.com/hls/720p.m3u8"
        assert hls.audio_options[0].stream_url == "https://cdn.example.com/hls/en.m3u8"

    # Single direct MP4 with probed portrait dimensions -> single 720p chip + single audio chip
    single, dur = _build_format_summary_for_stream(
        "https://cdn.example.com/reel.mp4",
        "mp4",
        probe={"duration": 18.5, "width": 720, "height": 1280, "video_codec": "h264", "has_audio": True, "audio_codec": "aac", "audio_bitrate": 128},
    )
    assert dur == 18.5
    assert [v.label for v in single.video_options] == ["720p"]
    assert [a.label for a in single.audio_options] == ["128 kbps · M4A"]

    # Video-only stream with no audio track -> zero audio chips
    muted, _ = _build_format_summary_for_stream(
        "https://cdn.example.com/muted.mp4",
        "mp4",
        probe={"duration": 5.0, "width": 640, "height": 480, "video_codec": "h264", "has_audio": False},
    )
    assert [v.label for v in muted.video_options] == ["480p"]
    assert muted.audio_options == []


def test_exact_selector_and_stream_url_ssrf_guard(client: TestClient) -> None:
    from app.extractor import _format_selector_for_yt_dlp

    assert _format_selector_for_yt_dlp("video", "720", format_selector="136+bestaudio/136") == "136+bestaudio/136"
    assert _format_selector_for_yt_dlp("audio", "", format_id="140") == "140"
    # Unsafe characters rejected cleanly
    assert _format_selector_for_yt_dlp("audio", "", format_selector="140; rm -rf /") == "bestaudio/best"

    resp = client.post(
        "/api/download",
        json={
            "url": "https://example.com/video",
            "mode": "video",
            "stream_url": "http://127.0.0.1:8000/secret.mp4",
        },
    )
    assert resp.status_code == 400
    assert resp.json()["error"] == ErrorCode.INVALID_URL.value

