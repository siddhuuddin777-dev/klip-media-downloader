/* Klip — Vanilla JS PWA client */
(() => {
  "use strict";

  const HISTORY_KEY = "klip_download_history_v1";
  const MAX_HISTORY = 50;

  // Error code -> friendly heading
  const ERROR_TITLES = {
    INVALID_URL: "Invalid link",
    PRIVATE_OR_AUTH: "Private or sign-in required",
    NOT_FOUND: "Media unavailable",
    DRM_PROTECTED: "DRM-protected media",
    GEO_RESTRICTED: "Region restricted",
    UNSUPPORTED_URL: "Unsupported link",
    NO_STREAM_FOUND: "No playable stream found",
    TIMEOUT: "Request timed out",
    NETWORK_ERROR: "Network error",
    FILE_TOO_LARGE: "File too large",
    MISSING_DEPENDENCY: "Server configuration issue",
    FETCH_FAILED: "Couldn't load link",
    DOWNLOAD_FAILED: "Download failed",
  };

  // App state
  const state = {
    activeTab: "download",
    media: null,
    mode: "video",
    videoOptions: [],
    audioOptions: [],
    selectedVideoIdx: -1,
    selectedAudioIdx: -1,
    isFetching: false,
    isDownloading: false,
    pollTimer: null,
    currentJobId: null,
    confirmClearTimer: null,
    deferredInstallPrompt: null,
  };

  // Element references
  const $ = (id) => document.getElementById(id);
  const els = {
    tabDownload: $("tab-download"),
    tabHistory: $("tab-history"),
    historyCount: $("history-count"),
    panelDownload: $("panel-download"),
    panelHistory: $("panel-history"),

    installBanner: $("install-banner"),
    btnInstall: $("btn-install"),
    btnInstallDismiss: $("btn-install-dismiss"),

    fetchForm: $("fetch-form"),
    urlInput: $("url-input"),
    btnClearUrl: $("btn-clear-url"),
    btnPaste: $("btn-paste"),
    btnFetch: $("btn-fetch"),
    fetchLabel: document.querySelector("#btn-fetch .btn-label"),
    fetchSpinner: document.querySelector("#btn-fetch .btn-spinner"),

    errorBanner: $("error-banner"),
    errorTitle: $("error-title"),
    errorMessage: $("error-message"),
    errorDetail: $("error-detail"),
    loadingCard: $("loading-card"),

    previewCard: $("preview-card"),
    previewThumb: $("preview-thumb"),
    previewThumbFallback: $("preview-thumb-fallback"),
    previewDuration: $("preview-duration"),
    previewPlatform: $("preview-platform"),
    previewStreamType: $("preview-stream-type"),
    previewExtractor: $("preview-extractor"),
    previewTitle: $("preview-title"),
    previewUploader: $("preview-uploader"),

    formatCard: $("format-card"),
    modeVideo: $("mode-video"),
    modeAudio: $("mode-audio"),
    qualityLabel: $("quality-label"),
    qualityChips: $("quality-chips"),
    qualityMeta: $("quality-meta"),

    actionArea: $("action-area"),
    progressCard: $("progress-card"),
    progressDot: $("progress-dot"),
    progressLabel: $("progress-label"),
    progressPercent: $("progress-percent"),
    progressTrack: $("progress-track"),
    progressFill: $("progress-fill"),
    progressMeta: $("progress-meta"),
    progressDetail: $("progress-detail"),
    progressSize: $("progress-size"),

    btnDownload: $("btn-download"),
    dlBtnLabel: $("dl-btn-label"),
    directSaveLink: $("direct-save-link"),
    saveLinkLabel: $("save-link-label"),

    historyList: $("history-list"),
    historyEmpty: $("history-empty"),
    historySubtitle: $("history-subtitle"),
    btnClearHistory: $("btn-clear-history"),

    toast: $("toast"),
  };

  /* -------------------- Utilities -------------------- */
  let toastTimer = null;
  function showToast(msg) {
    els.toast.textContent = msg;
    els.toast.classList.remove("hidden");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => els.toast.classList.add("hidden"), 2400);
  }

  function escapeHtml(str) {
    const div = document.createElement("div");
    div.textContent = String(str ?? "");
    return div.innerHTML;
  }

  function formatDate(iso) {
    try {
      const d = new Date(iso);
      const now = new Date();
      const diffMs = now - d;
      if (diffMs < 60_000) return "Just now";
      if (diffMs < 3_600_000) return `${Math.floor(diffMs / 60_000)}m ago`;
      if (diffMs < 86_400_000 && d.getDate() === now.getDate()) {
        return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
      }
      return d.toLocaleDateString([], { month: "short", day: "numeric" });
    } catch {
      return "";
    }
  }

  function extractUrl(value) {
    const text = String(value ?? "").trim();
    const match = text.match(/https?:\/\/[^\s<>"'\])]+/i);
    return match ? match[0].replace(/[.,;!?]+$/, "") : text;
  }

  function isValidUrlPrefix(value) {
    try {
      const u = new URL(value);
      return u.protocol === "http:" || u.protocol === "https:";
    } catch {
      return false;
    }
  }

  /* -------------------- Tabs -------------------- */
  function switchTab(tab) {
    state.activeTab = tab;
    const isDownload = tab === "download";
    els.tabDownload.classList.toggle("active", isDownload);
    els.tabHistory.classList.toggle("active", !isDownload);
    els.tabDownload.setAttribute("aria-selected", String(isDownload));
    els.tabHistory.setAttribute("aria-selected", String(!isDownload));
    els.panelDownload.classList.toggle("hidden", !isDownload);
    els.panelHistory.classList.toggle("hidden", isDownload);
    if (!isDownload) renderHistory();
  }

  /* -------------------- History (localStorage) -------------------- */
  function loadHistory() {
    try {
      const raw = localStorage.getItem(HISTORY_KEY);
      const parsed = raw ? JSON.parse(raw) : [];
      return Array.isArray(parsed) ? parsed : [];
    } catch {
      return [];
    }
  }

  function saveHistory(items) {
    try {
      localStorage.setItem(HISTORY_KEY, JSON.stringify(items.slice(0, MAX_HISTORY)));
    } catch {
      // Ignore storage quota errors gracefully
    }
    updateHistoryBadge(items.length);
  }

  function addHistoryItem(entry) {
    const items = loadHistory();
    items.unshift({
      id: `${Date.now()}-${Math.random().toString(36).slice(2, 7)}`,
      url: entry.url,
      title: entry.title || "Untitled Media",
      format: entry.format || "MP4",
      size: entry.size || "—",
      date: new Date().toISOString(),
    });
    saveHistory(items);
  }

  function updateHistoryBadge(count) {
    if (count > 0) {
      els.historyCount.textContent = count > 99 ? "99+" : String(count);
      els.historyCount.classList.remove("hidden");
    } else {
      els.historyCount.classList.add("hidden");
    }
  }

  function renderHistory() {
    const items = loadHistory();
    updateHistoryBadge(items.length);

    if (items.length === 0) {
      els.historyList.innerHTML = "";
      els.historyEmpty.classList.remove("hidden");
      els.btnClearHistory.classList.add("hidden");
      els.historySubtitle.textContent = "Recent downloads stored on this device";
      return;
    }

    els.historyEmpty.classList.add("hidden");
    els.btnClearHistory.classList.remove("hidden");
    els.historySubtitle.textContent = `${items.length} saved ${items.length === 1 ? "item" : "items"} on this device`;

    els.historyList.innerHTML = items
      .map(
        (item) => `
      <article class="history-item">
        <div class="history-item-body">
          <p class="history-item-title">${escapeHtml(item.title)}</p>
          <div class="history-item-meta">
            <span class="history-pill">${escapeHtml(item.format)}</span>
            <span>${escapeHtml(item.size)}</span>
            <span>&middot;</span>
            <span>${escapeHtml(formatDate(item.date))}</span>
          </div>
        </div>
        ${
          item.url
            ? `<button class="history-refetch" type="button" data-url="${escapeHtml(item.url)}" aria-label="Reload link in Download tab" title="Load link">
                <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                  <path d="M5 12h14"/><path d="m12 5 7 7-7 7"/>
                </svg>
              </button>`
            : ""
        }
      </article>`
      )
      .join("");

    els.historyList.querySelectorAll(".history-refetch").forEach((btn) => {
      btn.addEventListener("click", () => {
        const url = btn.getAttribute("data-url");
        if (!url) return;
        els.urlInput.value = url;
        updateClearUrlBtn();
        switchTab("download");
        fetchInfo(url);
      });
    });
  }

  /* -------------------- UI Helpers -------------------- */
  function updateClearUrlBtn() {
    els.btnClearUrl.classList.toggle("hidden", !els.urlInput.value.trim());
  }

  function showError(code, message, detail) {
    els.errorTitle.textContent = ERROR_TITLES[code] || "Something went wrong";
    els.errorMessage.textContent = message || "Please check the link and try again.";
    const d = String(detail ?? "").trim();
    if (d && d !== message) {
      els.errorDetail.textContent = d.slice(0, 180);
      els.errorDetail.classList.remove("hidden");
    } else {
      els.errorDetail.textContent = "";
      els.errorDetail.classList.add("hidden");
    }
    els.errorBanner.classList.remove("hidden");
  }

  function hideError() {
    els.errorBanner.classList.add("hidden");
  }

  function stopPolling() {
    if (state.pollTimer) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
  }

  function resetDownloadUI() {
    stopPolling();
    state.isDownloading = false;
    state.currentJobId = null;
    els.progressCard.classList.add("hidden");
    els.progressDot.className = "status-dot";
    els.progressFill.className = "progress-fill";
    els.progressFill.style.width = "0%";
    els.progressPercent.textContent = "0%";
    els.progressTrack.setAttribute("aria-valuenow", "0");
    els.progressMeta.classList.add("hidden");
    els.directSaveLink.classList.add("hidden");
    els.btnDownload.classList.remove("hidden");
    els.btnDownload.disabled = false;
    els.dlBtnLabel.textContent = "Download to Device";
  }

  function getSelectedOption() {
    if (state.mode === "video") {
      return state.selectedVideoIdx >= 0 ? state.videoOptions[state.selectedVideoIdx] || null : null;
    }
    return state.selectedAudioIdx >= 0 ? state.audioOptions[state.selectedAudioIdx] || null : null;
  }

  function syncModeButtons() {
    const isVideo = state.mode === "video";
    els.modeVideo.classList.toggle("active", isVideo);
    els.modeAudio.classList.toggle("active", !isVideo);
    els.modeVideo.setAttribute("aria-checked", String(isVideo));
    els.modeAudio.setAttribute("aria-checked", String(!isVideo));
    els.modeVideo.disabled = state.isFetching;
    els.modeAudio.disabled = state.isFetching;
  }

  function renderQualityLoading() {
    els.qualityLabel.textContent = state.mode === "video" ? "Quality" : "Audio Quality";
    els.qualityChips.className = "pill-grid cols-3";
    els.qualityChips.innerHTML =
      '<div class="pill-skeleton shimmer" aria-hidden="true"></div>' +
      '<div class="pill-skeleton shimmer" aria-hidden="true"></div>' +
      '<div class="pill-skeleton shimmer" aria-hidden="true"></div>';
    els.qualityMeta.textContent = "Detecting available streams...";
    els.qualityMeta.classList.remove("hidden");
  }

  function gridClassForCount(count, isVideo) {
    if (count <= 1) return "pill-grid cols-1";
    if (!isVideo) return "pill-grid cols-2";
    if (count === 2) return "pill-grid cols-2";
    if (count === 3) return "pill-grid cols-3";
    if (count === 4) return "pill-grid cols-4";
    if (count <= 6) return "pill-grid cols-3";
    return "pill-grid cols-4";
  }

  function renderQualityChips() {
    if (state.isFetching) {
      renderQualityLoading();
      return;
    }
    const isVideo = state.mode === "video";
    const list = isVideo ? state.videoOptions : state.audioOptions;
    const selectedIdx = isVideo ? state.selectedVideoIdx : state.selectedAudioIdx;

    els.qualityLabel.textContent = isVideo ? "Quality" : "Audio Quality";

    if (!list.length) {
      els.qualityChips.className = "pill-grid cols-1";
      els.qualityChips.innerHTML = `<div class="quality-empty">${
        isVideo ? "No video stream available for this link." : "No audio track available for this link."
      }</div>`;
      els.qualityMeta.textContent = "";
      els.qualityMeta.classList.add("hidden");
      if (!state.isDownloading) els.btnDownload.disabled = true;
      return;
    }

    if (!state.isDownloading) els.btnDownload.disabled = false;
    els.qualityChips.className = gridClassForCount(list.length, isVideo);
    els.qualityChips.innerHTML = list
      .map((opt, idx) => {
        const active = idx === selectedIdx;
        return `<button class="pill-btn${active ? " active" : ""}" type="button" role="radio" aria-checked="${active}" data-option-idx="${idx}" title="${escapeHtml(opt.detail || opt.label)}">${escapeHtml(opt.label)}</button>`;
      })
      .join("");

    els.qualityChips.querySelectorAll("[data-option-idx]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const idx = Number(btn.dataset.optionIdx);
        if (isVideo) state.selectedVideoIdx = idx;
        else state.selectedAudioIdx = idx;
        renderQualityChips();
        if (!state.isDownloading) resetDownloadUI();
      });
    });

    const chosen = list[selectedIdx];
    const metaText = chosen && chosen.detail ? chosen.detail : "";
    if (metaText) {
      els.qualityMeta.textContent = metaText;
      els.qualityMeta.classList.remove("hidden");
    } else {
      els.qualityMeta.textContent = "";
      els.qualityMeta.classList.add("hidden");
    }
  }

  function applyFetchedFormats(info) {
    const fmts = info.formats || {};
    state.videoOptions = Array.isArray(fmts.video_options) ? fmts.video_options : [];
    state.audioOptions = Array.isArray(fmts.audio_options) ? fmts.audio_options : [];

    // Auto-select highest available resolution / audio quality (arrays arrive sorted lowest -> highest)
    state.selectedVideoIdx = state.videoOptions.length ? state.videoOptions.length - 1 : -1;
    state.selectedAudioIdx = state.audioOptions.length ? state.audioOptions.length - 1 : -1;

    // Default to video if available, otherwise switch automatically to audio for audio-only links
    if (state.videoOptions.length > 0) {
      state.mode = "video";
    } else if (state.audioOptions.length > 0) {
      state.mode = "audio";
    } else {
      state.mode = "video";
    }
    syncModeButtons();
    renderQualityChips();
  }

  function setFetching(loading) {
    state.isFetching = loading;
    els.btnFetch.disabled = loading;
    els.fetchLabel.textContent = loading ? "Fetching" : "Fetch";
    els.fetchSpinner.classList.toggle("hidden", !loading);
    els.loadingCard.classList.toggle("hidden", !loading);
    syncModeButtons();
    if (loading) {
      els.previewCard.classList.add("hidden");
      els.actionArea.classList.add("hidden");
      els.formatCard.classList.remove("hidden");
      renderQualityLoading();
      resetDownloadUI();
    }
  }

  function renderPreview(info) {
    state.media = info;
    els.previewTitle.textContent = info.title || "Untitled Media";
    els.previewPlatform.textContent = info.platform || "Web";
    els.previewExtractor.textContent =
      info.extractor === "playwright" ? "Stream Sniffer" : "yt-dlp";

    if (info.stream_type) {
      els.previewStreamType.textContent = info.stream_type.toUpperCase();
      els.previewStreamType.classList.remove("hidden");
    } else {
      els.previewStreamType.classList.add("hidden");
    }

    if (info.duration_text) {
      els.previewDuration.textContent = info.duration_text;
      els.previewDuration.classList.remove("hidden");
    } else {
      els.previewDuration.classList.add("hidden");
    }

    if (info.uploader) {
      els.previewUploader.textContent = info.uploader;
      els.previewUploader.classList.remove("hidden");
    } else {
      els.previewUploader.classList.add("hidden");
    }

    if (info.thumbnail) {
      els.previewThumbFallback.classList.add("hidden");
      els.previewThumb.classList.remove("hidden");
      els.previewThumb.onerror = () => {
        els.previewThumb.classList.add("hidden");
        els.previewThumbFallback.classList.remove("hidden");
      };
      els.previewThumb.src = info.thumbnail;
    } else {
      els.previewThumb.classList.add("hidden");
      els.previewThumbFallback.classList.remove("hidden");
    }

    els.previewCard.classList.remove("hidden");
    els.formatCard.classList.remove("hidden");
    els.actionArea.classList.remove("hidden");
    applyFetchedFormats(info);
  }

  /* -------------------- API: /api/info -------------------- */
  async function fetchInfo(rawUrl) {
    const url = extractUrl(rawUrl ?? els.urlInput.value);
    hideError();

    if (!url) {
      showError("INVALID_URL", "Please paste a valid http:// or https:// link first.");
      els.urlInput.focus();
      return;
    }

    if (!isValidUrlPrefix(url)) {
      showError("INVALID_URL", "Make sure the URL starts with http:// or https://");
      return;
    }

    els.urlInput.value = url;
    updateClearUrlBtn();

    setFetching(true);
    try {
      const resp = await fetch("/api/info", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url }),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        els.formatCard.classList.add("hidden");
        showError(
          data.error || "FETCH_FAILED",
          data.message || "Could not fetch media details.",
          data.detail
        );
        return;
      }
      state.isFetching = false;
      renderPreview(data);
    } catch {
      els.formatCard.classList.add("hidden");
      showError("NETWORK_ERROR", "Unable to reach the server. Check your connection and try again.");
    } finally {
      setFetching(false);
    }
  }

  /* -------------------- API: /api/download -------------------- */
  function updateProgressView(job) {
    const pct = Math.max(0, Math.min(100, Math.round(job.progress || 0)));
    els.progressCard.classList.remove("hidden");
    els.progressLabel.textContent = job.phase_label || "Processing...";
    els.progressPercent.textContent = `${pct}%`;
    els.progressFill.style.width = `${pct}%`;
    els.progressTrack.setAttribute("aria-valuenow", String(pct));

    const parts = [];
    if (job.speed_text) parts.push(job.speed_text);
    if (job.eta_text) parts.push(`ETA ${job.eta_text}`);
    if (parts.length > 0 || job.size_text) {
      els.progressDetail.textContent = parts.join(" · ");
      els.progressSize.textContent = job.size_text || "";
      els.progressMeta.classList.remove("hidden");
    } else {
      els.progressMeta.classList.add("hidden");
    }
  }

  function triggerFileSave(downloadUrl, filename) {
    const a = document.createElement("a");
    a.href = downloadUrl;
    if (filename) a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
  }

  async function pollJob(jobId) {
    try {
      const resp = await fetch(`/api/jobs/${encodeURIComponent(jobId)}`);
      if (!resp.ok) {
        stopPolling();
        state.isDownloading = false;
        showError("DOWNLOAD_FAILED", "Lost track of the download job. Please try again.");
        resetDownloadUI();
        return;
      }
      const job = await resp.json();
      updateProgressView(job);

      if (job.status === "ready" && job.download_url) {
        stopPolling();
        state.isDownloading = false;
        els.progressDot.classList.add("done");
        els.progressFill.classList.add("done");
        els.progressLabel.textContent = "Ready to save";
        els.progressPercent.textContent = "100%";

        const chosen = getSelectedOption();
        addHistoryItem({
          url: state.media?.url || els.urlInput.value.trim(),
          title: job.title || state.media?.title || "Untitled Media",
          format: job.format_label || (chosen ? chosen.label : state.mode === "audio" ? "Audio" : "MP4"),
          size: job.size_text || "—",
        });

        // Show direct save button and trigger download once
        els.btnDownload.classList.add("hidden");
        els.directSaveLink.href = job.download_url;
        els.directSaveLink.setAttribute("download", job.filename || "");
        els.saveLinkLabel.textContent = job.size_text
          ? `Save to Device · ${job.size_text}`
          : "Save to Device";
        els.directSaveLink.classList.remove("hidden");

        triggerFileSave(job.download_url, job.filename);
        showToast("Download started");
      } else if (job.status === "failed") {
        stopPolling();
        state.isDownloading = false;
        els.progressDot.classList.add("error");
        els.progressFill.classList.add("error");
        els.btnDownload.disabled = false;
        els.dlBtnLabel.textContent = "Retry Download";
        showError(
          job.error || "DOWNLOAD_FAILED",
          job.error_message || "Download failed.",
          job.error_detail
        );
      }
    } catch {
      // Transient blip; next interval retries
    }
  }

  async function startDownload() {
    const selected = getSelectedOption();
    if (!state.media || state.isDownloading || !selected) return;
    hideError();
    resetDownloadUI();
    state.isDownloading = true;
    els.btnDownload.disabled = true;
    els.dlBtnLabel.textContent = "Preparing...";
    els.progressCard.classList.remove("hidden");
    els.progressLabel.textContent = "Starting pipeline...";
    els.progressFill.style.width = "4%";

    const payload = {
      url: state.media.url,
      title: state.media.title || null,
      mode: state.mode,
      quality: state.mode === "video" && selected.height ? String(selected.height) : "",
      audio_format: state.mode === "audio" ? selected.ext || "m4a" : "",
      bitrate: state.mode === "audio" && selected.bitrate ? String(selected.bitrate) : "",
      format_id: selected.id || null,
      format_selector: selected.selector || null,
      fallback_selector: selected.fallback_selector || null,
      format_label: selected.label || null,
      stream_url: selected.stream_url || null,
      is_muxed_audio: state.mode === "audio" ? Boolean(selected.is_muxed) : false,
    };

    try {
      const resp = await fetch("/api/download", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        state.isDownloading = false;
        els.btnDownload.disabled = false;
        els.dlBtnLabel.textContent = "Download to Device";
        els.progressCard.classList.add("hidden");
        showError(data.error || "DOWNLOAD_FAILED", data.message || "Could not start download.");
        return;
      }

      state.currentJobId = data.job_id;
      updateProgressView(data);
      state.pollTimer = setInterval(() => pollJob(data.job_id), 900);
      pollJob(data.job_id);
    } catch {
      state.isDownloading = false;
      els.btnDownload.disabled = false;
      els.dlBtnLabel.textContent = "Download to Device";
      els.progressCard.classList.add("hidden");
      showError("NETWORK_ERROR", "Unable to start download. Check your connection.");
    }
  }

  /* -------------------- Event Binding -------------------- */
  function bindRadioGroup(selector, activeClass, onSelect) {
    const buttons = document.querySelectorAll(selector);
    buttons.forEach((btn) => {
      btn.addEventListener("click", () => {
        if (btn.disabled) return;
        buttons.forEach((b) => {
          b.classList.remove(activeClass);
          b.setAttribute("aria-checked", "false");
        });
        btn.classList.add(activeClass);
        btn.setAttribute("aria-checked", "true");
        onSelect(btn);
        // Changing format/quality resets any finished download button
        if (!state.isDownloading) resetDownloadUI();
      });
    });
  }

  function init() {
    updateHistoryBadge(loadHistory().length);

    els.tabDownload.addEventListener("click", () => switchTab("download"));
    els.tabHistory.addEventListener("click", () => switchTab("history"));

    els.urlInput.addEventListener("input", () => {
      updateClearUrlBtn();
      hideError();
    });

    els.btnClearUrl.addEventListener("click", () => {
      els.urlInput.value = "";
      updateClearUrlBtn();
      hideError();
      els.urlInput.focus();
    });

    els.btnPaste.addEventListener("click", async () => {
      hideError();
      try {
        if (!navigator.clipboard || !navigator.clipboard.readText) {
          throw new Error("Clipboard unavailable");
        }
        const rawText = (await navigator.clipboard.readText()).trim();
        if (!rawText) {
          showToast("Clipboard is empty");
          return;
        }
        const extracted = extractUrl(rawText);
        els.urlInput.value = extracted;
        updateClearUrlBtn();
        showToast("Link pasted");
      } catch {
        els.urlInput.focus();
        showToast("Long-press input to paste");
      }
    });

    els.fetchForm.addEventListener("submit", (e) => {
      e.preventDefault();
      fetchInfo();
    });

    // Mode toggle (Video vs Audio)
    bindRadioGroup("#format-card .seg-btn", "active", (btn) => {
      state.mode = btn.dataset.mode;
      renderQualityChips();
    });

    els.btnDownload.addEventListener("click", startDownload);

    // After single-use temp file download finishes, offer clean re-prepare state
    els.directSaveLink.addEventListener("click", () => {
      showToast("Saving to device...");
      setTimeout(() => {
        if (!state.isDownloading) {
          els.directSaveLink.classList.add("hidden");
          els.btnDownload.classList.remove("hidden");
          els.btnDownload.disabled = false;
          els.dlBtnLabel.textContent = "Download Again";
        }
      }, 2200);
    });

    // Two-tap clear history confirmation (no browser confirm dialog)
    els.btnClearHistory.addEventListener("click", () => {
      if (els.btnClearHistory.classList.contains("confirming")) {
        clearTimeout(state.confirmClearTimer);
        els.btnClearHistory.classList.remove("confirming");
        els.btnClearHistory.textContent = "Clear";
        saveHistory([]);
        renderHistory();
        showToast("History cleared");
        return;
      }
      els.btnClearHistory.classList.add("confirming");
      els.btnClearHistory.textContent = "Confirm clear";
      state.confirmClearTimer = setTimeout(() => {
        els.btnClearHistory.classList.remove("confirming");
        els.btnClearHistory.textContent = "Clear";
      }, 3500);
    });

    // PWA install prompt handling
    window.addEventListener("beforeinstallprompt", (e) => {
      e.preventDefault();
      state.deferredInstallPrompt = e;
      els.installBanner.classList.remove("hidden");
    });

    els.btnInstall.addEventListener("click", async () => {
      if (!state.deferredInstallPrompt) return;
      state.deferredInstallPrompt.prompt();
      await state.deferredInstallPrompt.userChoice;
      state.deferredInstallPrompt = null;
      els.installBanner.classList.add("hidden");
    });

    els.btnInstallDismiss.addEventListener("click", () => {
      els.installBanner.classList.add("hidden");
    });

    window.addEventListener("appinstalled", () => {
      els.installBanner.classList.add("hidden");
      showToast("In installed");
    });

    // Register service worker
    if ("serviceWorker" in navigator) {
      window.addEventListener("load", () => {
        navigator.serviceWorker.register("/sw.js").catch(() => {});
      });
    }
  }

  init();
})();
