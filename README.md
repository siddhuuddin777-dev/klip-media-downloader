# Universal Video and Audio Downloader

A lightweight, mobile-first **Personal Media Downloader** built as an installable Progressive Web App (PWA) with a pitch-black AMOLED theme. Designed exclusively for **publicly accessible, non-DRM** video and audio URLs.

## Features

- **3-Step Fallback Pipeline**
  1. **Primary (`yt-dlp` + Plugin Support)** — Uses `yt-dlp[default]` (bundled `yt-dlp-ejs`) with automatic Deno / Node.js runtime discovery. Drop custom extractors (e.g., `bgutil-ytdlp-pot-provider`) into `yt_dlp_plugins/extractor/` to load them automatically.
  2. **Fallback (Playwright Stream Sniffer)** — When `yt-dlp` reports an unsupported URL, opens the link in headless Chromium, inspects network responses, and detects direct public `.mp4`, `.m3u8` (HLS), or `.mpd` (DASH) streams. Detects DRM signals and returns a clear error instead of attempting bypasses.
  3. **Merge & Output (FFmpeg)** — Muxes adaptive formats into MP4 (`360p`, `720p`, `1080p`, `Best`) or extracts audio to MP3 / M4A (`128` / `320` kbps). Automatically removes temporary files once each download finishes.
- **AMOLED Mobile-First PWA** — True `#000000` background, `#111111` squircle cards, zero ads, one-tap Paste, live progress bar, `localStorage` history tab, `manifest.json`, and service worker.
- **Built-in Safety** — Blocks non-HTTP(S) schemes and private/loopback/link-local IP targets (SSRF guard), sanitizes output filenames, and surfaces friendly errors for private, deleted, geo-restricted, or DRM-protected links.

## Repository Structure

```text
├── app/
│   ├── config.py          # Runtime settings, FFmpeg & JS runtime discovery
│   ├── extractor.py       # 3-step pipeline: yt-dlp -> Playwright -> FFmpeg
│   ├── jobs.py            # Progress tracking & automatic temp cleanup
│   ├── main.py            # FastAPI endpoints & static/PWA serving
│   ├── models.py          # Pydantic schemas & error codes
│   └── security.py        # SSRF validation & filename sanitization
├── static/
│   ├── icons/             # PWA icons (192, 512, maskable)
│   ├── app.js             # Vanilla JS client
│   ├── index.html         # Single-page AMOLED UI
│   ├── manifest.json      # Web app manifest
│   ├── styles.css         # AMOLED design system
│   └── sw.js              # Service worker
├── yt_dlp_plugins/
│   └── extractor/         # Drop custom yt-dlp extractor plugins here
├── tests/
│   └── test_api.py        # API validation, security & error-handling tests
├── Dockerfile
├── requirements.txt
└── .env.example
```

## Quick Start (Local)

### Prerequisites

- Python **3.11+**
- **FFmpeg** (and `ffprobe`) on `PATH`
- **Deno >= 2.3** or **Node.js >= 22** on `PATH`

### Install & Run

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium

uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Open `http://localhost:8000` (on mobile browsers, use **Add to Home Screen** to install as a PWA; note that installing a PWA and Clipboard Paste require HTTPS or `localhost`).

## Quick Start (Docker)

```bash
docker build -t klip .
docker run --rm -p 8000:8000 klip
```

To mount custom `yt-dlp` extractor plugins without rebuilding:

```bash
docker run --rm -p 8000:8000 \
  -v "$(pwd)/yt_dlp_plugins/extractor:/app/yt_dlp_plugins/extractor:ro" \
  klip
```

## API Endpoints

| Method | Path | Description |
| :--- | :--- | :--- |
| `GET` | `/api/health` | Runtime diagnostics (`ffmpeg`, JS runtime, `yt-dlp` version, loaded plugins) |
| `POST` / `GET` | `/api/info` | Fetch normalized preview metadata (runs `yt-dlp` → Playwright fallback) |
| `POST` | `/api/download` | Queue background extraction/merge job, returns `job_id` for progress polling |
| `GET` | `/api/jobs/{job_id}` | Poll download job state, progress %, phase label, and `download_url` |
| `GET` | `/api/download/file/{job_id}` | Stream finished file and automatically delete its temp directory |
| `GET` | `/api/download?url=...` | Direct synchronous download endpoint with automatic temp cleanup |

## Custom `yt-dlp` Plugins

Place plugin modules under `yt_dlp_plugins/extractor/` (without adding an `__init__.py` inside `yt_dlp_plugins/`, per `yt-dlp` namespace package rules). See [`yt_dlp_plugins/extractor/README.md`](yt_dlp_plugins/extractor/README.md) for details.

## Standalone Android APK (`android/`)

An Android app wrapping the exact same AMOLED UI around on-device `yt-dlp` and `FFmpeg` (via [`youtubedl-android`](https://github.com/yausername/youtubedl-android) `0.18.1`) plus a headless WebView stream-sniffer fallback, Share-sheet support, and `MediaStore` saving to `Downloads/Klip/`.

### Automated Release Builds (GitHub Actions)

The workflow in [`.github/workflows/build-apk.yml`](.github/workflows/build-apk.yml) compiles `Klip.apk` and publishes it automatically to the repository's **Releases** tab whenever changes are pushed to `android/` (or run manually via **Actions -> Build & Release Android APK**).

### Local Build

```bash
cd android
gradle :app:assembleRelease --no-daemon
# Output: android/app/build/outputs/apk/release/app-release.apk
```

## Testing

```bash
pytest -v
```
