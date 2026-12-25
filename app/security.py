"""URL validation (SSRF protection) and filename/header sanitization."""

from __future__ import annotations

import ipaddress
import re
import socket
import unicodedata
import urllib.error
import urllib.request
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

from app.config import settings
from app.models import ErrorCode, MediaError

_ALLOWED_SCHEMES = {"http", "https"}
_URL_EXTRACT_RE = re.compile(r"https?://[^\s<>\"'\]\)]+", re.IGNORECASE)
_FILENAME_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_MULTISPACE = re.compile(r"\s+")
_TRACKING_PARAMS = {
    "igsh",
    "igshid",
    "fbclid",
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
}
_REDIRECT_HOST_HINTS = (
    "instagram.com/share/",
    "instagr.am/",
    "facebook.com/share/",
    "fb.watch/",
    "vm.tiktok.com/",
    "vt.tiktok.com/",
    "t.co/",
    "bit.ly/",
    "tinyurl.com/",
    "youtu.be/",
    "pin.it/",
    "redd.it/",
    "x.com/i/",
)
_DEFAULT_UA = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
)


def extract_url_from_text(raw: str | None) -> str:
    """Extract the first http(s) URL from a pasted string or share caption."""
    text = (raw or "").strip()
    if not text:
        return ""
    match = _URL_EXTRACT_RE.search(text)
    if match:
        return match.group(0).rstrip(".,;!?")
    return text


def strip_tracking_params(url: str) -> str:
    """Remove harmless share/analytics query parameters while keeping media params intact."""
    try:
        parsed = urlparse(url)
        if not parsed.query:
            return url
        kept = [
            (k, v)
            for k, v in parse_qsl(parsed.query, keep_blank_values=True)
            if k.lower() not in _TRACKING_PARAMS
        ]
        new_query = urlencode(kept, doseq=True)
        return urlunparse(parsed._replace(query=new_query))
    except Exception:
        return url


def _is_blocked_ip(ip_str: str) -> bool:
    """Return True if an IP belongs to private, loopback, link-local, or reserved space."""
    addr = ipaddress.ip_address(ip_str)
    return (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def validate_public_url(raw_url: str, *, allow_private: bool | None = None) -> str:
    """Validate URL syntax and reject non-http(s) or private/internal network targets.

    Raises MediaError(INVALID_URL) when the URL is malformed or disallowed.
    """
    if allow_private is None:
        allow_private = settings.allow_private_urls

    url = extract_url_from_text(raw_url)
    if not url:
        raise MediaError(
            ErrorCode.INVALID_URL,
            "Please paste a valid http:// or https:// media URL.",
            status_code=400,
        )

    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    if scheme not in _ALLOWED_SCHEMES:
        raise MediaError(
            ErrorCode.INVALID_URL,
            "Only public http:// and https:// links are supported.",
            status_code=400,
        )

    hostname = parsed.hostname
    if not hostname:
        raise MediaError(
            ErrorCode.INVALID_URL,
            "That link looks incomplete — please include a full domain name.",
            status_code=400,
        )

    lowered = hostname.lower().rstrip(".")
    if not allow_private:
        if lowered in {"localhost", "localhost.localdomain"} or lowered.endswith(".local"):
            raise MediaError(
                ErrorCode.INVALID_URL,
                "Local or internal network addresses cannot be accessed.",
                status_code=400,
            )

        # Direct IP literal check first
        try:
            if _is_blocked_ip(lowered):
                raise MediaError(
                    ErrorCode.INVALID_URL,
                    "Private or internal IP addresses cannot be accessed.",
                    status_code=400,
                )
        except ValueError:
            # Domain name — resolve to guard against DNS pointing at private ranges
            default_port = 443 if scheme == "https" else 80
            try:
                infos = socket.getaddrinfo(
                    hostname, parsed.port or default_port, type=socket.SOCK_STREAM
                )
            except socket.gaierror:
                raise MediaError(
                    ErrorCode.NOT_FOUND,
                    "Could not reach that domain. Check the URL and try again.",
                    status_code=422,
                )
            for info in infos:
                ip_str = info[4][0]
                try:
                    if _is_blocked_ip(ip_str):
                        raise MediaError(
                            ErrorCode.INVALID_URL,
                            "That link resolves to a private or internal network address.",
                            status_code=400,
                        )
                except ValueError:
                    continue

    return strip_tracking_params(url)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Stop urllib from auto-following redirects so every hop can be SSRF-validated."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _should_resolve_redirects(url: str) -> bool:
    lower = url.lower()
    return any(hint in lower for hint in _REDIRECT_HOST_HINTS)


_IG_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
_IG_RESERVED = {
    "explore", "audio", "reels", "reel", "login", "accounts", "share",
    "stories", "create", "direct", "about", "developer", "legal", "privacy",
}
_IG_MEDIA_ID_RE = re.compile(r"media\?id=(\d{10,25})", re.IGNORECASE)
_IG_JSON_SHORTCODE_RE = re.compile(r'"shortcode"\s*:\s*"([A-Za-z0-9_-]{8,15})"')
_IG_CANONICAL_RE = re.compile(
    r"https?://(?:www\.)?(?:instagram\.com|instagr\.am)/(?:reel|reels|p|tv)/([A-Za-z0-9_-]{8,18})",
    re.IGNORECASE,
)


def pk_to_instagram_shortcode(pk_str: str) -> str | None:
    """Convert numeric Instagram media_id PK into its base64url shortcode."""
    try:
        pk = int(pk_str)
    except ValueError:
        return None
    if pk <= 0:
        return None
    chars: list[str] = []
    while pk > 0:
        chars.append(_IG_ALPHABET[pk % 64])
        pk //= 64
    sc = "".join(reversed(chars))
    return sc if len(sc) >= 6 else None


def _is_ig_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in {"instagram.com", "instagr.am"} or host.endswith((".instagram.com", ".instagr.am"))


def _extract_canonical_from_html(url: str, body: str) -> str | None:
    """For Instagram /share/ pages that return 200 HTML instead of 302, find canonical reel/post URL."""
    if not _is_ig_url(url):
        return None
    for pat in (
        r'<meta[^>]+property=["\']og:url["\'][^>]+content=["\']([^"\']+)["\']',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:url["\']',
        r'<link[^>]+rel=["\']canonical["\'][^>]+href=["\']([^"\']+)["\']',
        r'<meta[^>]+property=["\']al:ios:url["\'][^>]+content=["\']([^"\']+)["\']',
    ):
        m = re.search(pat, body, re.IGNORECASE)
        if m:
            candidate = m.group(1).replace("&amp;", "&").strip()
            cm = _IG_CANONICAL_RE.search(candidate)
            if cm and cm.group(1).lower() not in _IG_RESERVED:
                return f"https://www.instagram.com/reel/{cm.group(1)}/"
            pm = _IG_MEDIA_ID_RE.search(candidate)
            if pm and (sc := pk_to_instagram_shortcode(pm.group(1))):
                return f"https://www.instagram.com/reel/{sc}/"

    pm_body = _IG_MEDIA_ID_RE.search(body)
    if pm_body and (sc := pk_to_instagram_shortcode(pm_body.group(1))):
        return f"https://www.instagram.com/reel/{sc}/"

    for cm in _IG_CANONICAL_RE.finditer(body):
        if cm.group(1).lower() not in _IG_RESERVED:
            return f"https://www.instagram.com/reel/{cm.group(1)}/"

    for jm in _IG_JSON_SHORTCODE_RE.finditer(body):
        if jm.group(1).lower() not in _IG_RESERVED:
            return f"https://www.instagram.com/reel/{jm.group(1)}/"
    return None


def resolve_public_redirects(url: str, *, max_hops: int = 6, timeout: int = 8) -> str:
    """Resolve HTTP redirects for share/shortener URLs while SSRF-validating every hop."""
    current = validate_public_url(url)
    if not _should_resolve_redirects(current):
        return current

    uas = (
        (
            "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
            "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1",
            "curl/8.5.0",
            "facebookexternalhit/1.1",
        )
        if _is_ig_url(current)
        else (_DEFAULT_UA,)
    )
    opener = urllib.request.build_opener(_NoRedirectHandler())
    for ua in uas:
        candidate = current
        resolved = False
        for _ in range(max_hops):
            req = urllib.request.Request(
                candidate,
                method="GET",
                headers={
                    "User-Agent": ua,
                    "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
                    "Accept-Language": "en-US,en;q=0.9",
                },
            )
            location: str | None = None
            try:
                with opener.open(req, timeout=timeout) as resp:
                    if _is_ig_url(candidate) and "/share/" in candidate.lower():
                        body = resp.read(600_000).decode("utf-8", errors="ignore")
                        canonical = _extract_canonical_from_html(candidate, body)
                        if canonical:
                            candidate = validate_public_url(canonical)
                            resolved = True
                    break
            except urllib.error.HTTPError as exc:
                if exc.code in {301, 302, 303, 307, 308}:
                    location = exc.headers.get("Location")
                else:
                    break
            except Exception:
                break

            if not location:
                break
            next_url = urljoin(candidate, location)
            next_url = validate_public_url(next_url)
            if next_url == candidate:
                break
            candidate = next_url
            if _IG_CANONICAL_RE.search(candidate):
                resolved = True
                break

        if resolved or candidate != current:
            current = candidate
            if _IG_CANONICAL_RE.search(current) or "/share/" not in current.lower():
                break

    return strip_tracking_params(current)


def sanitize_filename(title: str | None, ext: str, *, fallback: str = "media") -> str:
    """Create a safe, readable download filename without path traversal chars."""
    clean_ext = ext.lstrip(".").lower() or "mp4"
    clean_ext = re.sub(r"[^a-z0-9]", "", clean_ext)[:8] or "mp4"

    raw = (title or fallback).strip()
    raw = unicodedata.normalize("NFKC", raw)
    raw = _FILENAME_BAD_CHARS.sub(" ", raw)
    raw = _MULTISPACE.sub(" ", raw).strip(" ._")
    if not raw:
        raw = fallback

    # Keep filename compact for mobile OS filesystems
    max_stem = 80
    if len(raw) > max_stem:
        raw = raw[:max_stem].rstrip(" ._")

    return f"{raw}.{clean_ext}"


def format_bytes(num_bytes: int | float | None) -> str:
    """Human-readable file size string."""
    if num_bytes is None or num_bytes <= 0:
        return "—"
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def format_duration(seconds: float | int | None) -> str | None:
    """Format seconds as M:SS or H:MM:SS."""
    if seconds is None or seconds < 0:
        return None
    total = int(round(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"
