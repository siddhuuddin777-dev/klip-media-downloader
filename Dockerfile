# Klip — Personal Media Downloader (Installable AMOLED PWA)
# Python 3.12 + FFmpeg + Node.js 22 (for yt-dlp-ejs) + Playwright Chromium

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    HOST=0.0.0.0 \
    PORT=8000

WORKDIR /app

# Install FFmpeg, Node.js 22 (supported JS runtime for yt-dlp-ejs), and minimal utilities
RUN apt-get update && apt-get install -y --no-install-recommends \
      ffmpeg \
      ca-certificates \
      curl \
      gnupg \
    && mkdir -p /etc/apt/keyrings \
    && curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key \
       | gpg --dearmor -o /etc/apt/keyrings/nodesource.gpg \
    && echo "deb [signed-by=/etc/apt/keyrings/nodesource.gpg] https://deb.nodesource.com/node_22.x nodistro main" \
       > /etc/apt/sources.list.d/nodesource.list \
    && apt-get update && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/*

# Install Python dependencies (yt-dlp[default] bundles yt-dlp-ejs)
COPY requirements.txt .
RUN pip install -r requirements.txt

# Install Playwright Chromium & OS libraries for the fallback stream sniffer
RUN playwright install --with-deps chromium

# Copy application source
COPY app ./app
COPY static ./static
COPY yt_dlp_plugins ./yt_dlp_plugins

EXPOSE 8000

# Run as a non-root user for safety
RUN useradd --create-home --shell /bin/bash appuser \
    && mkdir -p /tmp/klip_downloads \
    && chown -R appuser:appuser /app /tmp/klip_downloads /ms-playwright
USER appuser

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD curl -fsS http://127.0.0.1:${PORT}/api/health || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
