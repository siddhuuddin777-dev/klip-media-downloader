package com.klip.downloader

import android.annotation.SuppressLint
import android.content.Context
import android.os.Handler
import android.os.Looper
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.net.HttpURLConnection
import java.net.URI
import java.net.URL
import java.util.Locale
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.atomic.AtomicBoolean

data class SniffedResult(
    val streamUrl: String,
    val streamType: String, // "hls", "mp4", "dash"
    val title: String,
    val thumbnail: String?,
    val platform: String,
    val referer: String?,
    val finalPageUrl: String? = null,
    val durationSec: Double? = null,
    val userAgent: String? = null,
    val width: Int? = null,
    val height: Int? = null,
    val formatsJson: JSONObject? = null
)

class SnifferException(
    val code: String,
    override val message: String,
    val finalPageUrl: String? = null
) : Exception(message)

/**
 * Fallback stream sniffer using an offscreen WebView to detect direct, publicly
 * accessible, non-DRM .mp4, .m3u8, or .mpd streams from network traffic, DOM tags,
 * meta tags, and inline player JSON (never performing network I/O on main thread).
 */
object StreamSniffer {

    private val STREAM_EXT = Regex("""\.(mp4|m3u8|mpd)(?:$|\?|#)""", RegexOption.IGNORE_CASE)
    private val LOGIN_REDIRECT_RE = Regex("""(/accounts/login|/login/?(?:\?|$)|/challenge/)""", RegexOption.IGNORE_CASE)
    private val AD_HINTS = listOf(
        "doubleclick.net", "googlesyndication.com", "googleadservices.com",
        "adnxs.com", "amazon-adsystem.com", "taboola.com", "outbrain.com",
        "moatads.com", "scorecardresearch.com", "exoclick.com", "trafficjunky.net",
        "popads.net", "juicyads.com", "tsyndicate.com"
    )
    private val PREVIEW_PATH_HINTS = listOf(
        "/preview/", "_preview.", "thumb_video", "trailer_thumb",
        "/thumbs/", "/sprites/", "storyboard", "hover_video", "teaser_thumb"
    )
    private val DRM_HINTS = listOf(
        "widevine", "playready", "fairplay", "streamingkeydelivery",
        "/drm/", "license-server", "getlicense", "acquirelicense"
    )
    private val DRM_MANIFEST_HINTS = listOf(
        "method=sample-aes",
        "com.apple.streamingkeydelivery",
        "edef8ba9-79d6-4ace-a3c8-27dcd51d21ed",
        "9a04f079-9840-4286-ab92-e65be0885f95",
        "94ce86fb-07ff-4f43-adb8-93d2fa968ca2",
        "urn:mpeg:dash:mp4protection:2011",
        "cenc:default_kid"
    )

    private const val MOBILE_UA =
        "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
    private const val IPHONE_UA =
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"

    private data class Candidate(
        val score: Int,
        val streamType: String,
        val url: String,
        val referer: String?
    )

    private data class RawScan(
        val candidates: List<Candidate>,
        val drmDetected: Boolean,
        val title: String,
        val thumbnail: String?,
        val currentUrl: String
    )

    private fun readUpTo(input: java.io.InputStream, maxBytes: Int): ByteArray {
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

    private fun fetchManifest(manifestUrl: String, referer: String?, ua: String): String? {
        var conn: HttpURLConnection? = null
        return try {
            conn = (URL(manifestUrl).openConnection() as HttpURLConnection).apply {
                connectTimeout = 5000
                readTimeout = 6000
                instanceFollowRedirects = true
                setRequestProperty("User-Agent", ua)
                if (!referer.isNullOrBlank()) setRequestProperty("Referer", referer)
            }
            if (conn.responseCode in 200..299) {
                val bytes = conn.inputStream.use { readUpTo(it, 262_144) }
                if (bytes.isNotEmpty()) String(bytes, Charsets.UTF_8) else null
            } else {
                null
            }
        } catch (_: Throwable) {
            null
        } finally {
            conn?.disconnect()
        }
    }

    private fun manifestTextHasDrm(text: String): Boolean {
        val sample = text.lowercase(Locale.US)
        return DRM_MANIFEST_HINTS.any { sample.contains(it) }
    }

    @SuppressLint("SetJavaScriptEnabled")
    suspend fun sniff(
        context: Context,
        pageUrl: String,
        timeoutMs: Long = 16_000L,
        useIphoneUa: Boolean = false
    ): SniffedResult {
        val ua = if (useIphoneUa) IPHONE_UA else MOBILE_UA
        val mainHandler = Handler(Looper.getMainLooper())
        val deferred = CompletableDeferred<RawScan>()
        val candidates = CopyOnWriteArrayList<Candidate>()
        val seen = HashSet<String>()
        val drmDetected = AtomicBoolean(false)
        val finished = AtomicBoolean(false)
        val earlyFinishScheduled = AtomicBoolean(false)
        val pageFinishedScheduled = AtomicBoolean(false)
        var webView: WebView? = null

        fun isAdOrPreview(url: String): Boolean {
            val lower = url.lowercase(Locale.US)
            val uri = runCatching { URI(lower) }.getOrNull()
            val host = uri?.host.orEmpty()
            if (AD_HINTS.any { host.contains(it) }) return true
            val path = uri?.path.orEmpty()
            if (PREVIEW_PATH_HINTS.any { path.contains(it) }) return true
            return false
        }

        fun recordCandidate(rawUrl: String, referer: String?, bonusScore: Int = 0) {
            val clean = rawUrl.replace("\\/", "/").replace("\\u0026", "&").replace("&amp;", "&").trim()
            if (clean.isBlank()) return
            val lower = clean.lowercase(Locale.US)
            if (!lower.startsWith("http://") && !lower.startsWith("https://")) return
            if (isAdOrPreview(lower)) return
            if (DRM_HINTS.any { lower.contains(it) }) {
                drmDetected.set(true)
                return
            }
            val match = STREAM_EXT.find(lower) ?: return
            val ext = match.groupValues[1].lowercase(Locale.US)
            val (streamType, baseScore) = when (ext) {
                "m3u8" -> "hls" to (if (lower.contains("master")) 125 else 108)
                "mp4" -> "mp4" to 105
                "mpd" -> "dash" to 85
                else -> return
            }
            synchronized(seen) {
                if (!seen.add(clean)) return
            }
            val qBonus = when {
                lower.contains("1080") -> 18
                lower.contains("720") -> 12
                lower.contains("480") -> 6
                else -> 0
            }
            candidates.add(Candidate(baseScore + bonusScore + qBonus, streamType, clean, referer))
        }

        fun finishWith(wv: WebView?) {
            if (!finished.compareAndSet(false, true)) return
            mainHandler.post(Runnable {
                val extractJs = """
                    (function() {
                        const srcs = [];
                        const add = (u, s) => { if (u && typeof u === 'string') srcs.push({url: u, bonus: s || 0}); };
                        document.querySelectorAll('video, video source, audio source').forEach(el => {
                            add(el.currentSrc || el.src || el.getAttribute('src'), 20);
                        });
                        ['og:video:secure_url', 'og:video:url', 'og:video', 'twitter:player:stream'].forEach(k => {
                            const m = document.querySelector('meta[property="' + k + '"], meta[name="' + k + '"]');
                            if (m && m.content) add(m.content, 25);
                        });
                        // Extract video URLs from inline player JSON (flashvars, video_url, video_versions, mediaDefinitions)
                        try {
                            const html = document.documentElement.innerHTML || '';
                            const patterns = [
                                /"video_url"\s*:\s*"(https?:[^"]+)"/gi,
                                /"playAddr"\s*:\s*"(https?:[^"]+)"/gi,
                                /"contentUrl"\s*:\s*"(https?:[^"]+\.(?:mp4|m3u8)[^"]*)"/gi,
                                /"videoUrl"\s*:\s*"(https?:[^"]+)"/gi,
                                /(https?:\\\/\\\/[^"'\s<>]+\.(?:mp4|m3u8)(?:\?[^"'\s<>]*)?)/gi,
                                /(https?:\/\/[^"'\s<>]+\.(?:mp4|m3u8)(?:\?[^"'\s<>]*)?)/gi
                            ];
                            for (const p of patterns) {
                                let m;
                                let count = 0;
                                while ((m = p.exec(html)) !== null && count < 15) {
                                    add(m[1], 5);
                                    count++;
                                }
                            }
                        } catch (_) {}
                        return JSON.stringify({
                            title: (document.querySelector('meta[property="og:title"]')?.content || document.title || '').trim(),
                            image: document.querySelector('meta[property="og:image"]')?.content || null,
                            url: location.href,
                            sources: srcs.slice(0, 40)
                        });
                    })();
                """.trimIndent()

                if (wv == null) {
                    deferred.complete(RawScan(candidates.toList(), drmDetected.get(), "", null, pageUrl))
                    return@Runnable
                }

                wv.evaluateJavascript(extractJs) { jsonStr ->
                    var title = ""
                    var thumb: String? = null
                    var currentUrl: String = pageUrl
                    try {
                        val unwrapped = if (jsonStr != null && jsonStr.startsWith("\"")) {
                            org.json.JSONTokener(jsonStr).nextValue().toString()
                        } else {
                            jsonStr ?: "{}"
                        }
                        val obj = JSONObject(unwrapped)
                        title = obj.optString("title", "").trim()
                        val img = obj.optString("image", "")
                        if (img.isNotBlank() && img != "null") thumb = img
                        currentUrl = obj.optString("url", pageUrl)
                        val srcs = obj.optJSONArray("sources")
                        if (srcs != null) {
                            for (i in 0 until srcs.length()) {
                                val entry = srcs.optJSONObject(i) ?: continue
                                val src = entry.optString("url", "")
                                val bonus = entry.optInt("bonus", 0)
                                val resolved = runCatching {
                                    URI(currentUrl).resolve(src).toString()
                                }.getOrDefault(src)
                                recordCandidate(resolved, currentUrl, bonus)
                            }
                        }
                    } catch (_: Throwable) {
                    }

                    runCatching {
                        wv.stopLoading()
                        wv.destroy()
                    }

                    deferred.complete(
                        RawScan(
                            candidates = candidates.toList(),
                            drmDetected = drmDetected.get(),
                            title = title,
                            thumbnail = thumb,
                            currentUrl = currentUrl
                        )
                    )
                }
            })
        }

        mainHandler.post {
            try {
                val wv = WebView(context.applicationContext)
                webView = wv
                wv.settings.apply {
                    javaScriptEnabled = true
                    domStorageEnabled = true
                    mediaPlaybackRequiresUserGesture = false
                    mixedContentMode = WebSettings.MIXED_CONTENT_COMPATIBILITY_MODE
                    loadsImagesAutomatically = false
                    userAgentString = ua
                }

                wv.webViewClient = object : WebViewClient() {
                    override fun shouldInterceptRequest(
                        view: WebView?,
                        request: WebResourceRequest?
                    ): WebResourceResponse? {
                        request?.url?.toString()?.let { reqUrl ->
                            val ref = request.requestHeaders?.get("Referer")
                                ?: request.requestHeaders?.get("referer")
                                ?: pageUrl
                            recordCandidate(reqUrl, ref, bonusScore = 15)
                            if (
                                candidates.any { it.streamType == "mp4" || it.streamType == "hls" } &&
                                earlyFinishScheduled.compareAndSet(false, true)
                            ) {
                                // Wait briefly so higher-quality master playlists or main videos supersede teasers
                                mainHandler.postDelayed({ finishWith(wv) }, 2200)
                            }
                        }
                        return null
                    }

                    override fun onPageFinished(view: WebView?, url: String?) {
                        if (pageFinishedScheduled.compareAndSet(false, true)) {
                            // Give JS players time to initialize and emit stream URLs
                            mainHandler.postDelayed({ finishWith(wv) }, 5000)
                        }
                    }
                }

                wv.loadUrl(pageUrl)
                mainHandler.postDelayed({ finishWith(wv) }, timeoutMs)
            } catch (_: Throwable) {
                deferred.complete(RawScan(emptyList(), false, "", null, pageUrl))
            }
        }

        val scan = withTimeoutOrNull(timeoutMs + 4_000L) { deferred.await() }
        if (scan == null) {
            if (finished.compareAndSet(false, true)) {
                mainHandler.post {
                    runCatching {
                        webView?.stopLoading()
                        webView?.destroy()
                    }
                }
            }
            throw SnifferException("TIMEOUT", "Timed out scanning the page for playable streams.")
        }

        // Perform DRM manifest checks and HLS variant parsing strictly off the main thread
        val sorted = scan.candidates.sortedByDescending { it.score }
        var foundDrm = scan.drmDetected
        var chosenFormats: JSONObject? = null
        val best = withContext(Dispatchers.IO) {
            var chosen: Candidate? = null
            for (cand in sorted) {
                if (cand.streamType == "hls" || cand.streamType == "dash") {
                    val text = fetchManifest(cand.url, cand.referer, ua)
                    if (text != null) {
                        if (manifestTextHasDrm(text)) {
                            foundDrm = true
                            continue
                        }
                        if (cand.streamType == "hls") {
                            chosenFormats = parseHlsMaster(cand.url, text)
                        }
                    }
                }
                chosen = cand
                break
            }
            chosen
        }

        if (best == null) {
            when {
                foundDrm -> throw SnifferException(
                    "DRM_PROTECTED",
                    "This page uses DRM protection, so its stream cannot be downloaded.",
                    scan.currentUrl
                )
                LOGIN_REDIRECT_RE.containsMatchIn(scan.currentUrl) -> throw SnifferException(
                    "PRIVATE_OR_AUTH",
                    "This link redirects to a sign-in page and cannot be downloaded without authentication.",
                    scan.currentUrl
                )
                scan.title.lowercase(Locale.US).contains("404") ||
                    scan.title.lowercase(Locale.US).contains("not found") -> throw SnifferException(
                    "NOT_FOUND",
                    "This media could not be found — it may have been deleted.",
                    scan.currentUrl
                )
                else -> throw SnifferException(
                    "NO_STREAM_FOUND",
                    "No publicly accessible .mp4, .m3u8, or .mpd stream was found.",
                    scan.currentUrl
                )
            }
        }

        val host = runCatching {
            URI(scan.currentUrl).host?.removePrefix("www.")?.lowercase(Locale.US)
        }.getOrNull().orEmpty().ifEmpty { "Web" }

        return SniffedResult(
            streamUrl = best.url,
            streamType = best.streamType,
            title = scan.title.ifEmpty { "Media from $host" },
            thumbnail = scan.thumbnail,
            platform = host,
            referer = best.referer,
            finalPageUrl = scan.currentUrl,
            userAgent = ua,
            formatsJson = chosenFormats
        )
    }

    private fun parseHlsMaster(masterUrl: String, text: String): JSONObject? {
        if (!text.lowercase(Locale.US).contains("#ext-x-stream-inf")) return null
        val resRe = Regex("""RESOLUTION=(\d+)x(\d+)""", RegexOption.IGNORE_CASE)
        val avgBwRe = Regex("""AVERAGE-BANDWIDTH=(\d+)""", RegexOption.IGNORE_CASE)
        val bwRe = Regex("""BANDWIDTH=(\d+)""", RegexOption.IGNORE_CASE)
        val codecsRe = Regex("""CODECS="([^"]+)"""", RegexOption.IGNORE_CASE)
        val uriRe = Regex("""URI="([^"]+)"""", RegexOption.IGNORE_CASE)
        val nameRe = Regex("""NAME="([^"]+)"""", RegexOption.IGNORE_CASE)

        val lines = text.lines().map { it.trim() }.filter { it.isNotEmpty() }
        val variants = sortedMapOf<Int, Pair<Int, JSONObject>>()
        val audioArr = org.json.JSONArray()
        var lowestVariant: Pair<Int, String>? = null

        for (i in lines.indices) {
            val line = lines[i]
            val upper = line.uppercase(Locale.US)
            if (upper.startsWith("#EXT-X-MEDIA:") && upper.contains("TYPE=AUDIO")) {
                val uri = uriRe.find(line)?.groupValues?.get(1) ?: continue
                val absUri = runCatching { URI(masterUrl).resolve(uri).toString() }.getOrNull() ?: continue
                if (!absUri.startsWith("http://") && !absUri.startsWith("https://")) continue
                val name = nameRe.find(line)?.groupValues?.get(1)?.trim().orEmpty()
                val label = if (name.isNotEmpty() && name.lowercase(Locale.US) !in setOf("audio", "default")) {
                    "$name · M4A"
                } else {
                    "M4A"
                }
                audioArr.put(
                    JSONObject()
                        .put("id", "hls-a-${audioArr.length() + 1}")
                        .put("label", label)
                        .put("ext", "m4a")
                        .put("codec", "M4A")
                        .put("stream_url", absUri)
                        .put("is_muxed", false)
                        .put("detail", "HLS audio track")
                )
                continue
            }
            if (!upper.startsWith("#EXT-X-STREAM-INF:")) continue
            if (i + 1 >= lines.size) continue
            val next = lines[i + 1]
            if (next.startsWith("#")) continue
            val absUrl = runCatching { URI(masterUrl).resolve(next).toString() }.getOrNull() ?: continue
            if (!absUrl.startsWith("http://") && !absUrl.startsWith("https://")) continue

            val resM = resRe.find(line) ?: continue
            val w = resM.groupValues[1].toIntOrNull() ?: continue
            val h = resM.groupValues[2].toIntOrNull() ?: continue
            val tier = minOf(w, h)
            val bw = (avgBwRe.find(line) ?: bwRe.find(line))?.groupValues?.get(1)?.toIntOrNull() ?: 0
            if (lowestVariant == null || (bw > 0 && bw < lowestVariant.first)) {
                lowestVariant = bw to absUrl
            }
            val label = when {
                tier >= 4320 -> "8K"
                tier == 2160 -> "4K"
                else -> "${tier}p"
            }
            val vCodec = codecsRe.find(line)?.groupValues?.get(1)?.substringBefore(',')?.let {
                val c = it.lowercase(Locale.US)
                when {
                    c.startsWith("avc1") || c.startsWith("h264") -> "H.264"
                    c.startsWith("hev1") || c.startsWith("hvc1") -> "HEVC"
                    c.startsWith("vp09") || c.startsWith("vp9") -> "VP9"
                    c.startsWith("av01") -> "AV1"
                    else -> null
                }
            }
            val parts = mutableListOf("${w}×${h}", "HLS · MP4")
            if (vCodec != null) parts.add(vCodec)
            if (bw > 0) parts.add("${bw / 1000} kbps")

            val obj = JSONObject()
                .put("id", "hls-$tier")
                .put("label", label)
                .put("height", tier)
                .put("width", w)
                .put("actual_height", h)
                .put("ext", "mp4")
                .put("codec", vCodec ?: JSONObject.NULL)
                .put("has_audio", true)
                .put("stream_url", absUrl)
                .put("detail", parts.joinToString(" · "))

            val prev = variants[tier]
            if (prev == null || bw > prev.first) {
                variants[tier] = bw to obj
            }
        }

        if (variants.isEmpty()) return null
        val videoArr = org.json.JSONArray()
        variants.values.forEach { videoArr.put(it.second) }
        if (audioArr.length() == 0 && lowestVariant != null) {
            audioArr.put(
                JSONObject()
                    .put("id", "hls-audio-m4a")
                    .put("label", "M4A")
                    .put("ext", "m4a")
                    .put("codec", "M4A")
                    .put("stream_url", lowestVariant.second)
                    .put("is_muxed", true)
                    .put("detail", "M4A · Audio from HLS stream")
            )
        }
        return JSONObject()
            .put("video_options", videoArr)
            .put("audio_options", audioArr)
    }
}
