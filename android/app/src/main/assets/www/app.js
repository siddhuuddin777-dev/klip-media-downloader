/* Klip Android — Standalone AMOLED UI wired to KlipNative Kotlin bridge */
(() => {
  "use strict";

  const HISTORY_KEY = "klip_download_history_v1";
  const MAX_HISTORY = 50;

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
    MISSING_DEPENDENCY: "Engine error",
    FETCH_FAILED: "Couldn't load link",
    DOWNLOAD_FAILED: "Download failed",
  };

  const state = {
    activeTab: "download",
    appVersion: "",
    media: null,
    mode: "video",
    videoOptions: [],
    audioOptions: [],
    selectedVideoIdx: -1,
    selectedAudioIdx: -1,
    isFetching: false,
    isDownloading: false,
    currentReqId: null,
    currentJobId: null,
    lastSaved: null,
    confirmClearTimer: null,
  };

  const $ = (id) => document.getElementById(id);
  const els = {
    tabDownload: $("tab-download"),
    tabHistory: $("tab-history"),
    historyCount: $("history-count"),
    panelDownload: $("panel-download"),
    panelHistory: $("panel-history"),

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
    progressFill: $("progress-fill"),
    progressMeta: $("progress-meta"),
    progressDetail: $("progress-detail"),
    progressSize: $("progress-size"),

    btnDownload: $("btn-download"),
    dlBtnLabel: $("dl-btn-label"),
    btnCancelDl: $("btn-cancel-dl"),
    btnOpenSaved: $("btn-open-saved"),
    openSavedLabel: $("open-saved-label"),
    savedLocation: $("saved-location"),

    historyList: $("history-list"),
    historyEmpty: $("history-empty"),
    historySubtitle: $("history-subtitle"),
    btnClearHistory: $("btn-clear-history"),

    engineVersion: $("engine-version"),
    btnUpdateYtDlp: $("btn-update-ytdlp"),
    toast: $("toast"),
  };

  let toastTimer = null;
  function showToast(msg) {
    els.toast.textContent = msg;
    els.toast.classList.remove("hidden");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => els.toast.classList.add("hidden"), 2500);
  }

  function escapeHtml(str) {
    const d = document.createElement("div");
    d.textContent = String(str ?? "");
    return d.innerHTML;
  }

  function formatDate(iso) {
    try {
      const d = new Date(iso);
      const diff = Date.now() - d.getTime();
      if (diff < 60_000) return "Just now";
      if (diff < 3_600_000) return `${Math.floor(diff / 60_000)}m ago`;
      if (diff < 86_400_000) return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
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

  function switchTab(tab) {
    state.activeTab = tab;
    const isDl = tab === "download";
    els.tabDownload.classList.toggle("active", isDl);
    els.tabHistory.classList.toggle("active", !isDl);
    els.tabDownload.setAttribute("aria-selected", String(isDl));
    els.tabHistory.setAttribute("aria-selected", String(!isDl));
    els.panelDownload.classList.toggle("hidden", !isDl);
    els.panelHistory.classList.toggle("hidden", isDl);
    if (!isDl) renderHistory();
  }

  window.__klipHandleBack = () => {
    if (state.activeTab !== "download") {
      switchTab("download");
      return true;
    }
    return false;
  };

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
    } catch {}
    updateHistoryBadge(items.length);
  }

  function addHistoryItem(entry) {
    const items = loadHistory();
    items.unshift({
      id: `${Date.now()}`,
      url: entry.url,
      title: entry.title || "Untitled Media",
      format: entry.format || "MP4",
      size: entry.size || "—",
      uri: entry.uri || "",
      mimeType: entry.mimeType || "",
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
      els.historySubtitle.textContent = "Recent downloads saved to Downloads/Klip";
      return;
    }
    els.historyEmpty.classList.add("hidden");
    els.btnClearHistory.classList.remove("hidden");
    els.historySubtitle.textContent = `${items.length} saved ${items.length === 1 ? "item" : "items"} in Downloads/Klip`;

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
        <button class="history-refetch" type="button" data-url="${escapeHtml(item.url)}" aria-label="Reload link">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <path d="M5 12h14"/><path d="m12 5 7 7-7 7"/>
          </svg>
        </button>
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

  function updateClearUrlBtn() {
    els.btnClearUrl.classList.toggle("hidden", !els.urlInput.value.trim());
  }

  function showError(code, msg, detail) {
    els.errorTitle.textContent = ERROR_TITLES[code] || "Something went wrong";
    els.errorMessage.textContent = msg || "Please check the link and try again.";
    const d = String(detail ?? "").trim();
    if (d && d !== msg) {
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

  function resetDownloadUI() {
    state.isDownloading = false;
    state.currentJobId = null;
    state.lastSaved = null;
    els.progressCard.classList.add("hidden");
    els.progressDot.className = "status-dot";
    els.progressFill.className = "progress-fill";
    els.progressFill.style.width = "0%";
    els.progressPercent.textContent = "0%";
    els.progressMeta.classList.add("hidden");
    els.btnCancelDl.classList.add("hidden");
    els.btnCancelDl.disabled = false;
    els.btnOpenSaved.classList.add("hidden");
    els.savedLocation.classList.add("hidden");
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
    els.previewExtractor.textContent = info.extractor === "sniffer" ? "Stream Sniffer" : "yt-dlp";

    if (info.stream_type) {
      els.previewStreamType.textContent = String(info.stream_type).toUpperCase();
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

  function fetchInfo(rawUrl) {
    const url = extractUrl(rawUrl ?? els.urlInput.value);
    hideError();
    if (!url) {
      showError("INVALID_URL", "Please paste a valid http:// or https:// link first.");
      return;
    }
    if (!/^https?:\/\/\S+/i.test(url)) {
      showError("INVALID_URL", "Make sure the URL starts with http:// or https://");
      return;
    }
    els.urlInput.value = url;
    updateClearUrlBtn();
    const reqId = `${Date.now()}-${Math.random().toString(36).slice(2, 6)}`;
    state.currentReqId = reqId;
    setFetching(true);

    if (window.KlipNative) {
      window.KlipNative.fetchInfo(reqId, url);
    } else {
      setFetching(false);
      els.formatCard.classList.add("hidden");
      showError("MISSING_DEPENDENCY", "Native Android engine not available.");
    }
  }

  function startDownload() {
    const selected = getSelectedOption();
    if (!state.media || state.isDownloading || !selected) return;
    hideError();
    resetDownloadUI();
    state.isDownloading = true;
    const jobId = `job-${Date.now()}`;
    state.currentJobId = jobId;
    els.btnDownload.disabled = true;
    els.dlBtnLabel.textContent = "Preparing...";
    els.btnCancelDl.classList.remove("hidden");
    els.btnCancelDl.disabled = false;
    els.progressCard.classList.remove("hidden");
    els.progressLabel.textContent = "Starting on-device engine...";
    els.progressFill.style.width = "4%";

    const payload = {
      jobId,
      url: state.media.url,
      streamUrl: selected.stream_url || state.media.stream_url || null,
      referer: state.media.referer || null,
      userAgent: state.media.user_agent || null,
      title: state.media.title || "media",
      mode: state.mode,
      quality: state.mode === "video" && selected.height ? String(selected.height) : "",
      audio_format: state.mode === "audio" ? selected.ext || "m4a" : "",
      bitrate: state.mode === "audio" && selected.bitrate ? String(selected.bitrate) : "",
      format_id: selected.id || null,
      format_selector: selected.selector || null,
      fallback_selector: selected.fallback_selector || null,
      format_label: selected.label || null,
      is_muxed_audio: state.mode === "audio" ? Boolean(selected.is_muxed) : false,
    };

    if (window.KlipNative) {
      window.KlipNative.startDownload(JSON.stringify(payload));
    }
  }

  /* Native event callback from Kotlin */
  window.__klipNativeEvent = (event, payload) => {
    if (!payload) return;

    if (event === "shared_url" && payload.url) {
      els.urlInput.value = payload.url;
      updateClearUrlBtn();
      switchTab("download");
      fetchInfo(payload.url);
      return;
    }

    if (event === "update_result") {
      els.btnUpdateYtDlp.disabled = false;
      els.btnUpdateYtDlp.textContent = "Update";
      if (payload.version) {
        const av = state.appVersion ? `v${state.appVersion} · ` : "";
        els.engineVersion.textContent = `${av}yt-dlp ${payload.version}`;
      }
      if (!payload.silent) {
        showToast(payload.message || "Update check finished");
      }
      return;
    }

    if (event === "info_ok" && payload.requestId === state.currentReqId) {
      state.isFetching = false;
      setFetching(false);
      renderPreview(payload);
      return;
    }

    if (event === "info_error" && payload.requestId === state.currentReqId) {
      setFetching(false);
      els.formatCard.classList.add("hidden");
      showError(payload.error, payload.message, payload.detail);
      return;
    }

    if (event === "download_progress" && payload.jobId === state.currentJobId) {
      const pct = Math.max(0, Math.min(100, Math.round(payload.progress || 0)));
      els.progressCard.classList.remove("hidden");
      els.progressLabel.textContent = payload.phase || "Downloading...";
      els.progressPercent.textContent = `${pct}%`;
      els.progressFill.style.width = `${pct}%`;
      if (payload.detail) {
        els.progressDetail.textContent = payload.detail;
        els.progressSize.textContent = "";
        els.progressMeta.classList.remove("hidden");
      }
      return;
    }

    if (event === "download_complete" && payload.jobId === state.currentJobId) {
      state.isDownloading = false;
      state.lastSaved = payload;
      els.progressDot.classList.add("done");
      els.progressFill.classList.add("done");
      els.progressFill.style.width = "100%";
      els.progressPercent.textContent = "100%";
      els.progressLabel.textContent = "Saved to Downloads";
      els.progressDetail.textContent = payload.formatLabel || "";
      els.progressSize.textContent = payload.sizeText || "";
      els.progressMeta.classList.remove("hidden");

      addHistoryItem({
        url: state.media?.url || els.urlInput.value.trim(),
        title: payload.title,
        format: payload.formatLabel,
        size: payload.sizeText,
        uri: payload.uri,
        mimeType: payload.mimeType,
      });

      els.btnDownload.classList.add("hidden");
      els.btnCancelDl.classList.add("hidden");
      els.openSavedLabel.textContent = payload.sizeText
        ? `Open File · ${payload.sizeText}`
        : "Open File";
      els.btnOpenSaved.classList.remove("hidden");
      els.savedLocation.textContent = payload.locationLabel || "Saved to Downloads/Klip";
      els.savedLocation.classList.remove("hidden");
      showToast("Saved to Downloads/Klip");
      return;
    }

    if (event === "download_cancelled" && payload.jobId === state.currentJobId) {
      resetDownloadUI();
      showToast("Download cancelled");
      return;
    }

    if (event === "download_error" && payload.jobId === state.currentJobId) {
      state.isDownloading = false;
      els.btnCancelDl.classList.add("hidden");
      els.progressDot.classList.add("error");
      els.progressFill.classList.add("error");
      els.btnDownload.disabled = false;
      els.dlBtnLabel.textContent = "Retry Download";
      showError(payload.error, payload.message, payload.detail);
    }
  };

  function bindRadioGroup(selector, onSelect) {
    const buttons = document.querySelectorAll(selector);
    buttons.forEach((btn) => {
      btn.addEventListener("click", () => {
        if (btn.disabled) return;
        buttons.forEach((b) => {
          b.classList.remove("active");
          b.setAttribute("aria-checked", "false");
        });
        btn.classList.add("active");
        btn.setAttribute("aria-checked", "true");
        onSelect(btn);
        if (!state.isDownloading) resetDownloadUI();
      });
    });
  }

  function init() {
    updateHistoryBadge(loadHistory().length);

    if (window.KlipNative && window.KlipNative.getEngineInfo) {
      try {
        const info = JSON.parse(window.KlipNative.getEngineInfo());
        if (info.appVersion) state.appVersion = info.appVersion;
        if (info.ytDlpVersion) {
          const av = state.appVersion ? `v${state.appVersion} · ` : "";
          els.engineVersion.textContent = `${av}yt-dlp ${info.ytDlpVersion}`;
        }
      } catch {}
    }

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

    els.btnPaste.addEventListener("click", () => {
      hideError();
      const text = window.KlipNative ? window.KlipNative.getClipboardText() : "";
      if (!text) {
        showToast("Clipboard is empty");
        return;
      }
      els.urlInput.value = text;
      updateClearUrlBtn();
      showToast("Link pasted");
    });

    els.fetchForm.addEventListener("submit", (e) => {
      e.preventDefault();
      fetchInfo();
    });

    bindRadioGroup("#format-card .seg-btn", (btn) => {
      state.mode = btn.dataset.mode;
      renderQualityChips();
    });

    els.btnDownload.addEventListener("click", startDownload);
    els.btnCancelDl.addEventListener("click", () => {
      if (state.currentJobId && window.KlipNative && window.KlipNative.cancelDownload) {
        els.btnCancelDl.disabled = true;
        els.progressLabel.textContent = "Cancelling...";
        window.KlipNative.cancelDownload(state.currentJobId);
      }
    });
    els.btnOpenSaved.addEventListener("click", () => {
      if (state.lastSaved?.uri && window.KlipNative) {
        const ok = window.KlipNative.openFile(state.lastSaved.uri, state.lastSaved.mimeType || "*/*");
        if (!ok) showToast("No app found to open this file");
      }
    });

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

    els.btnUpdateYtDlp.addEventListener("click", () => {
      if (!window.KlipNative) return;
      els.btnUpdateYtDlp.disabled = true;
      els.btnUpdateYtDlp.textContent = "Updating...";
      window.KlipNative.updateYtDlp();
    });
  }

  init();
})();
