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
    AudioOption,
    ErrorCode,
    FormatSummary,
    MediaError,
    MediaInfoResponse,
    MediaMode,
    VideoOption,
    VideoQuality,
)
from app.security import (
    format_bytes,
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


_SAFE_SELECTOR_RE = re.compile(r"^[A-Za-z0-9_.\-+/:=\[\]<> ,()]{1,256}$")
_SKIP_EXTS = {"mhtml", "jpg", "jpeg", "png", "webp", "gif", "vtt", "srt", "ass", "ttml"}
_HLS_RES_RE = re.compile(r"RESOLUTION=(\d+)x(\d+)", re.IGNORECASE)
_HLS_BW_RE = re.compile(r"(?:AVERAGE-)?BANDWIDTH=(\d+)", re.IGNORECASE)
_HLS_AVG_BW_RE = re.compile(r"AVERAGE-BANDWIDTH=(\d+)", re.IGNORECASE)
_HLS_CODECS_RE = re.compile(r'CODECS="([^"]+)"', re.IGNORECASE)
_HLS_URI_RE = re.compile(r'URI="([^"]+)"', re.IGNORECASE)
_HLS_NAME_RE = re.compile(r'NAME="([^"]+)"', re.IGNORECASE)


def _sanitize_selector(raw: str | None) -> str | None:
    if not raw:
        return None
    s = raw.strip()
    return s if _SAFE_SELECTOR_RE.fullmatch(s) else None


def _resolution_tier(width: int | None, height: int | None) -> int | None:
    """Canonical resolution label height for both landscape (1920x1080->1080) and portrait (720x1280->720)."""
    w = width if isinstance(width, (int, float)) and width > 0 else None
    h = height if isinstance(height, (int, float)) and height > 0 else None
    if w and h:
        return int(min(w, h))
    if h:
        return int(h)
    if w:
        return int(w)
    return None


def _resolution_label(tier: int | None, fallback_ext: str = "MP4") -> str:
    if not tier or tier <= 0:
        return fallback_ext.upper()
    if tier >= 4320:
        return "8K"
    if tier == 2160:
        return "4K"
    return f"{tier}p"


def _friendly_video_codec(vcodec: str | None) -> str | None:
    if not vcodec or vcodec.lower() == "none":
        return None
    vc = vcodec.lower()
    if vc.startswith(("avc1", "avc3", "h264")):
        return "H.264"
    if vc.startswith(("hev1", "hvc1", "hevc", "h265")):
        return "HEVC"
    if vc.startswith(("vp09", "vp9")):
        return "VP9"
    if vc.startswith("vp8"):
        return "VP8"
    if vc.startswith(("av01", "av1")):
        return "AV1"
    return vcodec.split(".")[0].upper()[:8]


def _friendly_audio_format(ext: str | None, acodec: str | None) -> tuple[str, str]:
    e = (ext or "").lower().strip()
    ac = (acodec or "").lower().strip()
    if ac.startswith("opus"):
        return "opus", "Opus"
    if ac.startswith(("mp4a", "aac")) or e in {"m4a", "aac"}:
        return "m4a", "M4A"
    if ac.startswith(("mp3", "mp4a.40.34")) or e == "mp3":
        return "mp3", "MP3"
    if ac.startswith("flac") or e == "flac":
        return "flac", "FLAC"
    if ac.startswith("vorbis") or e == "ogg":
        return "ogg", "OGG"
    if e == "wav" or ac.startswith("pcm"):
        return "wav", "WAV"
    if e == "webm":
        return ("opus", "Opus") if "opus" in ac else ("webm", "WebM")
    if e in {"mp4", "mkv", "mov", "ts"}:
        return "m4a", "M4A"
    clean_ext = e or "m4a"
    return clean_ext, clean_ext.upper()


def _estimate_size(fmt: dict[str, Any], duration: float | None) -> int | None:
    raw = fmt.get("filesize") or fmt.get("filesize_approx")
    if isinstance(raw, (int, float)) and raw > 0:
        return int(raw)
    tbr = fmt.get("tbr") or fmt.get("abr")
    if isinstance(tbr, (int, float)) and tbr > 0 and duration and duration > 0:
        return int(tbr * 1000.0 / 8.0 * duration)
    return None


def _build_format_summary_from_yt_dlp(info: dict[str, Any]) -> FormatSummary:
    """Parse real unique video resolutions and audio formats/bitrates from yt-dlp metadata."""
    duration = info.get("duration")
    dur_val = float(duration) if isinstance(duration, (int, float)) and duration > 0 else None
    raw_formats = info.get("formats") or []
    if not raw_formats:
        raw_formats = [info]

    # Collect non-DRC IDs so we can skip duplicate "-drc" audio variants when clean originals exist
    all_ids = {str(f.get("format_id") or "") for f in raw_formats if isinstance(f, dict)}

    video_by_tier: dict[int, tuple[tuple[int, int, int, int, float, int], VideoOption]] = {}
    dimensionless_video: tuple[tuple[int, int, int, float, int], VideoOption] | None = None
    audio_dedicated: dict[tuple[str, int], tuple[tuple[int, int, int, float], AudioOption]] = {}
    audio_muxed: dict[tuple[str, int], tuple[tuple[int, int, int, float], AudioOption]] = {}

    for f in raw_formats:
        if not isinstance(f, dict):
            continue
        if f.get("has_drm") is True:
            continue
        ext = str(f.get("ext") or "").lower().strip()
        protocol = str(f.get("protocol") or "").lower()
        note = str(f.get("format_note") or "").lower()
        if ext in _SKIP_EXTS or protocol == "mhtml" or "storyboard" in note:
            continue

        fid = str(f.get("format_id") or "").strip()
        vcodec = f.get("vcodec")
        acodec = f.get("acodec")
        vcodec_str = str(vcodec).lower() if vcodec is not None else ""
        acodec_str = str(acodec).lower() if acodec is not None else ""
        has_video = (vcodec is not None and vcodec_str != "none") or (
            vcodec is None and bool(f.get("height") or f.get("width")) and ext not in {"m4a", "mp3", "opus", "ogg", "flac", "wav", "aac"}
        )
        has_audio = acodec is not None and acodec_str != "none"
        width = int(f["width"]) if isinstance(f.get("width"), (int, float)) and f["width"] > 0 else None
        height = int(f["height"]) if isinstance(f.get("height"), (int, float)) and f["height"] > 0 else None
        fps_raw = f.get("fps")
        fps = int(round(fps_raw)) if isinstance(fps_raw, (int, float)) and fps_raw > 0 else None
        tbr = float(f["tbr"]) if isinstance(f.get("tbr"), (int, float)) and f["tbr"] > 0 else 0.0
        abr_raw = f.get("abr")
        abr = float(abr_raw) if isinstance(abr_raw, (int, float)) and abr_raw > 0 else (tbr if not has_video and tbr > 0 else 0.0)
        size_est = _estimate_size(f, dur_val)
        is_hls = "m3u8" in protocol
        has_real_size = 1 if (f.get("filesize") or f.get("filesize_approx")) else 0

        # Video candidate
        if has_video:
            tier = _resolution_tier(width, height)
            v_codec_label = _friendly_video_codec(vcodec_str)
            is_mp4 = 1 if ext == "mp4" else 0
            is_h264 = 1 if v_codec_label == "H.264" else 0
            not_sizeless_hls = 0 if (is_hls and not has_real_size) else 1
            rank = (is_mp4, is_h264, not_sizeless_hls, fps or 0, tbr, size_est or 0)

            selector = (
                fid
                if (fid and has_audio)
                else (f"{fid}+bestaudio[ext=m4a]/{fid}+bestaudio/{fid}" if fid else None)
            )
            fallback_sel = None
            if tier:
                fallback_sel = (
                    f"bestvideo[height={tier}]+bestaudio/"
                    f"bestvideo[width={tier}][height>={tier}]+bestaudio/"
                    f"best[height={tier}]/best[width={tier}][height>={tier}]"
                )

            details: list[str] = []
            if width and height:
                details.append(f"{width}×{height}")
            details.append("MP4" if ext == "mp4" else (ext.upper() or "MP4"))
            if v_codec_label:
                details.append(v_codec_label)
            if fps and fps >= 50:
                details.append(f"{fps}fps")
            if size_est:
                details.append(f"~{format_bytes(size_est)}")

            opt = VideoOption(
                id=fid or f"v-{tier or 'src'}",
                label=_resolution_label(tier, ext or "mp4"),
                height=tier,
                width=width,
                actual_height=height,
                fps=fps,
                ext="mp4",
                codec=v_codec_label,
                has_audio=has_audio,
                selector=selector,
                fallback_selector=fallback_sel,
                filesize=size_est,
                detail=" · ".join(details),
            )
            if tier:
                existing = video_by_tier.get(tier)
                if not existing or rank > existing[0]:
                    video_by_tier[tier] = (rank, opt)
            else:
                d_rank = (is_mp4, is_h264, not_sizeless_hls, tbr, size_est or 0)
                if not dimensionless_video or d_rank > dimensionless_video[0]:
                    dimensionless_video = (d_rank, opt)

        # Audio candidate
        is_audio_only = not has_video and not (acodec is None and abr <= 0 and ext == "mp4")
        if is_audio_only or (has_video and has_audio):
            if is_audio_only and fid.endswith("-drc") and fid[:-4] in all_ids:
                continue
            is_drc = 1 if (fid.endswith("-drc") or "drc" in note) else 0
            target_ext, codec_label = _friendly_audio_format(ext, acodec_str)
            bitrate_kbps = int(round(abr)) if abr > 0 else None
            # For muxed streams with only tbr (video+audio combined), never misreport total bitrate as audio bitrate
            if not is_audio_only and not (isinstance(abr_raw, (int, float)) and abr_raw > 0):
                bitrate_kbps = None
            key = (target_ext, bitrate_kbps or 0)
            a_rank = (1 - is_drc, has_real_size, 0 if (is_hls and not has_real_size) else 1, abr)

            details = [codec_label]
            if bitrate_kbps:
                details.append(f"{bitrate_kbps} kbps")
            if size_est and is_audio_only:
                details.append(f"~{format_bytes(size_est)}")
            elif not is_audio_only:
                details.append("From video")

            a_opt = AudioOption(
                id=fid or f"a-{target_ext}-{bitrate_kbps or 0}",
                label=f"{bitrate_kbps} kbps · {codec_label}" if bitrate_kbps else codec_label,
                bitrate=bitrate_kbps,
                ext=target_ext,
                codec=codec_label,
                selector=fid or None,
                fallback_selector=f"bestaudio[ext={target_ext}]/bestaudio",
                filesize=size_est if is_audio_only else None,
                is_muxed=not is_audio_only,
                detail=" · ".join(details),
            )
            bucket = audio_dedicated if is_audio_only else audio_muxed
            prev = bucket.get(key)
            if not prev or a_rank > prev[0]:
                bucket[key] = (a_rank, a_opt)

    video_options = [item[1] for _, item in sorted(video_by_tier.items(), key=lambda kv: kv[0])]
    if not video_options and dimensionless_video:
        video_options = [dimensionless_video[1]]

    chosen_audio = audio_dedicated if audio_dedicated else audio_muxed
    audio_options = [
        item[1]
        for _, item in sorted(
            chosen_audio.items(),
            key=lambda kv: (kv[1][1].bitrate or 0, kv[1][1].codec, kv[1][1].id),
        )
    ]

    return FormatSummary(
        video_options=video_options,
        audio_options=audio_options,
        video_qualities=[str(v.height) if v.height else v.label for v in video_options],
        audio_formats=list(dict.fromkeys(a.ext for a in audio_options)),
        audio_bitrates=list(dict.fromkeys(str(a.bitrate) for a in audio_options if a.bitrate)),
    )


def _probe_media_ffprobe(url: str, headers: dict[str, str] | None = None) -> dict[str, Any]:
    """Quickly probe duration, video dimensions, codecs, and audio bitrate using ffprobe."""
    if not settings.ffprobe_path:
        return {}

    cmd = [
        settings.ffprobe_path,
        "-v",
        "error",
        "-show_entries",
        "format=duration,size,bit_rate:stream=codec_type,codec_name,width,height,bit_rate,r_frame_rate",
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
            return {}
        import json

        data = json.loads(proc.stdout)
        fmt = data.get("format") or {}
        dur_raw = fmt.get("duration")
        size_raw = fmt.get("size")
        out: dict[str, Any] = {
            "duration": float(dur_raw) if dur_raw is not None else None,
            "filesize": int(size_raw) if str(size_raw or "").isdigit() else None,
            "width": None,
            "height": None,
            "video_codec": None,
            "fps": None,
            "has_audio": False,
            "audio_codec": None,
            "audio_bitrate": None,
        }
        for stream in data.get("streams") or []:
            ctype = stream.get("codec_type")
            if ctype == "video" and not out["video_codec"]:
                out["video_codec"] = stream.get("codec_name")
                w = stream.get("width")
                h = stream.get("height")
                out["width"] = int(w) if isinstance(w, int) and w > 0 else None
                out["height"] = int(h) if isinstance(h, int) and h > 0 else None
                fps_s = str(stream.get("r_frame_rate") or "")
                if "/" in fps_s:
                    num, den = fps_s.split("/", 1)
                    try:
                        if float(den) > 0:
                            out["fps"] = int(round(float(num) / float(den)))
                    except ValueError:
                        pass
            elif ctype == "audio" and not out["has_audio"]:
                out["has_audio"] = True
                out["audio_codec"] = stream.get("codec_name")
                br = stream.get("bit_rate")
                if br and str(br).isdigit() and int(br) > 0:
                    out["audio_bitrate"] = int(round(int(br) / 1000.0))
        return out
    except Exception:
        return {}


def _probe_duration_ffprobe(url: str, headers: dict[str, str] | None = None) -> tuple[float | None, int | None]:
    """Compatibility wrapper returning (duration, max_height)."""
    meta = _probe_media_ffprobe(url, headers)
    return meta.get("duration"), meta.get("height")


def _parse_hls_master(url: str, headers: dict[str, str] | None = None) -> tuple[FormatSummary | None, bool]:
    """Fetch and parse an HLS master playlist into real variant VideoOptions and AudioOptions."""
    import urllib.request as _urllib_req

    req_headers = {"Accept": "*/*"}
    if headers:
        req_headers.update(headers)
    req = _urllib_req.Request(url, headers=req_headers)
    try:
        with _urllib_req.urlopen(req, timeout=10) as resp:
            text = resp.read(262_144).decode("utf-8", errors="ignore")
    except Exception:
        return None, False

    lower = text.lower()
    if any(h in lower for h in _DRM_HLS_HINTS):
        return None, True
    if "#ext-x-stream-inf" not in lower:
        return None, False

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    variants_by_tier: dict[int, tuple[int, VideoOption]] = {}
    audio_options_map: dict[tuple[str, int], AudioOption] = {}
    lowest_variant: tuple[int, str] | None = None

    for i, line in enumerate(lines):
        if line.upper().startswith("#EXT-X-MEDIA:") and "TYPE=AUDIO" in line.upper():
            uri_m = _HLS_URI_RE.search(line)
            if not uri_m:
                continue
            try:
                audio_uri = validate_public_url(urllib.parse.urljoin(url, uri_m.group(1)))
            except MediaError:
                continue
            name_m = _HLS_NAME_RE.search(line)
            name = name_m.group(1).strip() if name_m else "Audio"
            opt_id = f"hls-a-{len(audio_options_map) + 1}"
            key = ("m4a", len(audio_options_map))
            audio_options_map[key] = AudioOption(
                id=opt_id,
                label=f"{name} · M4A" if name.lower() not in {"audio", "default"} else "M4A",
                ext="m4a",
                codec="M4A",
                stream_url=audio_uri,
                is_muxed=False,
                detail="HLS audio track",
            )
            continue

        if not line.upper().startswith("#EXT-X-STREAM-INF:"):
            continue
        if i + 1 >= len(lines):
            continue
        next_line = lines[i + 1]
        if next_line.startswith("#"):
            continue
        try:
            variant_url = validate_public_url(urllib.parse.urljoin(url, next_line))
        except MediaError:
            continue

        res_m = _HLS_RES_RE.search(line)
        width = int(res_m.group(1)) if res_m else None
        height = int(res_m.group(2)) if res_m else None
        tier = _resolution_tier(width, height)
        bw_m = _HLS_AVG_BW_RE.search(line) or _HLS_BW_RE.search(line)
        bw = int(bw_m.group(1)) if bw_m else 0
        if lowest_variant is None or (bw > 0 and bw < lowest_variant[0]):
            lowest_variant = (bw, variant_url)

        codec_m = _HLS_CODECS_RE.search(line)
        v_codec = _friendly_video_codec(codec_m.group(1).split(",")[0]) if codec_m else None
        if tier is None:
            continue
        detail_parts = []
        if width and height:
            detail_parts.append(f"{width}×{height}")
        detail_parts.append("HLS · MP4")
        if v_codec:
            detail_parts.append(v_codec)
        if bw > 0:
            detail_parts.append(f"{round(bw / 1000)} kbps")

        v_opt = VideoOption(
            id=f"hls-{tier}",
            label=_resolution_label(tier, "mp4"),
            height=tier,
            width=width,
            actual_height=height,
            ext="mp4",
            codec=v_codec,
            has_audio=True,
            stream_url=variant_url,
            detail=" · ".join(detail_parts),
        )
        prev = variants_by_tier.get(tier)
        if not prev or bw > prev[0]:
            variants_by_tier[tier] = (bw, v_opt)

    if not variants_by_tier:
        return None, False

    video_options = [item[1] for _, item in sorted(variants_by_tier.items(), key=lambda kv: kv[0])]
    audio_options = list(audio_options_map.values())
    if not audio_options and lowest_variant:
        audio_options.append(
            AudioOption(
                id="hls-audio-m4a",
                label="M4A",
                ext="m4a",
                codec="M4A",
                stream_url=lowest_variant[1],
                is_muxed=True,
                detail="M4A · Audio from HLS stream",
            )
        )

    return (
        FormatSummary(
            video_options=video_options,
            audio_options=audio_options,
            video_qualities=[str(v.height) for v in video_options if v.height],
            audio_formats=list(dict.fromkeys(a.ext for a in audio_options)),
            audio_bitrates=list(dict.fromkeys(str(a.bitrate) for a in audio_options if a.bitrate)),
        ),
        False,
    )


def _build_format_summary_for_stream(
    stream_url: str,
    stream_type: str,
    headers: dict[str, str] | None = None,
    probe: dict[str, Any] | None = None,
) -> tuple[FormatSummary, float | None]:
    """Build exact FormatSummary for a direct MP4, HLS playlist, or Instagram embed stream."""
    if stream_type == "hls":
        parsed, has_drm = _parse_hls_master(stream_url, headers)
        if has_drm:
            raise MediaError(
                ErrorCode.DRM_PROTECTED,
                "This stream uses DRM protection and cannot be downloaded.",
                status_code=422,
            )
        if parsed and parsed.video_options:
            dur = probe.get("duration") if probe else None
            return parsed, dur

    meta = probe if probe is not None else _probe_media_ffprobe(stream_url, headers)
    width = meta.get("width")
    height = meta.get("height")
    tier = _resolution_tier(width, height)
    v_codec = _friendly_video_codec(meta.get("video_codec"))
    fps = meta.get("fps")
    size_bytes = meta.get("filesize")

    v_details = []
    if width and height:
        v_details.append(f"{width}×{height}")
    v_details.append("MP4")
    if v_codec:
        v_details.append(v_codec)
    if fps and fps >= 50:
        v_details.append(f"{fps}fps")
    if size_bytes:
        v_details.append(f"~{format_bytes(size_bytes)}")

    video_options = [
        VideoOption(
            id=f"direct-{tier}" if tier else "direct-mp4",
            label=_resolution_label(tier, "mp4"),
            height=tier,
            width=width,
            actual_height=height,
            fps=fps,
            ext="mp4",
            codec=v_codec,
            has_audio=bool(meta.get("has_audio", True)),
            stream_url=stream_url,
            filesize=size_bytes,
            detail=" · ".join(v_details),
        )
    ]

    audio_options: list[AudioOption] = []
    # Include audio chip unless ffprobe explicitly inspected streams and confirmed no audio track
    has_audio = meta.get("has_audio") if meta.get("video_codec") else True
    if has_audio:
        a_ext, a_codec = _friendly_audio_format("m4a", meta.get("audio_codec"))
        a_br = meta.get("audio_bitrate")
        a_details = [a_codec]
        if a_br:
            a_details.append(f"{a_br} kbps")
        a_details.append("From video")
        audio_options.append(
            AudioOption(
                id=f"direct-a-{a_ext}-{a_br or 0}",
                label=f"{a_br} kbps · {a_codec}" if a_br else a_codec,
                bitrate=a_br,
                ext=a_ext,
                codec=a_codec,
                stream_url=stream_url,
                is_muxed=True,
                detail=" · ".join(a_details),
            )
        )

    return (
        FormatSummary(
            video_options=video_options,
            audio_options=audio_options,
            video_qualities=[str(tier)] if tier else ["mp4"],
            audio_formats=list(dict.fromkeys(a.ext for a in audio_options)),
            audio_bitrates=list(dict.fromkeys(str(a.bitrate) for a in audio_options if a.bitrate)),
        ),
        meta.get("duration"),
    )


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
    formats_summary = _build_format_summary_from_yt_dlp(info)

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
        formats=formats_summary,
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
            ig_formats, probed_dur = _build_format_summary_for_stream(
                ig_stream.url,
                "mp4",
                ig_stream.headers,
            )
            dur = ig_stream.duration or probed_dur
            return MediaInfoResponse(
                url=resolved_url,
                title=ig_stream.title,
                thumbnail=ig_stream.thumbnail,
                duration=dur,
                duration_text=format_duration(dur),
                platform="Instagram",
                extractor="yt-dlp",
                stream_type="mp4",
                stream_url=ig_stream.url,
                formats=ig_formats,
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
    sniffed_formats, probed_dur = _build_format_summary_for_stream(
        sniffed.url,
        sniffed.stream_type,
        sniffed.headers,
    )
    dur = sniffed.duration or probed_dur
    return MediaInfoResponse(
        url=resolved_url,
        title=sniffed.title,
        thumbnail=sniffed.thumbnail,
        duration=dur,
        duration_text=format_duration(dur),
        platform=sniffed.platform,
        extractor="playwright",
        stream_type=sniffed.stream_type,
        stream_url=sniffed.url,
        formats=sniffed_formats,
    )


def _format_selector_for_yt_dlp(
    mode: MediaMode,
    quality: VideoQuality,
    *,
    format_id: str | None = None,
    format_selector: str | None = None,
) -> str:
    safe_sel = _sanitize_selector(format_selector)
    if safe_sel:
        return safe_sel
    safe_fid = _sanitize_selector(format_id)
    if safe_fid:
        return safe_fid if mode == "audio" else f"{safe_fid}+bestaudio[ext=m4a]/{safe_fid}+bestaudio/{safe_fid}"
    if mode == "audio":
        return "bestaudio/best"
    if quality and quality.isdigit():
        h = int(quality)
        max_long = int(round(h * 16 / 9)) + 16
        return (
            f"bestvideo[height={h}][ext=mp4]+bestaudio[ext=m4a]/"
            f"bestvideo[width={h}][height<={max_long}][ext=mp4]+bestaudio[ext=m4a]/"
            f"bestvideo[height={h}]+bestaudio/"
            f"bestvideo[width={h}][height<={max_long}]+bestaudio/"
            f"best[height={h}][ext=mp4]/best[height={h}]/"
            f"best[width={h}][height<={max_long}]/"
            f"bestvideo[height<={h}]+bestaudio/best[height<={h}]/best"
        )
    return "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best[ext=mp4]/best"


def _format_label(
    mode: MediaMode,
    quality: VideoQuality,
    audio_format: AudioFormat,
    bitrate: AudioBitrate,
    *,
    requested_label: str | None = None,
) -> str:
    if requested_label and requested_label.strip():
        clean = requested_label.strip()[:48]
        return clean if ("MP4" in clean.upper() or mode == "audio") else f"MP4 · {clean}"
    if mode == "audio":
        fmt = (audio_format or "M4A").upper()
        return f"{bitrate} kbps · {fmt}" if bitrate and bitrate.isdigit() else fmt
    if quality and quality.isdigit():
        h = int(quality)
        if h >= 4320:
            return "MP4 · 8K"
        if h == 2160:
            return "MP4 · 4K"
        return f"MP4 · {h}p"
    return "MP4"


def _download_with_yt_dlp(
    url: str,
    job_dir: Path,
    mode: MediaMode,
    quality: VideoQuality,
    audio_format: AudioFormat,
    bitrate: AudioBitrate,
    on_progress: ProgressCallback,
    *,
    format_id: str | None = None,
    format_selector: str | None = None,
    fallback_selector: str | None = None,
    requested_format_label: str | None = None,
    is_muxed_audio: bool = False,
) -> DownloadArtifact:
    """Download and merge/extract via yt-dlp + FFmpeg."""
    if not settings.ffmpeg_path:
        raise MediaError(
            ErrorCode.MISSING_DEPENDENCY,
            "FFmpeg is not installed on this server.",
            status_code=500,
        )

    out_tmpl = str(job_dir / "source.%(ext)s")
    clean_audio_ext = (audio_format or "m4a").lower().strip().lstrip(".")
    if clean_audio_ext not in {"m4a", "mp3", "opus", "ogg", "flac", "wav", "aac", "webm"}:
        clean_audio_ext = "m4a"
    target_ext = clean_audio_ext if mode == "audio" else "mp4"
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

    primary_selector = _format_selector_for_yt_dlp(
        mode,
        quality,
        format_id=format_id,
        format_selector=format_selector,
    )
    safe_fallback = _sanitize_selector(fallback_selector)
    selectors_to_try = [primary_selector]
    if safe_fallback and safe_fallback != primary_selector:
        selectors_to_try.append(safe_fallback)

    info: dict[str, Any] | None = None
    last_exc: Exception | None = None
    on_progress(4.0, "Extracting media info...", None, None)

    for idx, sel in enumerate(selectors_to_try):
        opts = _build_ydl_base_opts()
        opts.update(
            {
                "format": sel,
                "outtmpl": out_tmpl,
                "progress_hooks": [_hook],
                "max_filesize": settings.max_file_size_bytes,
                "restrictfilenames": False,
            }
        )
        if mode == "video":
            opts["merge_output_format"] = "mp4"
        elif is_muxed_audio or clean_audio_ext in {"opus", "mp3"}:
            # Extract/remux cleanly when audio comes from a muxed video or opus-in-webm container
            pp: dict[str, Any] = {
                "key": "FFmpegExtractAudio",
                "preferredcodec": clean_audio_ext,
            }
            if is_muxed_audio and bitrate and bitrate.isdigit():
                pp["preferredquality"] = bitrate
            opts["postprocessors"] = [pp]

        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
            last_exc = None
            break
        except (DownloadError, ExtractorError) as exc:
            last_exc = exc
            # Only fall back if the exact format_id disappeared (e.g. rotated tokens)
            if idx + 1 < len(selectors_to_try) and "format" in str(exc).lower():
                continue
            raise classify_yt_dlp_error(exc) from exc

    if last_exc is not None:
        raise classify_yt_dlp_error(last_exc) from last_exc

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
        format_label=_format_label(
            mode,
            quality,
            clean_audio_ext,
            bitrate,
            requested_label=requested_format_label,
        ),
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
    *,
    requested_format_label: str | None = None,
    exact_variant: bool = False,
) -> DownloadArtifact:
    """Step 3: Hand sniffed .mp4 / .m3u8 / .mpd (or selected HLS variant) directly to FFmpeg."""
    if not settings.ffmpeg_path:
        raise MediaError(
            ErrorCode.MISSING_DEPENDENCY,
            "FFmpeg is not installed on this server.",
            status_code=500,
        )

    clean_audio_ext = (audio_format or "m4a").lower().strip().lstrip(".")
    if clean_audio_ext not in {"m4a", "mp3", "opus", "ogg", "flac", "wav", "aac", "webm"}:
        clean_audio_ext = "m4a"
    ext = clean_audio_ext if mode == "audio" else "mp4"
    output_path = job_dir / f"output.{ext}"

    probe = _probe_media_ffprobe(sniffed.url, sniffed.headers)
    duration = probe.get("duration") if probe.get("duration") is not None else sniffed.duration
    source_height = probe.get("height")
    source_audio_codec = str(probe.get("audio_codec") or "").lower()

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
        if clean_audio_ext == "m4a" and source_audio_codec in {"aac", "alac"}:
            cmd.extend(["-c:a", "copy", "-movflags", "+faststart"])
        elif clean_audio_ext == "mp3":
            br = f"{bitrate}k" if bitrate and bitrate.isdigit() else "192k"
            cmd.extend(["-c:a", "libmp3lame", "-b:a", br])
        elif clean_audio_ext == "opus":
            br = f"{bitrate}k" if bitrate and bitrate.isdigit() else "128k"
            cmd.extend(["-c:a", "libopus", "-b:a", br])
        else:
            br = f"{bitrate}k" if bitrate and bitrate.isdigit() else "160k"
            cmd.extend(["-c:a", "aac", "-b:a", br, "-movflags", "+faststart"])
    else:
        target_height = int(quality) if (not exact_variant and quality and quality.isdigit()) else None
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
        format_label=_format_label(
            mode,
            quality,
            clean_audio_ext,
            bitrate,
            requested_label=requested_format_label,
        ),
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
    *,
    format_id: str | None = None,
    format_selector: str | None = None,
    fallback_selector: str | None = None,
    requested_format_label: str | None = None,
    stream_url: str | None = None,
    title_hint: str | None = None,
    is_muxed_audio: bool = False,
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

    # Direct exact stream URL path (e.g., selected HLS variant playlist or probed direct MP4)
    if stream_url:
        safe_stream = validate_public_url(stream_url)
        st_type = "hls" if ".m3u8" in safe_stream.lower() else ("dash" if ".mpd" in safe_stream.lower() else "mp4")
        direct_stream = SniffedStream(
            url=safe_stream,
            stream_type=st_type,
            score=130,
            title=(title_hint or "").strip() or f"Media from {_friendly_platform(None, resolved_url)}",
            platform=_friendly_platform(None, resolved_url),
            headers={"User-Agent": _IG_EMBED_UA} if _is_instagram_url(resolved_url) else {},
        )
        return _download_stream_with_ffmpeg(
            direct_stream,
            job_dir,
            mode,
            quality,
            audio_format,
            bitrate,
            on_progress,
            requested_format_label=requested_format_label,
            exact_variant=True,
        )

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
            format_id=format_id,
            format_selector=format_selector,
            fallback_selector=fallback_selector,
            requested_format_label=requested_format_label,
            is_muxed_audio=is_muxed_audio,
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
                requested_format_label=requested_format_label,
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
        requested_format_label=requested_format_label,
    )
