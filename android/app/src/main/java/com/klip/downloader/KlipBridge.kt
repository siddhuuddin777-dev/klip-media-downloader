package com.klip.downloader

import android.content.ClipboardManager
import android.content.Context
import android.webkit.JavascriptInterface
import android.webkit.WebView
import com.yausername.youtubedl_android.YoutubeDL
import com.yausername.youtubedl_android.YoutubeDLRequest
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.launch
import org.json.JSONObject
import java.io.File
import java.net.HttpURLConnection
import java.net.InetAddress
import java.net.URI
import java.net.URL
import java.util.Locale
import java.util.UUID
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicLong

class KlipBridge(
    private val context: Context,
    private val webView: WebView
) {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val activeCancelled = HashSet<String>()

    companion object {
        private val URL_EXTRACT_RE = Regex("""https?://[^\s<>"'\])]+""", RegexOption.IGNORE_CASE)
        private val LOGIN_REDIRECT_RE = Regex("""(/accounts/login|/login/?(?:\?|$)|/challenge/)""", RegexOption.IGNORE_CASE)
        private val IG_CANONICAL_RE = Regex(
            """https?://(?:www\.)?instagram\.com/(?:reel|reels|p|tv)/([A-Za-z0-9_-]{5,})""",
            RegexOption.IGNORE_CASE
        )
        private val IG_SHORTCODE_RE = Regex(
            """https?://(?:www\.)?instagram\.com(?:/(?!share/)[^/?#]+)?/(?:reel|reels|p|tv)/([A-Za-z0-9_-]{5,})""",
            RegexOption.IGNORE_CASE
        )
        private val TRACKING_PARAMS = setOf(
            "igsh", "igshid", "fbclid", "utm_source", "utm_medium",
            "utm_campaign", "utm_term", "utm_content"
        )
        private val REDIRECT_HINTS = listOf(
            "instagram.com/share/", "facebook.com/share/", "fb.watch/",
            "vm.tiktok.com/", "vt.tiktok.com/", "t.co/", "bit.ly/",
            "tinyurl.com/", "youtu.be/", "pin.it/", "redd.it/", "x.com/i/"
        )
        private const val MOBILE_UA =
            "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
        private const val IG_EMBED_UA =
            "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"
    }

    private fun emit(event: String, payload: JSONObject) {
        val js = "window.__klipNativeEvent && window.__klipNativeEvent(${JSONObject.quote(event)}, ${payload});"
        webView.post {
            webView.evaluateJavascript(js, null)
        }
    }

    private fun extractUrl(raw: String): String {
        val trimmed = raw.trim()
        val match = URL_EXTRACT_RE.find(trimmed)
        return match?.value?.trimEnd('.', ',', ';', '!', '?') ?: trimmed
    }

    private fun stripTrackingParams(rawUrl: String): String {
        return try {
            val uri = URI(rawUrl)
            val query = uri.rawQuery ?: return rawUrl
            val kept = query.split("&").filter { pair ->
                val key = pair.substringBefore("=").lowercase(Locale.US)
                key.isNotEmpty() && key !in TRACKING_PARAMS
            }
            val newQuery = if (kept.isEmpty()) null else kept.joinToString("&")
            URI(uri.scheme, uri.authority, uri.path, newQuery, uri.fragment).toString()
        } catch (_: Throwable) {
            rawUrl
        }
    }

    private fun isBlockedAddress(addr: InetAddress): Boolean {
        return addr.isAnyLocalAddress ||
            addr.isLoopbackAddress ||
            addr.isSiteLocalAddress ||
            addr.isLinkLocalAddress ||
            addr.isMulticastAddress
    }

    private fun validateUrl(rawUrl: String): String? {
        val url = extractUrl(rawUrl)
        if (url.isBlank()) return "Please paste a valid http:// or https:// media URL."
        val uri = runCatching { URI(url) }.getOrNull()
            ?: return "That link looks malformed — check it and try again."
        val scheme = uri.scheme?.lowercase(Locale.US).orEmpty()
        if (scheme != "http" && scheme != "https") {
            return "Only public http:// and https:// links are supported."
        }
        val host = uri.host?.lowercase(Locale.US)?.trimEnd('.').orEmpty()
        if (host.isBlank()) return "Please include a full domain name."
        if (host == "localhost" || host == "localhost.localdomain" || host.endsWith(".local")) {
            return "Local or internal network addresses cannot be accessed."
        }
        try {
            val addrs = InetAddress.getAllByName(host)
            if (addrs.any { isBlockedAddress(it) }) {
                return "Private or internal IP addresses cannot be accessed."
            }
        } catch (_: Throwable) {
            // Allow yt-dlp to handle transient DNS errors with a friendly message
        }
        return null
    }

    private fun isInstagramUrl(url: String): Boolean {
        val host = runCatching { URI(url).host?.lowercase(Locale.US).orEmpty() }.getOrDefault("")
        return host == "instagram.com" || host.endsWith(".instagram.com")
    }

    private fun extractCanonicalFromHtml(url: String, body: String): String? {
        if (!url.lowercase(Locale.US).contains("instagram.com/share/")) return null
        val pats = listOf(
            Regex("""<meta[^>]+property=["']og:url["'][^>]+content=["']([^"']+)["']""", RegexOption.IGNORE_CASE),
            Regex("""<meta[^>]+content=["']([^"']+)["'][^>]+property=["']og:url["']""", RegexOption.IGNORE_CASE),
            Regex("""<link[^>]+rel=["']canonical["'][^>]+href=["']([^"']+)["']""", RegexOption.IGNORE_CASE)
        )
        for (p in pats) {
            val m = p.find(body) ?: continue
            val cand = m.groupValues[1].replace("&amp;", "&").trim()
            val cm = IG_CANONICAL_RE.find(cand)
            if (cm != null) return "https://www.instagram.com/reel/${cm.groupValues[1]}/"
        }
        val cm = IG_CANONICAL_RE.find(body)
        return cm?.let { "https://www.instagram.com/reel/${it.groupValues[1]}/" }
    }

    private fun extractInstagramEmbed(pageUrl: String): SniffedResult? {
        val shortcode = IG_SHORTCODE_RE.find(pageUrl)?.groupValues?.get(1) ?: return null
        var body = ""
        for (kind in listOf("reel", "p")) {
            var conn: HttpURLConnection? = null
            try {
                val embedUrl = "https://www.instagram.com/$kind/$shortcode/embed/captioned/"
                conn = (URL(embedUrl).openConnection() as HttpURLConnection).apply {
                    connectTimeout = 10000
                    readTimeout = 10000
                    instanceFollowRedirects = true
                    setRequestProperty("User-Agent", IG_EMBED_UA)
                    setRequestProperty("Accept", "text/html,application/xhtml+xml,*/*;q=0.8")
                    setRequestProperty("Accept-Language", "en-US,en;q=0.9")
                }
                if (conn.responseCode in 200..299) {
                    val candidate = conn.inputStream.bufferedReader(Charsets.UTF_8).use { it.readText() }
                    if (candidate.contains("\"contextJSON\"")) {
                        body = candidate
                        break
                    }
                }
            } catch (_: Throwable) {
                continue
            } finally {
                conn?.disconnect()
            }
        }
        if (body.isEmpty()) return null

        val match = Regex(""""contextJSON"\s*:\s*("(?:[^"\\]|\\.)*")""").find(body) ?: return null
        val root = try {
            val innerStr = org.json.JSONTokener(match.groupValues[1]).nextValue().toString()
            JSONObject(innerStr)
        } catch (_: Throwable) {
            return null
        }

        val ctx = root.optJSONObject("context")
        if (ctx?.optBoolean("copyright_blocked", false) == true) {
            throw SnifferException(
                "DRM_PROTECTED",
                "This Instagram post is blocked due to copyright protection."
            )
        }

        val media = root.optJSONObject("gql_data")?.optJSONObject("shortcode_media") ?: return null
        var videoUrl = media.optString("video_url", "").takeIf { it.isNotBlank() && it != "null" }
        if (videoUrl == null) {
            val edges = media.optJSONObject("edge_sidecar_to_children")?.optJSONArray("edges")
            if (edges != null) {
                for (i in 0 until edges.length()) {
                    val node = edges.optJSONObject(i)?.optJSONObject("node") ?: continue
                    if (node.optBoolean("is_video", false)) {
                        val candidate = node.optString("video_url", "")
                        if (candidate.isNotBlank() && candidate != "null") {
                            videoUrl = candidate
                            break
                        }
                    }
                }
            }
        }

        if (videoUrl == null) {
            if (!media.optBoolean("is_video", true)) {
                throw SnifferException(
                    "NO_STREAM_FOUND",
                    "This Instagram post is an image, not a downloadable video."
                )
            }
            return null
        }

        if (validateUrl(videoUrl) != null) return null
        val thumb = media.optString("thumbnail_src", "")
            .ifBlank { media.optString("display_url", "") }
            .takeIf { it.isNotBlank() && it != "null" }
        val owner = media.optJSONObject("owner")?.optString("username", "").orEmpty()
        val caption = media.optJSONObject("edge_media_to_caption")
            ?.optJSONArray("edges")
            ?.optJSONObject(0)
            ?.optJSONObject("node")
            ?.optString("text", "")
            .orEmpty()
        val firstLine = caption.lineSequence().map { it.trim() }.firstOrNull { it.isNotEmpty() }.orEmpty()
        val title = when {
            firstLine.isNotEmpty() -> firstLine.take(90)
            owner.isNotEmpty() -> "Instagram Reel by @$owner"
            else -> "Instagram Reel"
        }

        return SniffedResult(
            streamUrl = videoUrl,
            streamType = "mp4",
            title = title,
            thumbnail = thumb,
            platform = "Instagram",
            referer = null,
            finalPageUrl = pageUrl
        )
    }

    private fun resolveRedirects(rawUrl: String, maxHops: Int = 6): String {
        var current = stripTrackingParams(extractUrl(rawUrl))
        if (REDIRECT_HINTS.none { current.lowercase(Locale.US).contains(it) }) {
            return current
        }
        for (i in 0 until maxHops) {
            var conn: HttpURLConnection? = null
            try {
                val ua = if (isInstagramUrl(current)) IG_EMBED_UA else MOBILE_UA
                conn = (URL(current).openConnection() as HttpURLConnection).apply {
                    instanceFollowRedirects = false
                    requestMethod = "GET"
                    connectTimeout = 7000
                    readTimeout = 7000
                    setRequestProperty("User-Agent", ua)
                    setRequestProperty("Accept", "text/html,application/xhtml+xml,*/*;q=0.8")
                }
                val code = conn.responseCode
                if (code in listOf(301, 302, 303, 307, 308)) {
                    val loc = conn.getHeaderField("Location") ?: break
                    val nextUrl = URI(current).resolve(loc).toString()
                    if (validateUrl(nextUrl) != null) break
                    if (nextUrl == current) break
                    current = nextUrl
                } else if (code in 200..299 && current.lowercase(Locale.US).contains("instagram.com/share/")) {
                    val buf = ByteArray(262144)
                    val read = conn.inputStream.use { it.read(buf) }
                    if (read > 0) {
                        val canonical = extractCanonicalFromHtml(current, String(buf, 0, read, Charsets.UTF_8))
                        if (canonical != null && validateUrl(canonical) == null) {
                            current = canonical
                        }
                    }
                    break
                } else {
                    break
                }
            } catch (_: Throwable) {
                break
            } finally {
                conn?.disconnect()
            }
        }
        return stripTrackingParams(current)
    }

    @JavascriptInterface
    fun isNative(): Boolean = true

    @JavascriptInterface
    fun getClipboardText(): String {
        val cm = context.getSystemService(Context.CLIPBOARD_SERVICE) as? ClipboardManager
        val clip = cm?.primaryClip
        if (clip != null && clip.itemCount > 0) {
            return extractUrl(clip.getItemAt(0).coerceToText(context)?.toString().orEmpty())
        }
        return ""
    }

    @JavascriptInterface
    fun getEngineInfo(): String {
        val obj = JSONObject()
        val version = runCatching { YoutubeDL.getInstance().version(context) }.getOrNull() ?: "bundled"
        obj.put("ytDlpVersion", version)
        obj.put("platform", "android")
        return obj.toString()
    }

    @JavascriptInterface
    fun openFile(uriString: String, mimeType: String): Boolean {
        return MediaSaver.openSavedMedia(context, uriString, mimeType)
    }

    @JavascriptInterface
    fun cancelDownload(jobId: String) {
        synchronized(activeCancelled) { activeCancelled.add(jobId) }
        runCatching { YoutubeDL.getInstance().destroyProcessById(jobId) }
    }

    @JavascriptInterface
    fun updateYtDlp() {
        scope.launch {
            val init = KlipApp.awaitEngine()
            if (init.isFailure) {
                emit(
                    "update_result",
                    JSONObject()
                        .put("ok", false)
                        .put("message", "Engine is still initializing or failed to load.")
                )
                return@launch
            }
            try {
                val status = YoutubeDL.getInstance()
                    .updateYoutubeDL(context, YoutubeDL.UpdateChannel.STABLE)
                val ver = runCatching { YoutubeDL.getInstance().version(context) }.getOrNull() ?: ""
                val msg = when (status) {
                    YoutubeDL.UpdateStatus.DONE -> "yt-dlp updated ($ver)"
                    YoutubeDL.UpdateStatus.ALREADY_UP_TO_DATE -> "yt-dlp is up to date ($ver)"
                    else -> "yt-dlp check finished"
                }
                emit("update_result", JSONObject().put("ok", true).put("message", msg).put("version", ver))
            } catch (_: Throwable) {
                emit(
                    "update_result",
                    JSONObject()
                        .put("ok", false)
                        .put("message", "Could not update yt-dlp right now. Check your connection.")
                )
            }
        }
    }

    @JavascriptInterface
    fun fetchInfo(requestId: String, rawUrl: String) {
        scope.launch {
            val cleaned = extractUrl(rawUrl)
            val validationError = validateUrl(cleaned)
            if (validationError != null) {
                emit(
                    "info_error",
                    JSONObject()
                        .put("requestId", requestId)
                        .put("error", "INVALID_URL")
                        .put("message", validationError)
                )
                return@launch
            }

            val resolvedUrl = resolveRedirects(cleaned)
            if (LOGIN_REDIRECT_RE.containsMatchIn(resolvedUrl)) {
                emit(
                    "info_error",
                    JSONObject()
                        .put("requestId", requestId)
                        .put("error", "PRIVATE_OR_AUTH")
                        .put("message", "This link redirects to a sign-in page and cannot be accessed publicly.")
                )
                return@launch
            }

            val init = KlipApp.awaitEngine()
            if (init.isFailure) {
                emit(
                    "info_error",
                    JSONObject()
                        .put("requestId", requestId)
                        .put("error", "MISSING_DEPENDENCY")
                        .put("message", "Failed to initialize bundled yt-dlp / FFmpeg engine.")
                )
                return@launch
            }

            // Step 1: Primary extraction with bundled yt-dlp
            var ytCode = ""
            var ytMsg = ""
            var ytDetail = ""
            try {
                val req = YoutubeDLRequest(resolvedUrl).apply {
                    addOption("--no-playlist")
                    addOption("--socket-timeout", "20")
                }
                val info = YoutubeDL.getInstance().getInfo(req)
                val durationSec = info.duration.takeIf { it > 0 }
                val payload = JSONObject().apply {
                    put("requestId", requestId)
                    put("url", resolvedUrl)
                    put("title", info.title?.takeIf { it.isNotBlank() } ?: "Untitled Media")
                    put("thumbnail", info.thumbnail ?: JSONObject.NULL)
                    put("duration", durationSec ?: JSONObject.NULL)
                    put("duration_text", durationSec?.let { formatDuration(it.toLong()) } ?: JSONObject.NULL)
                    put("platform", friendlyPlatform(info.extractorKey ?: info.extractor, resolvedUrl))
                    put("extractor", "yt-dlp")
                    put("stream_type", info.ext?.lowercase(Locale.US) ?: "media")
                    put("uploader", info.uploader ?: JSONObject.NULL)
                }
                emit("info_ok", payload)
                return@launch
            } catch (e: Throwable) {
                val rawErr = (e.message ?: e.toString()).replace(Regex("^ERROR:\\s*"), "").trim().take(200)
                val (code, msg) = classifyError(rawErr, defaultCode = "FETCH_FAILED")
                ytCode = code
                ytMsg = msg
                ytDetail = rawErr
                if (code == "DRM_PROTECTED" || code == "GEO_RESTRICTED" || code == "NOT_FOUND") {
                    emit(
                        "info_error",
                        JSONObject()
                            .put("requestId", requestId)
                            .put("error", code)
                            .put("message", msg)
                            .put("detail", ytDetail)
                    )
                    return@launch
                }
            }

            // Step 1b: Public Instagram /embed/captioned/ fallback
            if (isInstagramUrl(resolvedUrl)) {
                try {
                    val ig = extractInstagramEmbed(resolvedUrl)
                    if (ig != null) {
                        val payload = JSONObject().apply {
                            put("requestId", requestId)
                            put("url", resolvedUrl)
                            put("stream_url", ig.streamUrl)
                            put("referer", JSONObject.NULL)
                            put("title", ig.title)
                            put("thumbnail", ig.thumbnail ?: JSONObject.NULL)
                            put("duration", JSONObject.NULL)
                            put("duration_text", JSONObject.NULL)
                            put("platform", "Instagram")
                            put("extractor", "yt-dlp")
                            put("stream_type", "mp4")
                            put("uploader", JSONObject.NULL)
                        }
                        emit("info_ok", payload)
                        return@launch
                    }
                } catch (e: SnifferException) {
                    emit(
                        "info_error",
                        JSONObject()
                            .put("requestId", requestId)
                            .put("error", e.code)
                            .put("message", e.message)
                    )
                    return@launch
                }
            }

            val allowSniffer = ytCode == "UNSUPPORTED_URL" || ytCode == "FETCH_FAILED" || ytCode == "DOWNLOAD_FAILED"
            if (!allowSniffer) {
                emit(
                    "info_error",
                    JSONObject()
                        .put("requestId", requestId)
                        .put("error", ytCode)
                        .put("message", ytMsg)
                        .put("detail", ytDetail)
                )
                return@launch
            }

            // Step 2: Offscreen WebView stream sniffer fallback
            try {
                val sniffed = StreamSniffer.sniff(context, resolvedUrl)
                val payload = JSONObject().apply {
                    put("requestId", requestId)
                    put("url", sniffed.finalPageUrl ?: resolvedUrl)
                    put("stream_url", sniffed.streamUrl)
                    put("referer", sniffed.referer ?: JSONObject.NULL)
                    put("title", sniffed.title)
                    put("thumbnail", sniffed.thumbnail ?: JSONObject.NULL)
                    put("duration", JSONObject.NULL)
                    put("duration_text", JSONObject.NULL)
                    put("platform", sniffed.platform)
                    put("extractor", "sniffer")
                    put("stream_type", sniffed.streamType)
                    put("uploader", JSONObject.NULL)
                }
                emit("info_ok", payload)
            } catch (e: SnifferException) {
                emit(
                    "info_error",
                    JSONObject()
                        .put("requestId", requestId)
                        .put("error", e.code)
                        .put("message", e.message)
                )
            } catch (_: Throwable) {
                emit(
                    "info_error",
                    JSONObject()
                        .put("requestId", requestId)
                        .put("error", "NO_STREAM_FOUND")
                        .put("message", "No publicly accessible, non-DRM media stream was found.")
                )
            }
        }
    }

    @JavascriptInterface
    fun startDownload(payloadJson: String) {
        scope.launch {
            val reqJson = runCatching { JSONObject(payloadJson) }.getOrNull() ?: return@launch
            val jobId = reqJson.optString("jobId", UUID.randomUUID().toString().take(12))
            val rawUrl = reqJson.optString("url", "").trim()
            val streamUrl = reqJson.optString("streamUrl", "").takeIf { it.isNotBlank() && it != "null" }
            val referer = reqJson.optString("referer", "").takeIf { it.isNotBlank() && it != "null" }
            val titleHint = reqJson.optString("title", "media").ifBlank { "media" }
            val mode = reqJson.optString("mode", "video")
            val quality = reqJson.optString("quality", "720")
            val audioFormat = reqJson.optString("audio_format", "mp3")
            val bitrate = reqJson.optString("bitrate", "320")
            val targetRaw = streamUrl ?: rawUrl

            val validationError = validateUrl(targetRaw)
            if (validationError != null) {
                emit(
                    "download_error",
                    JSONObject().put("jobId", jobId).put("error", "INVALID_URL").put("message", validationError)
                )
                return@launch
            }

            val targetUrl = if (streamUrl != null) {
                streamUrl
            } else {
                val resolved = resolveRedirects(targetRaw)
                if (isInstagramUrl(resolved)) {
                    runCatching { extractInstagramEmbed(resolved)?.streamUrl }.getOrNull() ?: resolved
                } else {
                    resolved
                }
            }
            val init = KlipApp.awaitEngine()
            if (init.isFailure) {
                emit(
                    "download_error",
                    JSONObject()
                        .put("jobId", jobId)
                        .put("error", "MISSING_DEPENDENCY")
                        .put("message", "Bundled yt-dlp / FFmpeg engine failed to initialize.")
                )
                return@launch
            }

            val baseTmp = context.externalCacheDir ?: context.cacheDir
            val jobDir = File(baseTmp, "klip_jobs/$jobId").apply { mkdirs() }
            val targetExt = if (mode == "audio") audioFormat else "mp4"
            val formatLabel = if (mode == "audio") {
                "${audioFormat.uppercase(Locale.US)} · ${bitrate}k"
            } else {
                if (quality == "best") "MP4 · Best" else "MP4 · ${quality}p"
            }

            val lastEmitMs = AtomicLong(0L)
            val lastPhase = AtomicBoolean(false)

            emit(
                "download_progress",
                JSONObject()
                    .put("jobId", jobId)
                    .put("progress", 5)
                    .put("phase", "Starting bundled yt-dlp...")
            )

            try {
                val ydlReq = YoutubeDLRequest(targetUrl).apply {
                    addOption("--no-playlist")
                    addOption("--no-mtime")
                    addOption("-o", "${jobDir.absolutePath}/output.%(ext)s")
                    if (!referer.isNullOrBlank()) {
                        addOption("--referer", referer)
                    }
                    if (mode == "audio") {
                        addOption("-f", "bestaudio/best")
                        addOption("-x")
                        addOption("--audio-format", audioFormat)
                        addOption("--audio-quality", "${bitrate}K")
                    } else {
                        val fmt = if (quality == "best") {
                            "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best[ext=mp4]/best"
                        } else {
                            val h = quality.toIntOrNull() ?: 720
                            val maxLong = (h * 16 / 9) + 16
                            "bestvideo[height<=$h][ext=mp4]+bestaudio[ext=m4a]/" +
                                "bestvideo[width<=$h][height<=$maxLong][ext=mp4]+bestaudio[ext=m4a]/" +
                                "bestvideo[height<=$h]+bestaudio/" +
                                "bestvideo[width<=$h][height<=$maxLong]+bestaudio/" +
                                "best[height<=$h][ext=mp4]/best[height<=$h]/" +
                                "best[width<=$h][height<=$maxLong]/" +
                                "bestvideo+bestaudio/best"
                        }
                        addOption("-f", fmt)
                        addOption("--merge-output-format", "mp4")
                    }
                }

                YoutubeDL.getInstance().execute(ydlReq, jobId) { progress, etaInSeconds, line ->
                    val pct = progress.coerceIn(0f, 99f)
                    val isMerging = line.contains("Merger", ignoreCase = true) ||
                        line.contains("ExtractAudio", ignoreCase = true) ||
                        line.contains("ffmpeg", ignoreCase = true)
                    val now = System.currentTimeMillis()
                    val phaseChanged = isMerging && lastPhase.compareAndSet(false, true)
                    // Throttle UI updates to avoid flooding WebView thread during large downloads
                    if (!phaseChanged && pct < 99f && now - lastEmitMs.get() < 140L) {
                        return@execute
                    }
                    lastEmitMs.set(now)

                    val phase = when {
                        isMerging -> "Merging with FFmpeg..."
                        pct > 0f -> "Downloading · ${pct.toInt()}%"
                        else -> "Extracting media..."
                    }
                    val etaText = if (etaInSeconds > 0) "ETA ${formatDuration(etaInSeconds)}" else ""
                    emit(
                        "download_progress",
                        JSONObject()
                            .put("jobId", jobId)
                            .put("progress", pct.toDouble())
                            .put("phase", phase)
                            .put("detail", etaText)
                    )
                }

                val wasCancelled = synchronized(activeCancelled) { activeCancelled.remove(jobId) }
                if (wasCancelled) {
                    emit(
                        "download_cancelled",
                        JSONObject().put("jobId", jobId)
                    )
                    return@launch
                }

                val files = jobDir.listFiles()?.filter { it.isFile && !it.name.endsWith(".part") && !it.name.endsWith(".ytdl") }.orEmpty()
                val resultFile = files.firstOrNull { it.extension.equals(targetExt, ignoreCase = true) }
                    ?: files.maxByOrNull { it.length() }
                    ?: throw IllegalStateException("Download finished but no output file was created.")

                if (resultFile.length() <= 0L) {
                    throw IllegalStateException("Output file was empty.")
                }

                val finalExt = resultFile.extension.ifBlank { targetExt }
                val cleanFileName = MediaSaver.sanitizeFileName(titleHint, finalExt)
                val saved = MediaSaver.saveToDownloads(context, resultFile, cleanFileName)

                emit(
                    "download_complete",
                    JSONObject()
                        .put("jobId", jobId)
                        .put("title", titleHint)
                        .put("filename", saved.displayName)
                        .put("formatLabel", formatLabel)
                        .put("sizeText", formatBytes(saved.sizeBytes))
                        .put("locationLabel", saved.locationLabel)
                        .put("uri", saved.uri?.toString() ?: "")
                        .put("mimeType", saved.mimeType)
                )
            } catch (e: Throwable) {
                val wasCancelled = synchronized(activeCancelled) { activeCancelled.remove(jobId) }
                if (wasCancelled) {
                    emit("download_cancelled", JSONObject().put("jobId", jobId))
                    return@launch
                }
                val rawErr = (e.message ?: e.toString()).replace(Regex("^ERROR:\\s*"), "").trim().take(200)
                val (code, msg) = classifyError(rawErr, defaultCode = "DOWNLOAD_FAILED")
                emit(
                    "download_error",
                    JSONObject()
                        .put("jobId", jobId)
                        .put("error", code)
                        .put("message", msg)
                        .put("detail", rawErr)
                )
            } finally {
                synchronized(activeCancelled) { activeCancelled.remove(jobId) }
                runCatching { jobDir.deleteRecursively() }
            }
        }
    }

    private fun classifyError(raw: String, defaultCode: String): Pair<String, String> {
        val lower = raw.lowercase(Locale.US)
        return when {
            Regex("drm|widevine|playready|fairplay|encrypted|sample-aes|protected").containsMatchIn(lower) ->
                "DRM_PROTECTED" to "This media is DRM-protected and cannot be downloaded."
            Regex("not available in your country|geo-?restrict").containsMatchIn(lower) ->
                "GEO_RESTRICTED" to "This media is restricted in your region."
            Regex("there'?s no video in this post|no video could be found|not a video|only images|image post").containsMatchIn(lower) ->
                "NO_STREAM_FOUND" to "No downloadable video or audio was found in this post."
            Regex("private video|sign in|login required|members-only|age-restricted|403|forbidden|401|paywall|rate-?limit|empty media response|requested content is not available|challenge_required|checkpoint|too many requests|429").containsMatchIn(lower) ->
                "PRIVATE_OR_AUTH" to "This media requires sign-in, is rate-limited by the platform, or is private."
            Regex("unavailable|removed|deleted|not found|404|does not exist|page isn'?t available").containsMatchIn(lower) ->
                "NOT_FOUND" to "This media could not be found — it may have been deleted."
            Regex("unsupported url|no suitable extractor|no video formats found|unable to extract|failed to parse json|expecting value").containsMatchIn(lower) ->
                "UNSUPPORTED_URL" to "Direct extractor did not recognize this URL."
            Regex("timed out|timeout").containsMatchIn(lower) ->
                "TIMEOUT" to "The source took too long to respond. Please try again."
            Regex("connection|ssl|network|unreachable|502|503|504").containsMatchIn(lower) ->
                "NETWORK_ERROR" to "A network error occurred while reaching the media host."
            else ->
                defaultCode to "Unable to process this link. Make sure it is a public, non-DRM media URL."
        }
    }

    private fun friendlyPlatform(raw: String?, url: String): String {
        val key = raw?.substringBefore(':')?.replace('_', ' ')?.trim()?.lowercase(Locale.US).orEmpty()
        if (key.isNotEmpty() && key != "generic" && key != "html5") {
            return when (key) {
                "youtube" -> "YouTube"
                "vimeo" -> "Vimeo"
                "dailymotion" -> "Dailymotion"
                "twitter", "x" -> "X / Twitter"
                "tiktok" -> "TikTok"
                "instagram" -> "Instagram"
                "reddit" -> "Reddit"
                "twitch" -> "Twitch"
                "soundcloud" -> "SoundCloud"
                "bandcamp" -> "Bandcamp"
                "facebook" -> "Facebook"
                "streamable" -> "Streamable"
                "archiveorg" -> "Internet Archive"
                "bilibili" -> "Bilibili"
                "peertube" -> "PeerTube"
                else -> key.replaceFirstChar { it.uppercaseChar() }
            }
        }
        return runCatching { URI(url).host?.removePrefix("www.")?.lowercase(Locale.US) }
            .getOrNull().orEmpty().ifEmpty { "Web" }
    }

    private fun formatDuration(seconds: Long): String {
        val h = seconds / 3600
        val m = (seconds % 3600) / 60
        val s = seconds % 60
        return if (h > 0) String.format(Locale.US, "%d:%02d:%02d", h, m, s)
        else String.format(Locale.US, "%d:%02d", m, s)
    }

    private fun formatBytes(bytes: Long): String {
        if (bytes <= 0L) return "—"
        val units = arrayOf("B", "KB", "MB", "GB")
        var v = bytes.toDouble()
        var idx = 0
        while (v >= 1024 && idx < units.lastIndex) {
            v /= 1024
            idx++
        }
        return if (idx == 0) String.format(Locale.US, "%.0f %s", v, units[idx])
        else String.format(Locale.US, "%.1f %s", v, units[idx])
    }
}
