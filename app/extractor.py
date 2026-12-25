"""3-step media extraction & FFmpeg merge pipeline for Klip.

Pipeline order:
1. Primary  : yt-dlp (with yt-dlp-ejs JS runtime + local yt_dlp_plugins/extractor/ support)
2. Fallback : Playwright headless Chromium stream sniffer (.mp4 / .m3u8 / .mpd, non-DRM only)
3. Merge    : FFmpeg muxing/transcoding to MP4 or audio extraction to MP3/M4A
"""

from __future__ import annotations

import logging
import re
import subprocess
import sys
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import yt_dlp
from yt_dlp.utils import DownloadError, ExtractorError

from app.config import settings
from app.models import (
    AudioBitrate,
    AudioFormat,
    ErrorCode,
    MediaError,
    MediaInfoResponse,
    MediaMode,
    VideoQuality,
)
from app.security import (
    format_duration,
    resolve_public_redirects,
    sanitize_filename,
    validate_public_url,
)

logger = logging.getLogger("klip.extractor")


class _SilentLogger:
    """Suppress noisy yt-dlp stdout/stderr error spam while exceptions carry details."""

    def debug(self, msg: str) -> None:
        return None

    def warning(self, msg: str) -> None:
        return None

    def error(self, msg: str) -> None:
        return None


ProgressCallback = Callable[[float, str, str | None, str | None], None]
# callback(percent 0..100, phase_label, speed_text, eta_text)

# Patterns to classify yt-dlp errors into friendly messages
_DRM_PATTERNS = re.compile(
    r"(drm|widevine|playready|fairplay|encrypted|protected|this video is protected|"
    r"cenc|content\s*protection|sample-aes)",
    re.IGNORECASE,
)
_PRIVATE_PATTERNS = re.compile(
    r"(private video|sign in|login required|log in|members[- ]only|requires authentication|"
    r"account is private|cookies|confirm your age|age[- ]restricted|forbidden|403|"
    r"unauthorized|401|subscribers[- ]only|paywall|purchase|rent|rate[- ]?limit|"
    r"empty media response|requested content is not available|challenge_required|"
    r"checkpoint|too many requests|429)",
    re.IGNORECASE,
)
_NO_VIDEO_PATTERNS = re.compile(
    r"(there'?s no video in this post|no video could be found|not a video|"
    r"this post does not contain any video|only images|image post)",
    re.IGNORECASE,
)
_NOT_FOUND_PATTERNS = re.compile(
    r"(video unavailable|has been removed|deleted|not found|404|does not exist|"
    r"no longer available|account.*terminated|suspended|removed by|page isn'?t available)",
    re.IGNORECASE,
)
_GEO_PATTERNS = re.compile(
    r"(not available in your country|geo[- ]?restrict|blocked in your country|"
    r"not made this video available in your country)",
    re.IGNORECASE,
)
_UNSUPPORTED_PATTERNS = re.compile(
    r"(unsupported url|no suitable extractor|could not find.*format|no video formats found|"
    r"unable to extract|failed to parse json|expecting value)",
    re.IGNORECASE,
)
_TIMEOUT_PATTERNS = re.compile(r"(timed out|timeout|deadline exceeded)", re.IGNORECASE)
_NETWORK_PATTERNS = re.compile(
    r"(connection reset|connection refused|temporary failure|ssl|urlopen error|"
    r"network is unreachable|bad gateway|502|503|504)",
    re.IGNORECASE,
)
_LOGIN_REDIRECT_RE = re.compile(r"(/accounts/login|/login/?(?:\?|$)|/challenge/)", re.IGNORECASE)

# Sniffer helpers
_STREAM_EXT_RE = re.compile(r"\.(mp4|m3u8|mpd)(?:$|\?|#)", re.IGNORECASE)
_AD_DOMAIN_HINTS = (
    "doubleclick.net",
    "googlesyndication.com",
    "googleadservices.com",
    "adnxs.com",
    "amazon-adsystem.com",
    "taboola.com",
    "outbrain.com",
    "moatads.com",
    "scorecardresearch.com",
)
_DRM_LICENSE_HINTS = (
    "widevine",
    "playready",
    "fairplay",
    "streamingkeydelivery",
    "/drm/",
    "license-server",
    "getlicense",
    "acquirelicense",
)
_DRM_MPD_HINTS = (
    "edef8ba9-79d6-4ace-a3c8-27dcd51d21ed",  # Widevine
    "9a04f079-9840-4286-ab92-e65be0885f95",  # PlayReady
    "94ce86fb-07ff-4f43-adb8-93d2fa968ca2",  # FairPlay
    "urn:mpeg:dash:mp4protection:2011",
    "cenc:default_kid",
)
_DRM_HLS_HINTS = (
    "method=sample-aes",
    "com.apple.streamingkeydelivery",
    "edef8ba9-79d6-4ace-a3c8-27dcd51d21ed",
    "9a04f079-9840-4286-ab92-e65be0885f95",
    "widevine",
    "playready",
    "fairplay",
)


@dataclass
class SniffedStream:
    """Best direct non-DRM stream discovered by the Playwright sniffer."""

    url: str
    stream_type: str  # "hls" | "mp4" | "dash"
    score: int
    title: str
    thumbnail: str | None = None
    duration: float | None = None
    platform: str = "Web Stream"
    headers: dict[str, str] = field(default_factory=dict)


@dataclass
class DownloadArtifact:
    """Result of a completed download/merge operation."""

    path: Path
    filename: str
    title: str
    format_label: str
    size_bytes: int
    extractor: str


def ensure_plugin_path() -> list[str]:
    """Ensure local yt_dlp_plugins/ is discoverable on sys.path and list plugin files."""
    plugin_root = settings.plugin_dir.resolve()
    extractor_dir = plugin_root / "extractor"
    extractor_dir.mkdir(parents=True, exist_ok=True)

    parent_str = str(plugin_root.parent)
    if parent_str not in sys.path:
        sys.path.insert(0, parent_str)

    found = sorted(
        p.name
        for p in extractor_dir.glob("*.py")
        if p.is_file() and not p.name.startswith("_")
    )
    return found


def _build_ydl_base_opts() -> dict[str, Any]:
    """Build baseline yt-dlp options with JS runtime, FFmpeg, and safe defaults."""
    ensure_plugin_path()

    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "logger": _SilentLogger(),
        "noplaylist": True,
        "socket_timeout": 25,
        "retries": 4,
        "fragment_retries": 8,
        "extractor_retries": 3,
        "file_access_retries": 3,
        "concurrent_fragment_downloads": 4,
        "nocheckcertificate": False,
        "geo_bypass": False,
        "extract_flat": False,
        "color": "no_color",
    }

    if settings.ffmpeg_path:
        opts["ffmpeg_location"] = str(Path(settings.ffmpeg_path).parent)

    # Pass detected JS runtime (Deno >= 2.3 preferred, else Node.js >= 22) for yt-dlp-ejs
    if settings.js_runtime_name and settings.js_runtime_path:
        opts["js_runtimes"] = {
            settings.js_runtime_name: {"path": settings.js_runtime_path}
        }
    elif settings.js_runtime_name:
        opts["js_runtimes"] = {settings.js_runtime_name: {}}

    return opts


def classify_yt_dlp_error(
    exc: Exception, *, default_code: ErrorCode = ErrorCode.DOWNLOAD_FAILED
) -> MediaError:
    """Map raw yt-dlp exceptions to friendly, structured MediaError objects."""
    raw = str(exc).strip()
    cleaned = re.sub(r"^ERROR:\s*", "", raw)

    if _DRM_PATTERNS.search(raw):
        return MediaError(
            ErrorCode.DRM_PROTECTED,
            "This media is DRM-protected and cannot be downloaded.",
            status_code=422,
            detail=cleaned,
        )
    if _GEO_PATTERNS.search(raw):
        return MediaError(
            ErrorCode.GEO_RESTRICTED,
            "This media is restricted in this server's region.",
            status_code=422,
            detail=cleaned,
        )
    if _NO_VIDEO_PATTERNS.search(raw):
        return MediaError(
            ErrorCode.NO_STREAM_FOUND,
            "No downloadable video or audio was found in this post.",
            status_code=422,
            detail=cleaned,
        )
    if _PRIVATE_PATTERNS.search(raw):
        return MediaError(
            ErrorCode.PRIVATE_OR_AUTH,
            "This media requires sign-in, is rate-limited by the platform, or is private.",
            status_code=422,
            detail=cleaned,
        )
    if _NOT_FOUND_PATTERNS.search(raw):
        return MediaError(
            ErrorCode.NOT_FOUND,
            "This media could not be found — it may have been deleted or the link is wrong.",
            status_code=404,
            detail=cleaned,
        )
    if _TIMEOUT_PATTERNS.search(raw):
        return MediaError(
            ErrorCode.TIMEOUT,
            "The source site took too long to respond. Please try again.",
            status_code=504,
            detail=cleaned,
        )
    if _UNSUPPORTED_PATTERNS.search(raw):
        return MediaError(
            ErrorCode.UNSUPPORTED_URL,
            "Direct extractor did not recognize this URL.",
            status_code=422,
            detail=cleaned,
        )
    if _NETWORK_PATTERNS.search(raw):
        return MediaError(
            ErrorCode.NETWORK_ERROR,
            "A network error occurred while reaching the media host.",
            status_code=502,
            detail=cleaned,
        )

    return MediaError(
        default_code,
        "Unable to process this link. Make sure it is a public, non-DRM media URL.",
        status_code=422,
        detail=cleaned[:300],
    )


def _friendly_platform(raw_extractor: str | None, url: str) -> str:
    """Turn an extractor key or URL hostname into a crisp platform badge label."""
    if raw_extractor and raw_extractor.lower() not in {"generic", "html5"}:
        name = raw_extractor.split(":")[0].replace("_", " ").strip()
        special = {
            "youtube": "YouTube",
            "vimeo": "Vimeo",
            "dailymotion": "Dailymotion",
            "twitter": "X / Twitter",
            "x": "X / Twitter",
            "tiktok": "TikTok",
            "instagram": "Instagram",
            "reddit": "Reddit",
            "twitch": "Twitch",
            "soundcloud": "SoundCloud",
            "bandcamp": "Bandcamp",
            "facebook": "Facebook",
            "streamable": "Streamable",
            "archiveorg": "Internet Archive",
            "bilibili": "Bilibili",
            "peertube": "PeerTube",
            "pornhub": "PornHub",
            "xvideos": "XVideos",
            "xnxx": "XNXX",
        }
        return special.get(name.lower(), name.title())

    host = urllib.parse.urlparse(url).hostname or "Web"
    host = re.sub(r"^www\.", "", host.lower())
    return host or "Web"


def _detect_stream_type_from_info(info: dict[str, Any]) -> str:
    """Infer concise stream badge from yt-dlp info dictionary."""
    ext = (info.get("ext") or "").lower()
    protocol = (info.get("protocol") or "").lower()
    if "m3u8" in protocol:
        return "hls"
    if "dash" in protocol or "mpd" in protocol:
        return "dash"
    if ext in {"mp4", "m4a", "mp3", "webm", "mkv"}:
        return ext
    formats = info.get("formats") or []
    if len(formats) > 1:
        return "adaptive"
    return "media"


def _check_info_drm(info: dict[str, Any]) -> bool:
    """Check yt-dlp metadata dictionary for DRM flags."""
    if info.get("has_drm") is True:
        return True
    formats = info.get("formats") or []
    if formats and all(f.get("has_drm") for f in formats):
        return True
    return False


def _probe_duration_ffprobe(url: str, headers: dict[str, str] | None = None) -> tuple[float | None, int | None]:
    """Quickly probe media duration (seconds) and max video height using ffprobe."""
    if not settings.ffprobe_path:
        return None, None

    cmd = [
        settings.ffprobe_path,
        "-v",
        "error",
        "-show_entries",
        "format=duration:stream=codec_type,height",
        "-of",
        "json",
    ]
    if headers:
        ua = headers.get("User-Agent")
        if ua:
            cmd.extend(["-user_agent", ua])
        extra = "".join(f"{k}: {v}\r\n" for k, v in headers.items() if k.lower() != "user-agent")
        if extra:
            cmd.extend(["-headers", extra])
    cmd.append(url)

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=12, check=False)
        if proc.returncode != 0 or not proc.stdout.strip():
            return None, None
        import json

        data = json.loads(proc.stdout)
        dur_raw = (data.get("format") or {}).get("duration")
        duration = float(dur_raw) if dur_raw is not None else None
        max_h: int | None = None
        for stream in data.get("streams") or []:
            if stream.get("codec_type") == "video" and stream.get("height"):
                h = int(stream["height"])
                if max_h is None or h > max_h:
                    max_h = h
        return duration, max_h
    except Exception:
        return None, None


def _extract_with_yt_dlp(url: str) -> MediaInfoResponse:
    """Step 1: Attempt metadata extraction using yt-dlp + yt-dlp-ejs + custom plugins."""
    opts = _build_ydl_base_opts()
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except (DownloadError, ExtractorError) as exc:
        raise classify_yt_dlp_error(exc, default_code=ErrorCode.FETCH_FAILED) from exc
    except Exception as exc:
        raise classify_yt_dlp_error(exc, default_code=ErrorCode.FETCH_FAILED) from exc

    if not info:
        raise MediaError(
            ErrorCode.UNSUPPORTED_URL,
            "No metadata was returned by yt-dlp.",
            status_code=422,
        )

    # Unwrap single-item playlists / redirect entries gracefully
    if "entries" in info and info["entries"]:
        first = next((e for e in info["entries"] if e), None)
        if first:
            info = first

    if _check_info_drm(info):
        raise MediaError(
            ErrorCode.DRM_PROTECTED,
            "This media is DRM-protected and cannot be downloaded.",
            status_code=422,
        )

    duration = info.get("duration")
    if isinstance(duration, (int, float)):
        duration = float(duration)
    else:
        duration = None

    title = (info.get("title") or "").strip() or "Untitled Media"
    thumbnail = info.get("thumbnail")
    if not thumbnail:
        thumbs = info.get("thumbnails") or []
        if thumbs:
            thumbnail = thumbs[-1].get("url")

    platform = _friendly_platform(info.get("extractor_key") or info.get("extractor"), url)
    stream_type = _detect_stream_type_from_info(info)

    return MediaInfoResponse(
        url=url,
        title=title,
        thumbnail=thumbnail,
        duration=duration,
        duration_text=format_duration(duration),
        platform=platform,
        extractor="yt-dlp",
        stream_type=stream_type,
        uploader=(info.get("uploader") or info.get("channel") or None),
        is_live=bool(info.get("is_live")),
    )


def _is_ad_url(url: str) -> bool:
    lower = url.lower()
    host = (urllib.parse.urlparse(lower).hostname or "").lower()
    if any(hint in host for hint in _AD_DOMAIN_HINTS):
        return True
    path = (urllib.parse.urlparse(lower).path or "").lower()
    if any(hint in path for hint in ("/preview/", "_preview.", "thumb_video", "trailer_thumb", "doubleclick")):
        return True
    return False


def _sniff_stream_with_playwright(url: str) -> SniffedStream:
    """Step 2: Open URL in headless Playwright Chromium and sniff public non-DRM streams."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise MediaError(
            ErrorCode.MISSING_DEPENDENCY,
            "Playwright fallback is not installed on this server.",
            status_code=500,
            detail=str(exc),
        ) from exc

    candidates: list[tuple[int, str, str, dict[str, str]]] = []
    seen_urls: set[str] = set()
    drm_detected = False
    page_title = ""
    og_image: str | None = None
    user_agent = (
        "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
    )

    def _consider_candidate(resp_url: str, content_type: str, body_sample: str = "", req_headers: dict[str, str] | None = None) -> None:
        nonlocal drm_detected
        if not resp_url or resp_url in seen_urls:
            return
        if not resp_url.startswith(("http://", "https://")):
            return
        if _is_ad_url(resp_url):
            return

        lower_url = resp_url.lower()
        if any(hint in lower_url for hint in _DRM_LICENSE_HINTS):
            drm_detected = True
            return

        ct = (content_type or "").lower()
        stream_type: str | None = None
        score = 0

        if "mpegurl" in ct or re.search(r"\.m3u8(?:$|\?|#)", lower_url):
            stream_type = "hls"
            score = 80
            if body_sample:
                bl = body_sample.lower()
                if any(h in bl for h in _DRM_HLS_HINTS):
                    drm_detected = True
                    return
                if "#ext-x-stream-inf" in bl:
                    score = 120  # Master playlist preferred
        elif "dash+xml" in ct or re.search(r"\.mpd(?:$|\?|#)", lower_url):
            stream_type = "dash"
            score = 75
            if body_sample:
                bl = body_sample.lower()
                if any(h in bl for h in _DRM_MPD_HINTS):
                    drm_detected = True
                    return
        elif "video/mp4" in ct or re.search(r"\.mp4(?:$|\?|#)", lower_url):
            stream_type = "mp4"
            score = 100
        elif "audio/mp4" in ct or "audio/mpeg" in ct:
            stream_type = "mp4"
            score = 60

        if not stream_type:
            return

        seen_urls.add(resp_url)
        kept_headers: dict[str, str] = {"User-Agent": user_agent}
        if req_headers:
            referer = req_headers.get("referer") or req_headers.get("Referer")
            if referer:
                kept_headers["Referer"] = referer
        candidates.append((score, stream_type, resp_url, kept_headers))

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                ],
            )
            try:
                context = browser.new_context(
                    user_agent=user_agent,
                    viewport={"width": 390, "height": 844},
                    ignore_https_errors=False,
                )
                page = context.new_page()

                def _on_response(response: Any) -> None:
                    nonlocal drm_detected
                    try:
                        r_url = response.url
                        r_lower = r_url.lower()
                        if any(hint in r_lower for hint in _DRM_LICENSE_HINTS):
                            drm_detected = True
                            return

                        headers = response.headers or {}
                        ct = headers.get("content-type", "")
                        looks_like_manifest = (
                            "mpegurl" in ct.lower()
                            or "dash+xml" in ct.lower()
                            or bool(re.search(r"\.(m3u8|mpd)(?:$|\?|#)", r_lower))
                        )
                        looks_like_media = (
                            looks_like_manifest
                            or "video/mp4" in ct.lower()
                            or "audio/mp4" in ct.lower()
                            or "audio/mpeg" in ct.lower()
                            or bool(_STREAM_EXT_RE.search(r_lower))
                        )
                        if not looks_like_media:
                            return

                        body_sample = ""
                        if looks_like_manifest and response.status < 400:
                            try:
                                body_bytes = response.body()
                                body_sample = body_bytes[:8192].decode("utf-8", errors="ignore")
                            except Exception:
                                body_sample = ""

                        _consider_candidate(
                            r_url,
                            ct,
                            body_sample=body_sample,
                            req_headers=dict(response.request.headers or {}),
                        )
                    except Exception:
                        pass

                page.on("response", _on_response)

                nav_timeout = max(8000, settings.sniffer_timeout_ms)
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=nav_timeout)
                except Exception as exc:
                    if not candidates:
                        raise MediaError(
                            ErrorCode.TIMEOUT if "timeout" in str(exc).lower() else ErrorCode.NETWORK_ERROR,
                            "Could not load the page to scan for playable streams.",
                            status_code=504 if "timeout" in str(exc).lower() else 502,
                            detail=str(exc)[:250],
                        ) from exc

                # Give dynamic players a short window to request manifests or MP4 files
                try:
                    page.wait_for_load_state("networkidle", timeout=6000)
                except Exception:
                    pass
                page.wait_for_timeout(1500)

                # Inspect DOM <video>/<source> elements as well
                try:
                    dom_meta = page.evaluate(
                        """() => {
                            const sources = [];
                            document.querySelectorAll('video, video source, audio source').forEach(el => {
                                const src = el.currentSrc || el.src || el.getAttribute('src');
                                if (src) sources.push(src);
                            });
                            const ogTitle = document.querySelector('meta[property="og:title"]')?.content || '';
                            const ogImage = document.querySelector('meta[property="og:image"]')?.content || '';
                            return {
                                title: ogTitle || document.title || '',
                                ogImage: ogImage || null,
                                sources
                            };
                        }"""
                    )
                    page_title = (dom_meta.get("title") or "").strip()
                    og_image = dom_meta.get("ogImage") or None
                    for dom_src in dom_meta.get("sources") or []:
                        abs_url = urllib.parse.urljoin(page.url, dom_src)
                        _consider_candidate(
                            abs_url,
                            "",
                            req_headers={"Referer": page.url},
                        )
                except Exception:
                    pass

                # Check SSRF on final redirected URL and detect login-wall / 404 pages
                if page.url and page.url.startswith(("http://", "https://")):
                    validate_public_url(page.url)

                if not candidates and not drm_detected:
                    try:
                        if _LOGIN_REDIRECT_RE.search(page.url or ""):
                            raise MediaError(
                                ErrorCode.PRIVATE_OR_AUTH,
                                "This link redirects to a sign-in page and cannot be downloaded without authentication.",
                                status_code=422,
                            )
                        status_text = page.title().lower()
                        if any(k in status_text for k in ("404", "not found", "page not found")):
                            raise MediaError(
                                ErrorCode.NOT_FOUND,
                                "This page returned a not-found error.",
                                status_code=404,
                            )
                    except MediaError:
                        raise
                    except Exception:
                        pass
            finally:
                browser.close()
    except MediaError:
        raise
    except Exception as exc:
        logger.warning("Playwright sniffer failed: %s", exc)
        raise MediaError(
            ErrorCode.NO_STREAM_FOUND,
            "No publicly accessible, non-DRM video or audio stream was detected on this page.",
            status_code=422,
            detail=str(exc)[:250],
        ) from exc

    if not candidates:
        if drm_detected:
            raise MediaError(
                ErrorCode.DRM_PROTECTED,
                "This page uses DRM protection, so its stream cannot be downloaded.",
                status_code=422,
            )
        raise MediaError(
            ErrorCode.NO_STREAM_FOUND,
            "No publicly accessible .mp4, .m3u8, or .mpd stream was found at this link.",
            status_code=422,
        )

    # Pick highest-ranked candidate that passes SSRF validation
    candidates.sort(key=lambda item: item[0], reverse=True)
    chosen: tuple[int, str, str, dict[str, str]] | None = None
    for cand in candidates:
        try:
            validate_public_url(cand[2])
            chosen = cand
            break
        except MediaError:
            continue

    if not chosen:
        raise MediaError(
            ErrorCode.INVALID_URL,
            "Detected stream URL was blocked for pointing to a private or unsafe address.",
            status_code=400,
        )

    score, stream_type, stream_url, headers = chosen
    duration, _ = _probe_duration_ffprobe(stream_url, headers)
    platform = _friendly_platform(None, url)
    clean_title = page_title or f"Media from {platform}"

    return SniffedStream(
        url=stream_url,
        stream_type=stream_type,
        score=score,
        title=clean_title,
        thumbnail=og_image,
        duration=duration,
        platform=platform,
        headers=headers,
    )


_IG_SHORTCODE_RE = re.compile(
    r"https?://(?:www\.)?(?:instagram\.com|instagr\.am)(?:/(?!share/)[^/?#]+)?/(?:reel|reels|p|tv)/([A-Za-z0-9_-]{5,24})",
    re.IGNORECASE,
)
_IG_RESERVED = {
    "explore", "audio", "reels", "reel", "login", "accounts", "share",
    "stories", "create", "direct", "about", "developer", "legal", "privacy",
}
_IG_EMBED_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"
)


def _extract_json_string_field(source: str, key: str) -> str | None:
    """Zero-recursion O(n) scanner for a JSON string value by key."""
    marker = f'"{key}"'
    idx = source.find(marker)
    while idx != -1:
        pos = idx + len(marker)
        while pos < len(source) and source[pos].isspace():
            pos += 1
        if pos < len(source) and source[pos] == ":":
            pos += 1
            while pos < len(source) and source[pos].isspace():
                pos += 1
            if pos < len(source) and source[pos] == '"':
                start = pos
                pos += 1
                escaped = False
                while pos < len(source):
                    c = source[pos]
                    if escaped:
                        escaped = False
                    elif c == "\\":
                        escaped = True
                    elif c == '"':
                        return source[start : pos + 1]
                    pos += 1
                return None
        idx = source.find(marker, idx + len(marker))
    return None


def _extract_instagram_shortcode(url: str) -> str | None:
    m = _IG_SHORTCODE_RE.search(url)
    if not m:
        return None
    sc = m.group(1)
    return None if sc.lower() in _IG_RESERVED else sc


def _is_instagram_url(url: str) -> bool:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return host in {"instagram.com", "instagr.am"} or host.endswith((".instagram.com", ".instagr.am"))


def _extract_instagram_embed(url: str) -> SniffedStream | None:
    """Fast public Instagram extractor via /embed/captioned/ and /embed/ pages."""
    shortcode = _extract_instagram_shortcode(url)
    if not shortcode:
        return None

    import json as _json
    import urllib.request as _urllib_req

    urls_to_try = (
        f"https://www.instagram.com/reel/{shortcode}/embed/captioned/",
        f"https://www.instagram.com/reel/{shortcode}/embed/",
        f"https://www.instagram.com/p/{shortcode}/embed/captioned/",
        f"https://www.instagram.com/p/{shortcode}/embed/",
    )
    uas = (_IG_EMBED_UA, "curl/8.5.0")

    for embed_url in urls_to_try:
        for ua in uas:
            req = _urllib_req.Request(
                embed_url,
                headers={
                    "User-Agent": ua,
                    "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
                    "Accept-Language": "en-US,en;q=0.9",
                },
            )
            try:
                with _urllib_req.urlopen(req, timeout=10) as resp:
                    body = resp.read(600_000).decode("utf-8", errors="ignore")
            except Exception as exc:
                logger.debug("Instagram embed fetch failed (%s): %s", embed_url, exc)
                continue

            raw_ctx = _extract_json_string_field(body, "contextJSON")
            if raw_ctx:
                try:
                    data = _json.loads(_json.loads(raw_ctx))
                except Exception:
                    data = None
                if isinstance(data, dict):
                    ctx = data.get("context") or {}
                    if ctx.get("copyright_blocked") is True:
                        raise MediaError(
                            ErrorCode.DRM_PROTECTED,
                            "This Instagram post is blocked due to copyright protection.",
                            status_code=422,
                        )
                    media = (data.get("gql_data") or {}).get("shortcode_media") or {}
                    video_url = media.get("video_url")
                    duration = media.get("video_duration")
                    if not video_url:
                        for edge in (media.get("edge_sidecar_to_children") or {}).get("edges") or []:
                            node = (edge or {}).get("node") or {}
                            if node.get("is_video") and node.get("video_url"):
                                video_url = node["video_url"]
                                duration = duration or node.get("video_duration")
                                break
                    if not video_url and media.get("is_video") is False:
                        raise MediaError(
                            ErrorCode.NO_STREAM_FOUND,
                            "This Instagram post is an image, not a downloadable video.",
                            status_code=422,
                        )
                    if video_url:
                        video_url = validate_public_url(str(video_url))
                        thumbnail = media.get("thumbnail_src") or media.get("display_url")
                        owner = (media.get("owner") or {}).get("username") or ""
                        caption_edges = (media.get("edge_media_to_caption") or {}).get("edges") or []
                        caption = ((caption_edges[0] or {}).get("node") or {}).get("text", "") if caption_edges else ""
                        first_line = next((ln.strip() for ln in caption.splitlines() if ln.strip()), "")
                        title = first_line[:90] if first_line else (
                            f"Instagram Reel by @{owner}" if owner else "Instagram Reel"
                        )
                        dur_val = float(duration) if isinstance(duration, (int, float)) and duration > 0 else None
                        return SniffedStream(
                            url=video_url,
                            stream_type="mp4",
                            score=130,
                            title=title,
                            thumbnail=thumbnail,
                            duration=dur_val,
                            platform="Instagram",
                            headers={"User-Agent": ua},
                        )

            raw_vid = _extract_json_string_field(body, "video_url")
            if raw_vid:
                try:
                    decoded = _json.loads(raw_vid).replace("\\/", "/").replace("\\u0026", "&")
                except Exception:
                    decoded = ""
                if decoded.startswith("http"):
                    decoded = validate_public_url(decoded)
                    return SniffedStream(
                        url=decoded,
                        stream_type="mp4",
                        score=120,
                        title="Instagram Reel",
                        thumbnail=None,
                        duration=None,
                        platform="Instagram",
                        headers={"User-Agent": ua},
                    )
    return None


def fetch_media_info(url: str) -> MediaInfoResponse:
    """Run fast Instagram embed path, yt-dlp primary, then Playwright sniffer fallback."""
    validated_url = validate_public_url(url)
    resolved_url = resolve_public_redirects(validated_url)

    if _LOGIN_REDIRECT_RE.search(resolved_url):
        raise MediaError(
            ErrorCode.PRIVATE_OR_AUTH,
            "This link redirects to a sign-in page and cannot be accessed publicly.",
            status_code=422,
        )

    # Fast path for public Instagram Reels/Posts (<1s, real caption title & duration, avoids 429s)
    if _is_instagram_url(resolved_url) and _extract_instagram_shortcode(resolved_url):
        ig_stream = _extract_instagram_embed(resolved_url)
        if ig_stream:
            return MediaInfoResponse(
                url=resolved_url,
                title=ig_stream.title,
                thumbnail=ig_stream.thumbnail,
                duration=ig_stream.duration,
                duration_text=format_duration(ig_stream.duration),
                platform="Instagram",
                extractor="yt-dlp",
                stream_type="mp4",
                stream_url=ig_stream.url,
            )

    yt_err: MediaError | None = None
    try:
        return _extract_with_yt_dlp(resolved_url)
    except MediaError as exc:
        yt_err = exc
        if exc.code in {ErrorCode.DRM_PROTECTED, ErrorCode.GEO_RESTRICTED, ErrorCode.NOT_FOUND}:
            raise

    _SNIFFER_FALLBACK_CODES = {
        ErrorCode.UNSUPPORTED_URL,
        ErrorCode.FETCH_FAILED,
        ErrorCode.DOWNLOAD_FAILED,
    }
    if yt_err and yt_err.code not in _SNIFFER_FALLBACK_CODES:
        raise yt_err

    logger.info("yt-dlp failed (%s); falling back to Playwright sniffer: %s", yt_err.code if yt_err else "unknown", resolved_url)
    try:
        sniffed = _sniff_stream_with_playwright(resolved_url)
    except MediaError:
        if yt_err and yt_err.code != ErrorCode.UNSUPPORTED_URL:
            raise yt_err
        raise
    return MediaInfoResponse(
        url=resolved_url,
        title=sniffed.title,
        thumbnail=sniffed.thumbnail,
        duration=sniffed.duration,
        duration_text=format_duration(sniffed.duration),
        platform=sniffed.platform,
        extractor="playwright",
        stream_type=sniffed.stream_type,
        stream_url=sniffed.url,
    )


def _format_selector_for_yt_dlp(mode: MediaMode, quality: VideoQuality) -> str:
    if mode == "audio":
        return "bestaudio/best"
    if quality == "best":
        return "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best[ext=mp4]/best"
    h = int(quality)
    max_long = int(round(h * 16 / 9)) + 16
    return (
        f"bestvideo[height<={h}][ext=mp4]+bestaudio[ext=m4a]/"
        f"bestvideo[width<={h}][height<={max_long}][ext=mp4]+bestaudio[ext=m4a]/"
        f"bestvideo[height<={h}]+bestaudio/"
        f"bestvideo[width<={h}][height<={max_long}]+bestaudio/"
        f"best[height<={h}][ext=mp4]/best[height<={h}]/"
        f"best[width<={h}][height<={max_long}]/"
        f"bestvideo+bestaudio/best"
    )


def _format_label(mode: MediaMode, quality: VideoQuality, audio_format: AudioFormat, bitrate: AudioBitrate) -> str:
    if mode == "audio":
        return f"{audio_format.upper()} · {bitrate}k"
    return "MP4 · Best" if quality == "best" else f"MP4 · {quality}p"


def _download_with_yt_dlp(
    url: str,
    job_dir: Path,
    mode: MediaMode,
    quality: VideoQuality,
    audio_format: AudioFormat,
    bitrate: AudioBitrate,
    on_progress: ProgressCallback,
) -> DownloadArtifact:
    """Download and merge/extract via yt-dlp + FFmpeg."""
    if not settings.ffmpeg_path:
        raise MediaError(
            ErrorCode.MISSING_DEPENDENCY,
            "FFmpeg is not installed on this server.",
            status_code=500,
        )

    out_tmpl = str(job_dir / "source.%(ext)s")
    target_ext = audio_format if mode == "audio" else "mp4"
    extracted_title = "Untitled Media"

    def _hook(d: dict[str, Any]) -> None:
        status = d.get("status")
        if status == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            downloaded = d.get("downloaded_bytes") or 0
            pct = (downloaded / total * 85.0) if total > 0 else 25.0
            speed_raw = d.get("_speed_str", "").strip() or None
            eta_raw = d.get("_eta_str", "").strip() or None
            on_progress(min(85.0, max(5.0, pct)), f"Downloading · {pct / 0.85:.0f}%" if total else "Downloading...", speed_raw, eta_raw)
        elif status == "finished":
            on_progress(88.0, "Merging with FFmpeg...", None, None)

    opts = _build_ydl_base_opts()
    opts.update(
        {
            "format": _format_selector_for_yt_dlp(mode, quality),
            "outtmpl": out_tmpl,
            "progress_hooks": [_hook],
            "max_filesize": settings.max_file_size_bytes,
            "restrictfilenames": False,
        }
    )

    if mode == "video":
        opts["merge_output_format"] = "mp4"
    else:
        opts["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": audio_format,
                "preferredquality": bitrate,
            }
        ]

    on_progress(4.0, "Extracting media info...", None, None)
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
    except (DownloadError, ExtractorError) as exc:
        raise classify_yt_dlp_error(exc) from exc

    if info and "entries" in info and info["entries"]:
        info = next((e for e in info["entries"] if e), info)

    if info:
        if _check_info_drm(info):
            raise MediaError(
                ErrorCode.DRM_PROTECTED,
                "This media is DRM-protected and cannot be downloaded.",
                status_code=422,
            )
        extracted_title = (info.get("title") or "").strip() or extracted_title

    # Locate the final output file in job_dir
    preferred_files = sorted(
        (p for p in job_dir.iterdir() if p.is_file() and p.suffix.lower() == f".{target_ext}"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if preferred_files:
        final_path = preferred_files[0]
    else:
        all_files = sorted(
            (p for p in job_dir.iterdir() if p.is_file() and not p.name.endswith((".part", ".ytdl"))),
            key=lambda p: p.stat().st_size,
            reverse=True,
        )
        if not all_files:
            raise MediaError(
                ErrorCode.DOWNLOAD_FAILED,
                "Download completed but no output file was created.",
                status_code=500,
            )
        final_path = all_files[0]

    size = final_path.stat().st_size
    if size <= 0:
        raise MediaError(
            ErrorCode.DOWNLOAD_FAILED,
            "Output file was empty. The source stream may be unavailable.",
            status_code=422,
        )
    if size > settings.max_file_size_bytes:
        raise MediaError(
            ErrorCode.FILE_TOO_LARGE,
            "This file exceeds the server's maximum allowed download size.",
            status_code=413,
        )

    filename = sanitize_filename(extracted_title, final_path.suffix.lstrip("."))
    return DownloadArtifact(
        path=final_path,
        filename=filename,
        title=extracted_title,
        format_label=_format_label(mode, quality, audio_format, bitrate),
        size_bytes=size,
        extractor="yt-dlp",
    )


def _download_stream_with_ffmpeg(
    sniffed: SniffedStream,
    job_dir: Path,
    mode: MediaMode,
    quality: VideoQuality,
    audio_format: AudioFormat,
    bitrate: AudioBitrate,
    on_progress: ProgressCallback,
) -> DownloadArtifact:
    """Step 3: Hand sniffed .mp4 / .m3u8 / .mpd stream directly to FFmpeg."""
    if not settings.ffmpeg_path:
        raise MediaError(
            ErrorCode.MISSING_DEPENDENCY,
            "FFmpeg is not installed on this server.",
            status_code=500,
        )

    ext = audio_format if mode == "audio" else "mp4"
    output_path = job_dir / f"output.{ext}"

    duration, source_height = _probe_duration_ffprobe(sniffed.url, sniffed.headers)
    if duration is None:
        duration = sniffed.duration

    cmd: list[str] = [
        settings.ffmpeg_path,
        "-nostdin",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-progress",
        "pipe:1",
        "-nostats",
    ]

    if sniffed.headers:
        ua = sniffed.headers.get("User-Agent")
        if ua:
            cmd.extend(["-user_agent", ua])
        extra_headers = "".join(
            f"{k}: {v}\r\n" for k, v in sniffed.headers.items() if k.lower() != "user-agent"
        )
        if extra_headers:
            cmd.extend(["-headers", extra_headers])

    cmd.extend(["-i", sniffed.url])

    if mode == "audio":
        cmd.append("-vn")
        if audio_format == "mp3":
            cmd.extend(["-c:a", "libmp3lame", "-b:a", f"{bitrate}k"])
        else:
            cmd.extend(["-c:a", "aac", "-b:a", f"{bitrate}k", "-movflags", "+faststart"])
    else:
        target_height = None if quality == "best" else int(quality)
        needs_scale = bool(
            target_height and (source_height is None or source_height > target_height)
        )
        if needs_scale and target_height:
            cmd.extend(
                [
                    "-vf",
                    f"scale='if(gt(iw\\,ih)\\,-2\\,min({target_height}\\,iw))':'if(gt(iw\\,ih)\\,min({target_height}\\,ih)\\,-2)'",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "23",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "160k",
                    "-movflags",
                    "+faststart",
                ]
            )
        else:
            cmd.extend(["-c", "copy"])
            if sniffed.stream_type == "hls":
                cmd.extend(["-bsf:a", "aac_adtstoasc"])
            cmd.extend(["-movflags", "+faststart"])

    cmd.append(str(output_path))
    on_progress(15.0, "Processing stream with FFmpeg...", None, None)

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.strip()
            if line.startswith("out_time_us=") and duration and duration > 0:
                try:
                    us = int(line.split("=", 1)[1])
                    pct = min(96.0, max(15.0, (us / 1_000_000.0) / duration * 80.0 + 15.0))
                    on_progress(pct, f"Processing · {(pct - 15.0) / 0.80:.0f}%", None, None)
                except ValueError:
                    pass
        _, stderr = proc.communicate(timeout=settings.download_timeout_seconds)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        raise MediaError(
            ErrorCode.TIMEOUT,
            "FFmpeg timed out while processing the stream.",
            status_code=504,
        )

    if proc.returncode != 0:
        err_text = (stderr or "").strip()
        if _DRM_PATTERNS.search(err_text):
            raise MediaError(
                ErrorCode.DRM_PROTECTED,
                "This stream appears to be encrypted or DRM-protected.",
                status_code=422,
                detail=err_text[:250],
            )
        raise MediaError(
            ErrorCode.DOWNLOAD_FAILED,
            "FFmpeg could not process this stream into the requested format.",
            status_code=422,
            detail=err_text[:250],
        )

    if not output_path.exists() or output_path.stat().st_size == 0:
        raise MediaError(
            ErrorCode.DOWNLOAD_FAILED,
            "No output file was produced from the detected stream.",
            status_code=422,
        )

    size = output_path.stat().st_size
    if size > settings.max_file_size_bytes:
        raise MediaError(
            ErrorCode.FILE_TOO_LARGE,
            "This file exceeds the server's maximum allowed download size.",
            status_code=413,
        )

    filename = sanitize_filename(sniffed.title, ext)
    return DownloadArtifact(
        path=output_path,
        filename=filename,
        title=sniffed.title,
        format_label=_format_label(mode, quality, audio_format, bitrate),
        size_bytes=size,
        extractor="playwright",
    )


def execute_download_pipeline(
    url: str,
    job_dir: Path,
    mode: MediaMode,
    quality: VideoQuality,
    audio_format: AudioFormat,
    bitrate: AudioBitrate,
    on_progress: ProgressCallback,
) -> DownloadArtifact:
    """Execute full 3-step download pipeline into an isolated job directory."""
    validated_url = validate_public_url(url)
    resolved_url = resolve_public_redirects(validated_url)
    if _LOGIN_REDIRECT_RE.search(resolved_url):
        raise MediaError(
            ErrorCode.PRIVATE_OR_AUTH,
            "This link redirects to a sign-in page and cannot be downloaded publicly.",
            status_code=422,
        )
    job_dir.mkdir(parents=True, exist_ok=True)

    # Step 1: yt-dlp primary
    yt_err: MediaError | None = None
    try:
        return _download_with_yt_dlp(
            resolved_url,
            job_dir,
            mode,
            quality,
            audio_format,
            bitrate,
            on_progress,
        )
    except MediaError as exc:
        yt_err = exc
        if exc.code in {ErrorCode.DRM_PROTECTED, ErrorCode.GEO_RESTRICTED, ErrorCode.NOT_FOUND}:
            raise

    # Step 1b: Public Instagram /embed/captioned/ fallback -> FFmpeg
    if _is_instagram_url(resolved_url):
        on_progress(10.0, "Fetching public Instagram stream...", None, None)
        ig_stream = _extract_instagram_embed(resolved_url)
        if ig_stream:
            return _download_stream_with_ffmpeg(
                ig_stream,
                job_dir,
                mode,
                quality,
                audio_format,
                bitrate,
                on_progress,
            )

    if yt_err and yt_err.code not in {
        ErrorCode.UNSUPPORTED_URL,
        ErrorCode.FETCH_FAILED,
        ErrorCode.DOWNLOAD_FAILED,
    }:
        raise yt_err

    logger.info("yt-dlp failed (%s) on download; switching to Playwright sniffer.", yt_err.code if yt_err else "unknown")

    # Step 2: Playwright stream sniffer fallback
    on_progress(8.0, "Scanning page for streams...", None, None)
    try:
        sniffed = _sniff_stream_with_playwright(resolved_url)
    except MediaError:
        if yt_err and yt_err.code != ErrorCode.UNSUPPORTED_URL:
            raise yt_err
        raise

    # Step 3: FFmpeg merge / extract
    return _download_stream_with_ffmpeg(
        sniffed,
        job_dir,
        mode,
        quality,
        audio_format,
        bitrate,
        on_progress,
    )
