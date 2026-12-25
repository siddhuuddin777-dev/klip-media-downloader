package com.klip.downloader

import android.content.ClipboardManager
import android.content.Context
import android.webkit.JavascriptInterface
import android.webkit.WebView
import com.yausername.youtubedl_android.YoutubeDL
import com.yausername.youtubedl_android.YoutubeDLRequest
import com.yausername.youtubedl_android.mapper.VideoFormat
import com.yausername.youtubedl_android.mapper.VideoInfo
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.launch
import org.json.JSONArray
import org.json.JSONObject
import org.json.JSONTokener
import java.io.ByteArrayOutputStream
import java.io.File
import java.io.FileOutputStream
import java.io.InputStream
import java.lang.ref.WeakReference
import java.net.HttpURLConnection
import java.net.InetAddress
import java.net.URI
import java.net.URL
import java.util.Locale
import java.util.UUID
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicLong

class KlipBridge(
    private val context: Context,
    webView: WebView
) {
    private val webViewRef = WeakReference(webView)
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val activeCancelled = ConcurrentHashMap.newKeySet<String>()
    private val activeProcessIds = ConcurrentHashMap<String, String>()

    init {
        // Sweep orphaned temp job directories left behind if the app was force-stopped
        scope.launch {
            runCatching {
                val root = File(context.externalCacheDir ?: context.cacheDir, "klip_jobs")
                val cutoff = System.currentTimeMillis() - 3_600_000L
                root.listFiles()?.forEach { child ->
                    if (child.isDirectory && child.lastModified() < cutoff) {
                        child.deleteRecursively()
                    }
                }
            }
        }
        KlipApp.onEngineUpdated = { newVer ->
            emit(
                "update_result",
                JSONObject()
                    .put("ok", true)
                    .put("silent", true)
                    .put("version", newVer)
                    .put("message", "Engine updated (yt-dlp $newVer)")
            )
        }
    }

    fun dispose() {
        KlipApp.onEngineUpdated = null
        webViewRef.clear()
    }

    companion object {
        private val URL_EXTRACT_RE = Regex("""https?://[^\s<>"'\])]+""", RegexOption.IGNORE_CASE)
        private val LOGIN_REDIRECT_RE = Regex("""(/accounts/login|/login/?(?:\?|$)|/challenge/)""", RegexOption.IGNORE_CASE)
        private val IG_CANONICAL_RE = Regex(
            """https?://(?:www\.)?(?:instagram\.com|instagr\.am)/(?:reel|reels|p|tv)/([A-Za-z0-9_-]{8,18})""",
            RegexOption.IGNORE_CASE
        )
        private val IG_SHORTCODE_RE = Regex(
            """https?://(?:www\.)?(?:instagram\.com|instagr\.am)(?:/(?!share/)[^/?#]+)?/(?:reel|reels|p|tv)/([A-Za-z0-9_-]{5,24})""",
            RegexOption.IGNORE_CASE
        )
        private val IG_MEDIA_ID_RE = Regex("""media\?id=(\d{10,25})""", RegexOption.IGNORE_CASE)
        private val IG_JSON_SHORTCODE_RE = Regex(""""shortcode"\s*:\s*"([A-Za-z0-9_-]{8,15})"""")
        private val IG_RESERVED = setOf(
            "explore", "audio", "reels", "reel", "login", "accounts", "share",
            "stories", "create", "direct", "about", "developer", "legal", "privacy"
        )
        private const val IG_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"

        private val TRACKING_PARAMS = setOf(
            "igsh", "igshid", "fbclid", "utm_source", "utm_medium",
            "utm_campaign", "utm_term", "utm_content"
        )
        private val REDIRECT_HINTS = listOf(
            "instagram.com/share/", "instagr.am/", "facebook.com/share/", "fb.watch/",
            "vm.tiktok.com/", "vt.tiktok.com/", "t.co/", "bit.ly/",
            "tinyurl.com/", "youtu.be/", "pin.it/", "redd.it/", "x.com/i/"
        )
        private const val MOBILE_UA =
            "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
        private const val IG_IPHONE_UA =
            "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"
        private const val CURL_UA = "curl/8.5.0"
        private val SAFE_SELECTOR_RE = Regex("""^[A-Za-z0-9_.\-+/:=\[\]<> ,()]{1,256}$""")
        private val SKIP_EXTS = setOf("mhtml", "jpg", "jpeg", "png", "webp", "gif", "vtt", "srt", "ass", "ttml")
        private const val FB_BOT_UA = "facebookexternalhit/1.1"
    }

    private fun emit(event: String, payload: JSONObject) {
        val wv = webViewRef.get() ?: return
        val js = "window.__klipNativeEvent && window.__klipNativeEvent(${JSONObject.quote(event)}, ${payload});"
        wv.post {
            webViewRef.get()?.evaluateJavascript(js, null)
        }
    }

    private fun readUpTo(input: InputStream, maxBytes: Int): ByteArray {
        val out = ByteArrayOutputStream()
        val buf = ByteArray(8192)
        var total = 0
        while (total < maxBytes) {
            val n = input.read(buf, 0, minOf(buf.size, maxBytes - total))
            if (n <= 0) break
            out.write(buf, 0, n)
            total += n
        }
        return out.toByteArray()
    }

    /**
     * Zero-recursion O(n) JSON string field extractor.
     * Avoids Android ICU regex StackOverflowError on large (20KB+) contextJSON strings.
     */
    private fun extractJsonStringField(source: String, key: String): String? {
        val marker = "\"$key\""
        var idx = source.indexOf(marker)
        while (idx != -1) {
            var pos = idx + marker.length
            while (pos < source.length && source[pos].isWhitespace()) pos++
            if (pos < source.length && source[pos] == ':') {
                pos++
                while (pos < source.length && source[pos].isWhitespace()) pos++
                if (pos < source.length && source[pos] == '"') {
                    val start = pos
                    pos++
                    var escaped = false
                    while (pos < source.length) {
                        val c = source[pos]
                        if (escaped) {
                            escaped = false
                        } else if (c == '\\') {
                            escaped = true
                        } else if (c == '"') {
                            return source.substring(start, pos + 1)
                        }
                        pos++
                    }
                    return null
                }
            }
            idx = source.indexOf(marker, idx + marker.length)
        }
        return null
    }

    private fun pkToShortcode(pkStr: String): String? {
        var pk = pkStr.toBigIntegerOrNull() ?: return null
        if (pk <= java.math.BigInteger.ZERO) return null
        val base = java.math.BigInteger.valueOf(64L)
        val sb = StringBuilder()
        while (pk > java.math.BigInteger.ZERO) {
            val divRem = pk.divideAndRemainder(base)
            sb.append(IG_ALPHABET[divRem[1].toInt()])
            pk = divRem[0]
        }
        return sb.reverse().toString().takeIf { it.length >= 6 }
    }

    private fun unescapeJsonUrl(raw: String): String {
        return raw.replace("\\/", "/")
            .replace("\\u0026", "&")
            .replace("\\u0025", "%")
            .replace("&amp;", "&")
            .trim()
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
            // Allow yt-dlp to surface DNS/network errors cleanly
        }
        return null
    }

    private fun isInstagramUrl(url: String): Boolean {
        val host = runCatching { URI(url).host?.lowercase(Locale.US).orEmpty() }.getOrDefault("")
        return host == "instagram.com" || host.endsWith(".instagram.com") ||
            host == "instagr.am" || host.endsWith(".instagr.am")
    }

    private fun isYoutubeUrl(url: String): Boolean {
        val host = runCatching { URI(url).host?.lowercase(Locale.US).orEmpty() }.getOrDefault("")
        return host == "youtube.com" || host.endsWith(".youtube.com") || host == "youtu.be"
    }

    private fun extractInstagramShortcode(url: String): String? {
        val sc = IG_SHORTCODE_RE.find(url)?.groupValues?.get(1) ?: return null
        return if (sc.lowercase(Locale.US) in IG_RESERVED) null else sc
    }

    private fun extractCanonicalFromHtml(url: String, body: String): String? {
        if (!isInstagramUrl(url)) return null
        val pats = listOf(
            Regex("""<meta[^>]+property=["']og:url["'][^>]+content=["']([^"']+)["']""", RegexOption.IGNORE_CASE),
            Regex("""<meta[^>]+content=["']([^"']+)["'][^>]+property=["']og:url["']""", RegexOption.IGNORE_CASE),
            Regex("""<link[^>]+rel=["']canonical["'][^>]+href=["']([^"']+)["']""", RegexOption.IGNORE_CASE),
            Regex("""<meta[^>]+property=["']al:ios:url["'][^>]+content=["']([^"']+)["']""", RegexOption.IGNORE_CASE)
        )
        for (p in pats) {
            val m = p.find(body) ?: continue
            val cand = m.groupValues[1].replace("&amp;", "&").trim()
            val cm = IG_CANONICAL_RE.find(cand)
            if (cm != null && cm.groupValues[1].lowercase(Locale.US) !in IG_RESERVED) {
                return "https://www.instagram.com/reel/${cm.groupValues[1]}/"
            }
            val pkMatch = IG_MEDIA_ID_RE.find(cand)
            if (pkMatch != null) {
                val sc = pkToShortcode(pkMatch.groupValues[1])
                if (sc != null) return "https://www.instagram.com/reel/$sc/"
            }
        }
        val mediaIdBody = IG_MEDIA_ID_RE.find(body)
        if (mediaIdBody != null) {
            val sc = pkToShortcode(mediaIdBody.groupValues[1])
            if (sc != null) return "https://www.instagram.com/reel/$sc/"
        }
        IG_CANONICAL_RE.findAll(body).forEach { m ->
            val code = m.groupValues[1]
            if (code.lowercase(Locale.US) !in IG_RESERVED) {
                return "https://www.instagram.com/reel/$code/"
            }
        }
        IG_JSON_SHORTCODE_RE.findAll(body).forEach { m ->
            val code = m.groupValues[1]
            if (code.lowercase(Locale.US) !in IG_RESERVED) {
                return "https://www.instagram.com/reel/$code/"
            }
        }
        return null
    }

    private fun extractInstagramEmbed(pageUrl: String): SniffedResult? {
        val shortcode = extractInstagramShortcode(pageUrl) ?: return null
        val paths = listOf(
            "https://www.instagram.com/reel/$shortcode/embed/captioned/",
            "https://www.instagram.com/reel/$shortcode/embed/",
            "https://www.instagram.com/p/$shortcode/embed/captioned/",
            "https://www.instagram.com/p/$shortcode/embed/"
        )
        val uas = listOf(IG_IPHONE_UA, CURL_UA)

        for (embedUrl in paths) {
            for (ua in uas) {
                var conn: HttpURLConnection? = null
                try {
                    conn = (URL(embedUrl).openConnection() as HttpURLConnection).apply {
                        connectTimeout = 9000
                        readTimeout = 10000
                        instanceFollowRedirects = true
                        setRequestProperty("User-Agent", ua)
                        setRequestProperty("Accept", "text/html,application/xhtml+xml,*/*;q=0.8")
                        setRequestProperty("Accept-Language", "en-US,en;q=0.9")
                    }
                    if (conn.responseCode !in 200..299) continue
                    val body = String(conn.inputStream.use { readUpTo(it, 600_000) }, Charsets.UTF_8)
                    val parsed = parseInstagramEmbedHtml(body, pageUrl, ua)
                    if (parsed != null) return parsed
                } catch (e: SnifferException) {
                    throw e
                } catch (_: Throwable) {
                    continue
                } finally {
                    conn?.disconnect()
                }
            }
        }
        return null
    }

    private fun parseInstagramEmbedHtml(body: String, pageUrl: String, ua: String): SniffedResult? {
        // 1. Parse contextJSON via zero-recursion O(n) scanner (safe on 20KB+ payloads)
        val rawCtxJson = extractJsonStringField(body, "contextJSON")
        if (rawCtxJson != null) {
            try {
                val innerStr = JSONTokener(rawCtxJson).nextValue().toString()
                val root = JSONObject(innerStr)
                val ctx = root.optJSONObject("context")
                if (ctx?.optBoolean("copyright_blocked", false) == true) {
                    throw SnifferException(
                        "DRM_PROTECTED",
                        "This Instagram post is blocked due to copyright protection."
                    )
                }

                val media = root.optJSONObject("gql_data")?.optJSONObject("shortcode_media")
                if (media != null) {
                    var videoUrl = media.optString("video_url", "").takeIf { it.isNotBlank() && it != "null" }
                    var durationSec = media.optDouble("video_duration", -1.0).takeIf { it > 0.0 }
                    var dims = media.optJSONObject("dimensions")

                    if (videoUrl == null) {
                        val edges = media.optJSONObject("edge_sidecar_to_children")?.optJSONArray("edges")
                        if (edges != null) {
                            for (i in 0 until edges.length()) {
                                val node = edges.optJSONObject(i)?.optJSONObject("node") ?: continue
                                if (node.optBoolean("is_video", false)) {
                                    val c = node.optString("video_url", "")
                                    if (c.isNotBlank() && c != "null") {
                                        videoUrl = c
                                        dims = node.optJSONObject("dimensions") ?: dims
                                        if (durationSec == null) {
                                            durationSec = node.optDouble("video_duration", -1.0).takeIf { it > 0.0 }
                                        }
                                        break
                                    }
                                }
                            }
                        }
                    }

                    if (videoUrl == null && !media.optBoolean("is_video", true)) {
                        throw SnifferException(
                            "NO_STREAM_FOUND",
                            "This Instagram post is an image, not a downloadable video."
                        )
                    }

                    if (videoUrl != null && validateUrl(videoUrl) == null) {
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
                        val width = dims?.optInt("width", 0)?.takeIf { it > 0 }
                        val height = dims?.optInt("height", 0)?.takeIf { it > 0 }
                        return SniffedResult(
                            streamUrl = videoUrl,
                            streamType = "mp4",
                            title = title,
                            thumbnail = thumb,
                            platform = "Instagram",
                            referer = null,
                            finalPageUrl = pageUrl,
                            durationSec = durationSec,
                            userAgent = ua,
                            width = width,
                            height = height
                        )
                    }
                }
            } catch (e: SnifferException) {
                throw e
            } catch (_: Throwable) {
                // Fall through to raw field scan below
            }
        }

        // 2. Resilient fallback: scan escaped video_url string directly (no backtracking regex)
        val rawVideoField = extractJsonStringField(body, "video_url")
        if (rawVideoField != null) {
            val decoded = runCatching {
                unescapeJsonUrl(JSONTokener(rawVideoField).nextValue().toString())
            }.getOrNull()
            if (decoded != null && decoded.startsWith("http") && validateUrl(decoded) == null) {
                val thumbField = extractJsonStringField(body, "thumbnail_src")
                    ?: extractJsonStringField(body, "display_url")
                val thumb = thumbField?.let {
                    runCatching { unescapeJsonUrl(JSONTokener(it).nextValue().toString()) }.getOrNull()
                }
                return SniffedResult(
                    streamUrl = decoded,
                    streamType = "mp4",
                    title = "Instagram Reel",
                    thumbnail = thumb,
                    platform = "Instagram",
                    referer = null,
                    finalPageUrl = pageUrl,
                    userAgent = ua
                )
            }
        }
        return null
    }

    private fun resolveRedirects(rawUrl: String, maxHops: Int = 6): String {
        var current = stripTrackingParams(extractUrl(rawUrl))
        if (REDIRECT_HINTS.none { current.lowercase(Locale.US).contains(it) }) {
            return current
        }
        val uas = if (isInstagramUrl(current)) {
            listOf(IG_IPHONE_UA, CURL_UA, FB_BOT_UA)
        } else {
            listOf(MOBILE_UA)
        }

        for (ua in uas) {
            var candidate = current
            var resolved = false
            for (hop in 0 until maxHops) {
                var conn: HttpURLConnection? = null
                try {
                    conn = (URL(candidate).openConnection() as HttpURLConnection).apply {
                        instanceFollowRedirects = false
                        requestMethod = "GET"
                        connectTimeout = 7000
                        readTimeout = 8000
                        setRequestProperty("User-Agent", ua)
                        setRequestProperty("Accept", "text/html,application/xhtml+xml,*/*;q=0.8")
                        setRequestProperty("Accept-Language", "en-US,en;q=0.9")
                    }
                    val code = conn.responseCode
                    if (code in listOf(301, 302, 303, 307, 308)) {
                        val loc = conn.getHeaderField("Location") ?: break
                        val nextUrl = URI(candidate).resolve(loc).toString()
                        if (validateUrl(nextUrl) != null) break
                        if (nextUrl == candidate) break
                        candidate = nextUrl
                        if (extractInstagramShortcode(candidate) != null) {
                            resolved = true
                            break
                        }
                    } else if (code in 200..299 && isInstagramUrl(candidate) && candidate.lowercase(Locale.US).contains("/share/")) {
                        val body = String(conn.inputStream.use { readUpTo(it, 600_000) }, Charsets.UTF_8)
                        val canonical = extractCanonicalFromHtml(candidate, body)
                        if (canonical != null && validateUrl(canonical) == null) {
                            candidate = canonical
                            resolved = true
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
            if (resolved || candidate != current) {
                current = candidate
                if (extractInstagramShortcode(current) != null || !current.lowercase(Locale.US).contains("/share/")) {
                    break
                }
            }
        }
        return stripTrackingParams(current)
    }

    private fun downloadDirectHttp(
        streamUrl: String,
        destFile: File,
        userAgent: String,
        referer: String?,
        jobId: String,
        onProgress: (Double, String, String) -> Unit
    ): Boolean {
        var current = streamUrl
        var conn: HttpURLConnection? = null
        return try {
            var redirects = 0
            while (redirects < 5) {
                conn = (URL(current).openConnection() as HttpURLConnection).apply {
                    instanceFollowRedirects = false
                    connectTimeout = 12000
                    readTimeout = 25000
                    setRequestProperty("User-Agent", userAgent)
                    setRequestProperty("Accept", "*/*")
                    if (!referer.isNullOrBlank()) setRequestProperty("Referer", referer)
                }
                val code = conn.responseCode
                if (code in listOf(301, 302, 303, 307, 308)) {
                    val loc = conn.getHeaderField("Location") ?: return false
                    current = URI(current).resolve(loc).toString()
                    if (validateUrl(current) != null) return false
                    conn.disconnect()
                    conn = null
                    redirects++
                    continue
                }
                if (code !in 200..299) return false
                break
            }
            if (conn == null) return false
            val total = conn.contentLengthLong
            val startMs = System.currentTimeMillis()
            var lastEmitMs = -120L
            var copied = 0L

            conn.inputStream.use { input ->
                FileOutputStream(destFile).use { out ->
                    val buf = ByteArray(32 * 1024)
                    while (true) {
                        if (jobId in activeCancelled) return false
                        val n = input.read(buf)
                        if (n <= 0) break
                        out.write(buf, 0, n)
                        copied += n
                        val now = System.currentTimeMillis()
                        if (now - lastEmitMs >= 120L) {
                            lastEmitMs = now
                            val pct = if (total > 0) (copied * 100.0 / total).coerceIn(1.0, 99.0) else 35.0
                            val elapsedSec = ((now - startMs) / 1000.0).coerceAtLeast(0.1)
                            val speed = formatBytes((copied / elapsedSec).toLong()) + "/s"
                            val detail = if (total > 0) "${formatBytes(copied)} / ${formatBytes(total)} · $speed" else "${formatBytes(copied)} · $speed"
                            onProgress(pct, if (total > 0) "Downloading · ${pct.toInt()}%" else "Downloading...", detail)
                        }
                    }
                }
            }
            copied > 1024L
        } catch (_: Throwable) {
            false
        } finally {
            conn?.disconnect()
        }
    }

    private fun buildBaseYtDlpRequest(url: String, forceIpv4: Boolean = false, youtubeAltClient: Boolean = false): YoutubeDLRequest {
        return YoutubeDLRequest(url).apply {
            addOption("--ignore-config")
            addOption("--no-playlist")
            addOption("--no-mtime")
            addOption("--geo-bypass")
            addOption("--socket-timeout", "25")
            addOption("--retries", "4")
            addOption("--fragment-retries", "8")
            addOption("--extractor-retries", "3")
            addOption("--file-access-retries", "3")
            addOption("--concurrent-fragments", "4")
            if (forceIpv4) {
                addOption("--force-ipv4")
            }
            if (youtubeAltClient) {
                addOption("--extractor-args", "youtube:player_client=android_vr,ios,web_embedded,web")
            }
        }
    }

    private fun isNetworkOrTimeout(raw: String): Boolean {
        val lower = raw.lowercase(Locale.US)
        return listOf("timed out", "timeout", "connection", "unreachable", "network", "errno 101", "reset by peer").any { lower.contains(it) }
    }

    private fun sanitizeSelector(raw: String?): String? {
        val s = raw?.trim().orEmpty()
        return if (s.isNotEmpty() && SAFE_SELECTOR_RE.matches(s)) s else null
    }

    private fun resolutionTier(width: Int?, height: Int?): Int? {
        val w = width?.takeIf { it > 0 }
        val h = height?.takeIf { it > 0 }
        return when {
            w != null && h != null -> minOf(w, h)
            h != null -> h
            w != null -> w
            else -> null
        }
    }

    private fun resolutionLabel(tier: Int?, fallbackExt: String = "MP4"): String {
        if (tier == null || tier <= 0) return fallbackExt.uppercase(Locale.US)
        return when {
            tier >= 4320 -> "8K"
            tier == 2160 -> "4K"
            else -> "${tier}p"
        }
    }

    private fun friendlyVideoCodec(vcodec: String?): String? {
        val vc = vcodec?.lowercase(Locale.US)?.trim().orEmpty()
        if (vc.isEmpty() || vc == "none") return null
        return when {
            vc.startsWith("avc1") || vc.startsWith("avc3") || vc.startsWith("h264") -> "H.264"
            vc.startsWith("hev1") || vc.startsWith("hvc1") || vc.startsWith("hevc") || vc.startsWith("h265") -> "HEVC"
            vc.startsWith("vp09") || vc.startsWith("vp9") -> "VP9"
            vc.startsWith("vp8") -> "VP8"
            vc.startsWith("av01") || vc.startsWith("av1") -> "AV1"
            else -> vcodec!!.substringBefore('.').uppercase(Locale.US).take(8)
        }
    }

    private fun friendlyAudioFormat(ext: String?, acodec: String?): Pair<String, String> {
        val e = ext?.lowercase(Locale.US)?.trim().orEmpty()
        val ac = acodec?.lowercase(Locale.US)?.trim().orEmpty()
        return when {
            ac.startsWith("opus") -> "opus" to "Opus"
            ac.startsWith("mp4a") || ac.startsWith("aac") || e == "m4a" || e == "aac" -> "m4a" to "M4A"
            ac.startsWith("mp3") || e == "mp3" -> "mp3" to "MP3"
            ac.startsWith("flac") || e == "flac" -> "flac" to "FLAC"
            ac.startsWith("vorbis") || e == "ogg" -> "ogg" to "OGG"
            e == "wav" || ac.startsWith("pcm") -> "wav" to "WAV"
            e == "webm" -> if (ac.contains("opus")) "opus" to "Opus" else "webm" to "WebM"
            e in setOf("mp4", "mkv", "mov", "ts") -> "m4a" to "M4A"
            e.isNotEmpty() -> e to e.uppercase(Locale.US)
            else -> "m4a" to "M4A"
        }
    }

    private fun estimateSizeBytes(f: VideoFormat, durationSec: Int): Long? {
        val exact = f.fileSize.takeIf { it > 0L } ?: f.fileSizeApproximate.takeIf { it > 0L }
        if (exact != null) return exact
        val br = f.tbr.takeIf { it > 0 } ?: f.abr.takeIf { it > 0 } ?: return null
        return if (durationSec > 0) (br * 1000.0 / 8.0 * durationSec).toLong() else null
    }

    private fun buildFormatSummaryForSingleMp4(
        streamUrl: String,
        width: Int? = null,
        height: Int? = null,
        streamType: String = "mp4"
    ): JSONObject {
        val tier = resolutionTier(width, height)
        val vLabel = resolutionLabel(tier, if (streamType == "hls") "MP4" else streamType)
        val vDetails = mutableListOf<String>()
        if (width != null && height != null && width > 0 && height > 0) vDetails.add("${width}×${height}")
        vDetails.add(if (streamType == "hls") "HLS · MP4" else "MP4")

        val videoArr = JSONArray().put(
            JSONObject()
                .put("id", if (tier != null) "direct-$tier" else "direct-mp4")
                .put("label", vLabel)
                .put("height", tier ?: JSONObject.NULL)
                .put("width", width ?: JSONObject.NULL)
                .put("actual_height", height ?: JSONObject.NULL)
                .put("ext", "mp4")
                .put("has_audio", true)
                .put("stream_url", streamUrl)
                .put("detail", vDetails.joinToString(" · "))
        )
        val audioArr = JSONArray().put(
            JSONObject()
                .put("id", "direct-a-m4a")
                .put("label", "M4A")
                .put("ext", "m4a")
                .put("codec", "M4A")
                .put("stream_url", streamUrl)
                .put("is_muxed", true)
                .put("detail", "M4A · From video")
        )
        return JSONObject()
            .put("video_options", videoArr)
            .put("audio_options", audioArr)
    }

    private data class RankedVideo(val score: List<Long>, val json: JSONObject)
    private data class RankedAudio(val score: List<Long>, val bitrate: Int, val codec: String, val id: String, val json: JSONObject)

    private fun buildFormatSummaryFromYtDlp(info: VideoInfo): JSONObject {
        val formats = info.formats.orEmpty()
        val durationSec = info.duration.takeIf { it > 0 } ?: 0
        val allIds = formats.mapNotNull { it.formatId?.trim() }.toSet()

        val videoByTier = sortedMapOf<Int, RankedVideo>()
        var dimensionlessVideo: RankedVideo? = null
        val audioDedicated = HashMap<Pair<String, Int>, RankedAudio>()
        val audioMuxed = HashMap<Pair<String, Int>, RankedAudio>()

        for (f in formats) {
            val ext = f.ext?.lowercase(Locale.US)?.trim().orEmpty()
            val note = f.formatNote?.lowercase(Locale.US).orEmpty()
            if (ext in SKIP_EXTS || note.contains("storyboard")) continue

            val fid = f.formatId?.trim().orEmpty()
            val vcRaw = f.vcodec
            val acRaw = f.acodec
            val vc = vcRaw?.lowercase(Locale.US)?.trim().orEmpty()
            val ac = acRaw?.lowercase(Locale.US)?.trim().orEmpty()
            val w = f.width.takeIf { it > 0 }
            val h = f.height.takeIf { it > 0 }
            val audioOnlyExt = ext in setOf("m4a", "mp3", "opus", "ogg", "flac", "wav", "aac")
            val hasVideo = (vcRaw != null && vc != "none") || (vcRaw == null && (w != null || h != null) && !audioOnlyExt)
            val hasAudio = acRaw != null && ac != "none"
            val fps = f.fps.takeIf { it > 0 }
            val tbr = f.tbr.takeIf { it > 0 } ?: 0
            val abrRaw = f.abr.takeIf { it > 0 } ?: 0
            val abr = if (abrRaw > 0) abrRaw else if (!hasVideo && tbr > 0) tbr else 0
            val sizeEst = estimateSizeBytes(f, durationSec)
            val hasRealSize = if (f.fileSize > 0L || f.fileSizeApproximate > 0L) 1L else 0L
            val isHls = f.manifestUrl?.lowercase(Locale.US)?.contains(".m3u8") == true ||
                f.url?.lowercase(Locale.US)?.contains(".m3u8") == true

            if (hasVideo) {
                val tier = resolutionTier(w, h)
                val vCodecLabel = friendlyVideoCodec(vc)
                val isMp4 = if (ext == "mp4") 1L else 0L
                val isH264 = if (vCodecLabel == "H.264") 1L else 0L
                val notSizelessHls = if (isHls && hasRealSize == 0L) 0L else 1L
                val score = listOf(isMp4, isH264, notSizelessHls, (fps ?: 0).toLong(), tbr.toLong(), sizeEst ?: 0L)

                val selector = when {
                    fid.isEmpty() -> JSONObject.NULL
                    hasAudio -> fid
                    else -> "$fid+bestaudio[ext=m4a]/$fid+bestaudio/$fid"
                }
                val fallbackSel = if (tier != null) {
                    "bestvideo[height=$tier]+bestaudio/" +
                        "bestvideo[width=$tier][height>=$tier]+bestaudio/" +
                        "best[height=$tier]/best[width=$tier][height>=$tier]"
                } else {
                    JSONObject.NULL
                }

                val details = mutableListOf<String>()
                if (w != null && h != null) details.add("${w}×${h}")
                details.add(if (ext == "mp4") "MP4" else ext.uppercase(Locale.US).ifEmpty { "MP4" })
                if (vCodecLabel != null) details.add(vCodecLabel)
                if (fps != null && fps >= 50) details.add("${fps}fps")
                if (sizeEst != null) details.add("~${formatBytes(sizeEst)}")

                val vJson = JSONObject()
                    .put("id", fid.ifEmpty { "v-${tier ?: "src"}" })
                    .put("label", resolutionLabel(tier, ext.ifEmpty { "mp4" }))
                    .put("height", tier ?: JSONObject.NULL)
                    .put("width", w ?: JSONObject.NULL)
                    .put("actual_height", h ?: JSONObject.NULL)
                    .put("fps", fps ?: JSONObject.NULL)
                    .put("ext", "mp4")
                    .put("codec", vCodecLabel ?: JSONObject.NULL)
                    .put("has_audio", hasAudio)
                    .put("selector", selector)
                    .put("fallback_selector", fallbackSel)
                    .put("filesize", sizeEst ?: JSONObject.NULL)
                    .put("detail", details.joinToString(" · "))

                if (tier != null) {
                    val prev = videoByTier[tier]
                    if (prev == null || compareScore(score, prev.score) > 0) {
                        videoByTier[tier] = RankedVideo(score, vJson)
                    }
                } else {
                    val prev = dimensionlessVideo
                    if (prev == null || compareScore(score, prev.score) > 0) {
                        dimensionlessVideo = RankedVideo(score, vJson)
                    }
                }
            }

            val isAudioOnly = !hasVideo && !(acRaw == null && abr <= 0 && ext == "mp4")
            if (isAudioOnly || (hasVideo && hasAudio)) {
                if (isAudioOnly && fid.endsWith("-drc") && fid.removeSuffix("-drc") in allIds) continue
                val isDrc = if (fid.endsWith("-drc") || note.contains("drc")) 1L else 0L
                val (targetExt, codecLabel) = friendlyAudioFormat(ext, ac)
                val br = if (isAudioOnly) abr.takeIf { it > 0 } else abrRaw.takeIf { it > 0 }
                val key = targetExt to (br ?: 0)
                val aScore = listOf(1L - isDrc, hasRealSize, if (isHls && hasRealSize == 0L) 0L else 1L, (br ?: 0).toLong())

                val details = mutableListOf(codecLabel)
                if (br != null) details.add("$br kbps")
                if (sizeEst != null && isAudioOnly) details.add("~${formatBytes(sizeEst)}")
                else if (!isAudioOnly) details.add("From video")

                val aJson = JSONObject()
                    .put("id", fid.ifEmpty { "a-$targetExt-${br ?: 0}" })
                    .put("label", if (br != null) "$br kbps · $codecLabel" else codecLabel)
                    .put("bitrate", br ?: JSONObject.NULL)
                    .put("ext", targetExt)
                    .put("codec", codecLabel)
                    .put("selector", fid.ifEmpty { JSONObject.NULL })
                    .put("fallback_selector", "bestaudio[ext=$targetExt]/bestaudio")
                    .put("filesize", if (isAudioOnly && sizeEst != null) sizeEst else JSONObject.NULL)
                    .put("is_muxed", !isAudioOnly)
                    .put("detail", details.joinToString(" · "))

                val bucket = if (isAudioOnly) audioDedicated else audioMuxed
                val prev = bucket[key]
                if (prev == null || compareScore(aScore, prev.score) > 0) {
                    bucket[key] = RankedAudio(aScore, br ?: 0, codecLabel, fid, aJson)
                }
            }
        }

        val videoArr = JSONArray()
        if (videoByTier.isNotEmpty()) {
            videoByTier.values.forEach { videoArr.put(it.json) }
        } else if (dimensionlessVideo != null) {
            videoArr.put(dimensionlessVideo.json)
        } else if (info.width > 0 || info.height > 0 || !info.ext.isNullOrBlank()) {
            val tier = resolutionTier(info.width.takeIf { it > 0 }, info.height.takeIf { it > 0 })
            val fid = info.formatId?.takeIf { it.isNotBlank() }
            videoArr.put(
                JSONObject()
                    .put("id", fid ?: "direct")
                    .put("label", resolutionLabel(tier, info.ext ?: "mp4"))
                    .put("height", tier ?: JSONObject.NULL)
                    .put("ext", "mp4")
                    .put("has_audio", true)
                    .put("selector", fid ?: JSONObject.NULL)
                    .put("detail", if (info.width > 0 && info.height > 0) "${info.width}×${info.height} · MP4" else "MP4")
            )
        }

        val chosenAudio = if (audioDedicated.isNotEmpty()) audioDedicated else audioMuxed
        val audioArr = JSONArray()
        chosenAudio.values
            .sortedWith(compareBy({ it.bitrate }, { it.codec }, { it.id }))
            .forEach { audioArr.put(it.json) }

        return JSONObject()
            .put("video_options", videoArr)
            .put("audio_options", audioArr)
    }

    private fun compareScore(a: List<Long>, b: List<Long>): Int {
        for (i in 0 until minOf(a.size, b.size)) {
            if (a[i] != b[i]) return a[i].compareTo(b[i])
        }
        return 0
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
        obj.put("appVersion", "1.2.4")
        obj.put("platform", "android")
        return obj.toString()
    }

    @JavascriptInterface
    fun openFile(uriString: String, mimeType: String): Boolean {
        return MediaSaver.openSavedMedia(context, uriString, mimeType)
    }

    @JavascriptInterface
    fun cancelDownload(jobId: String) {
        activeCancelled.add(jobId)
        val pid = activeProcessIds[jobId] ?: jobId
        runCatching { YoutubeDL.getInstance().destroyProcessById(pid) }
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
                val (status, ver) = KlipApp.updateYtDlpSafely(context)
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

            // Fast path for Instagram: try public SSR /embed/captioned/ FIRST (<1s, zero 429, no Python startup)
            if (isInstagramUrl(resolvedUrl) && extractInstagramShortcode(resolvedUrl) != null) {
                try {
                    val ig = extractInstagramEmbed(resolvedUrl)
                    if (ig != null) {
                        val igFormats = buildFormatSummaryForSingleMp4(ig.streamUrl, ig.width, ig.height, "mp4")
                        val payload = JSONObject().apply {
                            put("requestId", requestId)
                            put("url", resolvedUrl)
                            put("stream_url", ig.streamUrl)
                            put("referer", JSONObject.NULL)
                            put("user_agent", ig.userAgent ?: IG_IPHONE_UA)
                            put("title", ig.title)
                            put("thumbnail", ig.thumbnail ?: JSONObject.NULL)
                            put("duration", ig.durationSec ?: JSONObject.NULL)
                            put("duration_text", ig.durationSec?.let { formatDuration(it.toLong()) } ?: JSONObject.NULL)
                            put("platform", "Instagram")
                            put("extractor", "yt-dlp")
                            put("stream_type", "mp4")
                            put("uploader", JSONObject.NULL)
                            put("formats", igFormats)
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
                } catch (_: Throwable) {
                    // Continue cleanly to yt-dlp
                }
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

            // Primary yt-dlp extraction (with automatic IPv4 / YouTube alternate client retry)
            var ytCode: String
            var ytMsg: String
            var ytDetail: String
            val attempts = buildList {
                add(false to false)
                if (isYoutubeUrl(resolvedUrl)) add(false to true)
                add(true to isYoutubeUrl(resolvedUrl))
            }

            var lastErr = ""
            var succeeded = false
            for ((forceIpv4, ytAlt) in attempts) {
                try {
                    val req = buildBaseYtDlpRequest(resolvedUrl, forceIpv4 = forceIpv4, youtubeAltClient = ytAlt)
                    val info = YoutubeDL.getInstance().getInfo(req)
                    val durationSec = info.duration.takeIf { it > 0 }
                    val formatsJson = buildFormatSummaryFromYtDlp(info)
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
                        put("formats", formatsJson)
                    }
                    emit("info_ok", payload)
                    succeeded = true
                    break
                } catch (e: Throwable) {
                    lastErr = (e.message ?: e.toString()).replace(Regex("^ERROR:\\s*"), "").trim().take(220)
                    val shouldRetry = (isNetworkOrTimeout(lastErr) && !forceIpv4) ||
                        (isYoutubeUrl(resolvedUrl) && !ytAlt)
                    if (!shouldRetry) break
                }
            }
            if (succeeded) return@launch

            val classified = classifyError(lastErr, defaultCode = "FETCH_FAILED")
            ytCode = classified.first
            ytMsg = classified.second
            ytDetail = lastErr

            if (ytCode == "DRM_PROTECTED" || ytCode == "GEO_RESTRICTED" || ytCode == "NOT_FOUND") {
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

            // Fallback: Offscreen WebView stream sniffer (also resolves JS redirects on /share/ links)
            val snifferUrl = if (isInstagramUrl(resolvedUrl) && extractInstagramShortcode(resolvedUrl) != null) {
                "https://www.instagram.com/reel/${extractInstagramShortcode(resolvedUrl)}/embed/captioned/"
            } else {
                resolvedUrl
            }
            try {
                val sniffed = StreamSniffer.sniff(
                    context = context,
                    pageUrl = snifferUrl,
                    useIphoneUa = isInstagramUrl(snifferUrl)
                )
                val sniffedFormats = sniffed.formatsJson
                    ?: buildFormatSummaryForSingleMp4(sniffed.streamUrl, sniffed.width, sniffed.height, sniffed.streamType)
                val payload = JSONObject().apply {
                    put("requestId", requestId)
                    put("url", sniffed.finalPageUrl ?: resolvedUrl)
                    put("stream_url", sniffed.streamUrl)
                    put("referer", sniffed.referer ?: JSONObject.NULL)
                    put("user_agent", sniffed.userAgent ?: JSONObject.NULL)
                    put("title", sniffed.title)
                    put("thumbnail", sniffed.thumbnail ?: JSONObject.NULL)
                    put("duration", sniffed.durationSec ?: JSONObject.NULL)
                    put("duration_text", sniffed.durationSec?.let { formatDuration(it.toLong()) } ?: JSONObject.NULL)
                    put("platform", sniffed.platform)
                    put("extractor", "sniffer")
                    put("stream_type", sniffed.streamType)
                    put("uploader", JSONObject.NULL)
                    put("formats", sniffedFormats)
                }
                emit("info_ok", payload)
            } catch (e: SnifferException) {
                val redirUrl = e.finalPageUrl
                if (redirUrl != null && isInstagramUrl(redirUrl) && extractInstagramShortcode(redirUrl) != null) {
                    val rescued = runCatching { extractInstagramEmbed(redirUrl) }.getOrNull()
                    if (rescued != null) {
                        val igFormats = buildFormatSummaryForSingleMp4(rescued.streamUrl, rescued.width, rescued.height, "mp4")
                        emit(
                            "info_ok",
                            JSONObject()
                                .put("requestId", requestId)
                                .put("url", redirUrl)
                                .put("stream_url", rescued.streamUrl)
                                .put("referer", JSONObject.NULL)
                                .put("user_agent", rescued.userAgent ?: IG_IPHONE_UA)
                                .put("title", rescued.title)
                                .put("thumbnail", rescued.thumbnail ?: JSONObject.NULL)
                                .put("duration", rescued.durationSec ?: JSONObject.NULL)
                                .put("duration_text", rescued.durationSec?.let { formatDuration(it.toLong()) } ?: JSONObject.NULL)
                                .put("platform", "Instagram")
                                .put("extractor", "yt-dlp")
                                .put("stream_type", "mp4")
                                .put("uploader", JSONObject.NULL)
                                .put("formats", igFormats)
                        )
                        return@launch
                    }
                }
                emit(
                    "info_error",
                    JSONObject()
                        .put("requestId", requestId)
                        .put("error", if (ytCode == "PRIVATE_OR_AUTH") ytCode else e.code)
                        .put("message", if (ytCode == "PRIVATE_OR_AUTH") ytMsg else e.message)
                        .put("detail", ytDetail)
                )
            } catch (_: Throwable) {
                emit(
                    "info_error",
                    JSONObject()
                        .put("requestId", requestId)
                        .put("error", ytCode)
                        .put("message", ytMsg)
                        .put("detail", ytDetail)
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
            val userAgent = reqJson.optString("userAgent", "").takeIf { it.isNotBlank() && it != "null" }
            val titleHint = reqJson.optString("title", "media").ifBlank { "media" }
            val mode = reqJson.optString("mode", "video")
            val quality = reqJson.optString("quality", "")
            val audioFormatRaw = reqJson.optString("audio_format", "m4a").lowercase(Locale.US).trim().removePrefix(".")
            val audioFormat = if (audioFormatRaw in setOf("m4a", "mp3", "opus", "ogg", "flac", "wav", "aac", "webm")) audioFormatRaw else "m4a"
            val bitrate = reqJson.optString("bitrate", "").trim()
            val formatId = sanitizeSelector(reqJson.optString("format_id", "").takeIf { it != "null" })
            val formatSelector = sanitizeSelector(reqJson.optString("format_selector", "").takeIf { it != "null" })
            val fallbackSelector = sanitizeSelector(reqJson.optString("fallback_selector", "").takeIf { it != "null" })
            val requestedLabel = reqJson.optString("format_label", "").takeIf { it.isNotBlank() && it != "null" }?.trim()?.take(48)
            val isMuxedAudio = reqJson.optBoolean("is_muxed_audio", false)
            val targetRaw = streamUrl ?: rawUrl

            val validationError = validateUrl(targetRaw)
            if (validationError != null) {
                emit(
                    "download_error",
                    JSONObject().put("jobId", jobId).put("error", "INVALID_URL").put("message", validationError)
                )
                return@launch
            }

            val baseTmp = context.externalCacheDir ?: context.cacheDir
            val jobDir = File(baseTmp, "klip_jobs/$jobId").apply { mkdirs() }
            val targetExt = if (mode == "audio") audioFormat else "mp4"
            val formatLabel = when {
                requestedLabel != null -> if (mode == "audio" || requestedLabel.uppercase(Locale.US).contains("MP4")) requestedLabel else "MP4 · $requestedLabel"
                mode == "audio" -> if (bitrate.isNotEmpty()) "$bitrate kbps · ${audioFormat.uppercase(Locale.US)}" else audioFormat.uppercase(Locale.US)
                quality.toIntOrNull() != null -> "MP4 · ${resolutionLabel(quality.toInt())}"
                else -> "MP4"
            }

            val emitProgress: (Double, String, String) -> Unit = { pct, phase, detail ->
                emit(
                    "download_progress",
                    JSONObject()
                        .put("jobId", jobId)
                        .put("progress", pct)
                        .put("phase", phase)
                        .put("detail", detail)
                )
            }

            try {
                // Fast direct HTTP path for exact progressive MP4 streams (instant Instagram Reel downloads!)
                val isDirectMp4 = streamUrl != null &&
                    mode == "video" &&
                    (streamUrl.lowercase(Locale.US).contains(".mp4") || isInstagramUrl(rawUrl)) &&
                    !streamUrl.lowercase(Locale.US).contains(".m3u8")

                if (isDirectMp4 && streamUrl != null) {
                    emitProgress(5.0, "Downloading video...", "")
                    val directFile = File(jobDir, "output.mp4")
                    var ok = downloadDirectHttp(
                        streamUrl = streamUrl,
                        destFile = directFile,
                        userAgent = userAgent ?: IG_IPHONE_UA,
                        referer = referer,
                        jobId = jobId,
                        onProgress = emitProgress
                    )

                    // If CDN signature expired, refresh Instagram embed once and retry directly
                    if (!ok && jobId !in activeCancelled && isInstagramUrl(rawUrl)) {
                        val fresh = runCatching { extractInstagramEmbed(rawUrl) }.getOrNull()
                        if (fresh != null) {
                            ok = downloadDirectHttp(
                                streamUrl = fresh.streamUrl,
                                destFile = directFile,
                                userAgent = fresh.userAgent ?: IG_IPHONE_UA,
                                referer = fresh.referer,
                                jobId = jobId,
                                onProgress = emitProgress
                            )
                        }
                    }

                    if (jobId in activeCancelled) {
                        emit("download_cancelled", JSONObject().put("jobId", jobId))
                        return@launch
                    }

                    if (ok && directFile.exists() && directFile.length() > 1024L) {
                        val cleanFileName = MediaSaver.sanitizeFileName(titleHint, "mp4")
                        val saved = MediaSaver.saveToDownloads(context, directFile, cleanFileName)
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
                        return@launch
                    }
                    directFile.delete()
                }

                // Engine path (yt-dlp + bundled QuickJS + bundled FFmpeg 7.1.1)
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

                val targetUrl = streamUrl ?: resolveRedirects(targetRaw)
                val lastEmitMs = AtomicLong(0L)
                val lastPhase = AtomicBoolean(false)
                emitProgress(6.0, "Starting yt-dlp engine...", "")

                val attempts = buildList {
                    add(false to false)
                    if (isYoutubeUrl(targetUrl)) add(false to true)
                    add(true to isYoutubeUrl(targetUrl))
                }

                var lastErr = ""
                var ydlSucceeded = false
                var currentTarget = targetUrl
                var currentUa = userAgent
                var igRefreshedOnce = false

                for ((attemptIdx, pair) in attempts.withIndex()) {
                    val (forceIpv4, ytAlt) = pair
                    val processId = "${jobId}_$attemptIdx"
                    activeProcessIds[jobId] = processId
                    try {
                        val ydlReq = buildBaseYtDlpRequest(currentTarget, forceIpv4 = forceIpv4, youtubeAltClient = ytAlt).apply {
                            addOption("-o", "${jobDir.absolutePath}/output.%(ext)s")
                            if (!referer.isNullOrBlank()) addOption("--referer", referer)
                            val uaSnap = currentUa
                            if (!uaSnap.isNullOrBlank()) addOption("--user-agent", uaSnap)
                            if (mode == "audio") {
                                if (streamUrl == null) {
                                    val audioSel = when {
                                        ytAlt && fallbackSelector != null -> fallbackSelector
                                        formatSelector != null -> formatSelector
                                        formatId != null -> formatId
                                        else -> "bestaudio/best"
                                    }
                                    addOption("-f", audioSel)
                                }
                                if (streamUrl != null || isMuxedAudio || audioFormat in setOf("opus", "mp3")) {
                                    addOption("-x")
                                    addOption("--audio-format", audioFormat)
                                    if ((streamUrl != null || isMuxedAudio) && bitrate.toIntOrNull() != null) {
                                        addOption("--audio-quality", "${bitrate}K")
                                    }
                                }
                            } else {
                                if (streamUrl == null) {
                                    val fmt = when {
                                        ytAlt && fallbackSelector != null -> fallbackSelector
                                        formatSelector != null -> formatSelector
                                        formatId != null -> "$formatId+bestaudio[ext=m4a]/$formatId+bestaudio/$formatId"
                                        quality.toIntOrNull() != null -> {
                                            val h = quality.toInt()
                                            val maxLong = (h * 16 / 9) + 16
                                            "bestvideo[height=$h][ext=mp4]+bestaudio[ext=m4a]/" +
                                                "bestvideo[width=$h][height<=$maxLong][ext=mp4]+bestaudio[ext=m4a]/" +
                                                "bestvideo[height=$h]+bestaudio/" +
                                                "bestvideo[width=$h][height<=$maxLong]+bestaudio/" +
                                                "best[height=$h][ext=mp4]/best[height=$h]/" +
                                                "bestvideo[height<=$h]+bestaudio/best"
                                        }
                                        else -> "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best[ext=mp4]/best"
                                    }
                                    addOption("-f", fmt)
                                }
                                addOption("--merge-output-format", "mp4")
                            }
                        }

                        YoutubeDL.getInstance().execute(ydlReq, processId) { progress, etaInSeconds, line ->
                            val pct = progress.coerceIn(0f, 99f)
                            val isMerging = line.contains("Merger", ignoreCase = true) ||
                                line.contains("ExtractAudio", ignoreCase = true) ||
                                line.contains("ffmpeg", ignoreCase = true)
                            val now = System.currentTimeMillis()
                            val phaseChanged = isMerging && lastPhase.compareAndSet(false, true)
                            if (!phaseChanged && pct < 99f && now - lastEmitMs.get() < 140L) return@execute
                            lastEmitMs.set(now)

                            val phase = when {
                                isMerging -> "Merging with FFmpeg..."
                                pct > 0f -> "Downloading · ${pct.toInt()}%"
                                else -> "Extracting media..."
                            }
                            val etaText = if (etaInSeconds > 0) "ETA ${formatDuration(etaInSeconds)}" else ""
                            emitProgress(pct.toDouble(), phase, etaText)
                        }
                        ydlSucceeded = true
                        break
                    } catch (e: Throwable) {
                        if (activeCancelled.remove(jobId)) {
                            emit("download_cancelled", JSONObject().put("jobId", jobId))
                            return@launch
                        }
                        lastErr = (e.message ?: e.toString()).replace(Regex("^ERROR:\\s*"), "").trim().take(220)

                        // Refresh expired Instagram CDN signature once (supports audio mode too!)
                        if (!igRefreshedOnce && isInstagramUrl(rawUrl) && attemptIdx < attempts.lastIndex) {
                            val fresh = runCatching { extractInstagramEmbed(rawUrl) }.getOrNull()
                            if (fresh != null) {
                                igRefreshedOnce = true
                                currentTarget = fresh.streamUrl
                                currentUa = fresh.userAgent ?: IG_IPHONE_UA
                                continue
                            }
                        }

                        val shouldRetry = (isNetworkOrTimeout(lastErr) && !forceIpv4) ||
                            (isYoutubeUrl(currentTarget) && !ytAlt) ||
                            (fallbackSelector != null && lastErr.lowercase(Locale.US).contains("format") && !ytAlt)
                        if (!shouldRetry) break
                    }
                }

                // Final Instagram rescue: if yt-dlp failed on video mode, grab embed MP4 directly
                if (!ydlSucceeded && mode == "video" && isInstagramUrl(rawUrl)) {
                    emitProgress(20.0, "Switching to direct Instagram stream...", "")
                    val fresh = runCatching { extractInstagramEmbed(rawUrl) }.getOrNull()
                    if (fresh != null) {
                        val rescueFile = File(jobDir, "output.mp4")
                        val ok = downloadDirectHttp(
                            streamUrl = fresh.streamUrl,
                            destFile = rescueFile,
                            userAgent = fresh.userAgent ?: IG_IPHONE_UA,
                            referer = fresh.referer,
                            jobId = jobId,
                            onProgress = emitProgress
                        )
                        if (ok && rescueFile.exists() && rescueFile.length() > 1024L) {
                            ydlSucceeded = true
                        }
                    }
                }

                // Final Instagram audio rescue if CDN signature expired before single-attempt loop
                if (!ydlSucceeded && mode == "audio" && isInstagramUrl(rawUrl) && !igRefreshedOnce) {
                    val fresh = runCatching { extractInstagramEmbed(rawUrl) }.getOrNull()
                    if (fresh != null) {
                        val rescuePid = "${jobId}_audio"
                        activeProcessIds[jobId] = rescuePid
                        runCatching {
                            val audioReq = buildBaseYtDlpRequest(fresh.streamUrl, forceIpv4 = true).apply {
                                addOption("-o", "${jobDir.absolutePath}/output.%(ext)s")
                                addOption("--user-agent", fresh.userAgent ?: IG_IPHONE_UA)
                                addOption("-x")
                                addOption("--audio-format", audioFormat)
                                if (bitrate.toIntOrNull() != null) addOption("--audio-quality", "${bitrate}K")
                            }
                            YoutubeDL.getInstance().execute(audioReq, rescuePid) { p, _, _ ->
                                emitProgress(p.toDouble().coerceIn(5.0, 99.0), "Extracting audio...", "")
                            }
                            ydlSucceeded = true
                        }
                    }
                }

                if (!ydlSucceeded) {
                    val (code, msg) = classifyError(lastErr, defaultCode = "DOWNLOAD_FAILED")
                    emit(
                        "download_error",
                        JSONObject()
                            .put("jobId", jobId)
                            .put("error", code)
                            .put("message", msg)
                            .put("detail", lastErr)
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
                if (activeCancelled.remove(jobId)) {
                    emit("download_cancelled", JSONObject().put("jobId", jobId))
                    return@launch
                }
                val rawErr = (e.message ?: e.toString()).replace(Regex("^ERROR:\\s*"), "").trim().take(220)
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
                activeCancelled.remove(jobId)
                activeProcessIds.remove(jobId)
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
                "pornhub" -> "PornHub"
                "xvideos" -> "XVideos"
                "xnxx" -> "XNXX"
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
