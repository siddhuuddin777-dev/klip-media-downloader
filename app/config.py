"""Runtime configuration and toolchain discovery for Klip."""

from __future__ import annotations

import os
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"
PLUGIN_DIR = BASE_DIR / "yt_dlp_plugins"


def _detect_js_runtime() -> tuple[str | None, str | None]:
    """Return (runtime_name, binary_path) preferring Deno >= 2.3, then Node.js."""
    preferred = os.getenv("KLIP_JS_RUNTIME", "").strip().lower()
    candidates = ("deno", "node")
    if preferred in candidates:
        other = "node" if preferred == "deno" else "deno"
        candidates = (preferred, other)

    for name in candidates:
        path = shutil.which(name)
        if path:
            return name, path
    return None, None


@dataclass(frozen=True)
class Settings:
    """Immutable application settings loaded from environment variables."""

    app_name: str = "Klip"
    host: str = os.getenv("HOST", "0.0.0.0")
    port: int = int(os.getenv("PORT", "8000"))

    # Directories
    static_dir: Path = STATIC_DIR
    plugin_dir: Path = Path(os.getenv("KLIP_PLUGIN_DIR", str(PLUGIN_DIR)))
    temp_dir: Path = Path(
        os.getenv(
            "KLIP_TEMP_DIR",
            str(Path(tempfile.gettempdir()) / "klip_downloads"),
        )
    )

    # Timeouts & limits
    info_timeout_seconds: int = int(os.getenv("KLIP_INFO_TIMEOUT", "45"))
    sniffer_timeout_ms: int = int(os.getenv("KLIP_SNIFFER_TIMEOUT_MS", "22000"))
    download_timeout_seconds: int = int(os.getenv("KLIP_DOWNLOAD_TIMEOUT", "600"))
    temp_ttl_seconds: int = int(os.getenv("KLIP_TEMP_TTL_SECONDS", "900"))
    max_file_size_bytes: int = int(
        os.getenv("KLIP_MAX_FILE_SIZE_BYTES", str(2 * 1024 * 1024 * 1024))
    )  # 2 GiB default safety cap

    # Security: keep false in production to guard against SSRF
    allow_private_urls: bool = os.getenv("KLIP_ALLOW_PRIVATE_URLS", "false").lower() in {
        "1",
        "true",
        "yes",
    }

    # Toolchain discovery
    ffmpeg_path: str | None = field(default_factory=lambda: shutil.which("ffmpeg"))
    ffprobe_path: str | None = field(default_factory=lambda: shutil.which("ffprobe"))
    js_runtime_name: str | None = field(default_factory=lambda: _detect_js_runtime()[0])
    js_runtime_path: str | None = field(default_factory=lambda: _detect_js_runtime()[1])


settings = Settings()
