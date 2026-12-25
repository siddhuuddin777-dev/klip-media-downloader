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
import kotlinx.coroutines.withTimeoutOrNull
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URI
import java.net.URL
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.atomic.AtomicBoolean

data class SniffedResult(
    val streamUrl: String,
    val streamType: String, // "hls", "mp4", "dash"
    val title: String,
    val thumbnail: String?,
    val platform: String,
    val referer: String?,
    val finalPageUrl: String? = null
)

class SnifferException(val code: String, override val message: String) : Exception(message)

/**
 * Fallback stream sniffer using a temporary offscreen WebView to detect direct,
 * publicly accessible, non-DRM .mp4, .m3u8, or .mpd stream URLs.
 */
object StreamSniffer {

    private val STREAM_EXT = Regex("""\.(mp4|m3u8|mpd)(?:$|\?|#)""", RegexOption.IGNORE_CASE)
    private val LOGIN_REDIRECT_RE = Regex("""(/accounts/login|/login/?(?:\?|$)|/challenge/)""", RegexOption.IGNORE_CASE)
    private val AD_HINTS = listOf(
        "doubleclick.net", "googlesyndication.com", "googleadservices.com",
        "adnxs.com", "amazon-adsystem.com", "taboola.com", "outbrain.com"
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

    private data class Candidate(val score: Int, val streamType: String, val url: String, val referer: String?)

    private fun manifestHasDrm(manifestUrl: String, referer: String?): Boolean {
        return try {
            val conn = (URL(manifestUrl).openConnection() as HttpURLConnection).apply {
                connectTimeout = 4000
                readTimeout = 4000
                instanceFollowRedirects = true
                setRequestProperty("User-Agent", "Mozilla/5.0 (Linux; Android 14) Chrome/131.0.0.0 Mobile Safari/537.36")
                if (!referer.isNullOrBlank()) setRequestProperty("Referer", referer)
            }
            val code = conn.responseCode
            if (code in 200..299) {
                val buf = ByteArray(8192)
                val read = conn.inputStream.use { it.read(buf) }
                if (read > 0) {
                    val sample = String(buf, 0, read, Charsets.UTF_8).lowercase()
                    DRM_MANIFEST_HINTS.any { sample.contains(it) }
                } else {
                    false
                }
            } else {
                false
            }
        } catch (_: Throwable) {
            false
        }
    }

    @SuppressLint("SetJavaScriptEnabled")
    suspend fun sniff(context: Context, pageUrl: String, timeoutMs: Long = 18_000L): SniffedResult {
        val mainHandler = Handler(Looper.getMainLooper())
        val deferred = CompletableDeferred<Result<SniffedResult>>()
        val candidates = CopyOnWriteArrayList<Candidate>()
        val seen = HashSet<String>()
        val drmDetected = AtomicBoolean(false)
        val finished = AtomicBoolean(false)
        var webView: WebView? = null

        fun isAd(url: String): Boolean {
            val host = runCatching { URI(url).host?.lowercase().orEmpty() }.getOrDefault("")
            if (AD_HINTS.any { host.contains(it) }) return true
            val path = runCatching { URI(url).path?.lowercase().orEmpty() }.getOrDefault("")
            return path.contains("/preview/") ||
                path.contains("_preview.") ||
                path.contains("thumb_video") ||
                path.contains("trailer_thumb")
        }

        fun considerUrl(rawUrl: String, referer: String?) {
            if (rawUrl.isBlank()) return
            val lower = rawUrl.lowercase()
            if (!lower.startsWith("http://") && !lower.startsWith("https://")) return
            if (isAd(lower)) return
            if (DRM_HINTS.any { lower.contains(it) }) {
                drmDetected.set(true)
                return
            }
            val match = STREAM_EXT.find(lower) ?: return
            val ext = match.groupValues[1].lowercase()
            val (streamType, score) = when (ext) {
                "m3u8" -> "hls" to 110
                "mp4" -> "mp4" to 100
                "mpd" -> "dash" to 80
                else -> return
            }
            synchronized(seen) {
                if (!seen.add(rawUrl)) return
            }
            if ((streamType == "hls" || streamType == "dash") && manifestHasDrm(rawUrl, referer)) {
                drmDetected.set(true)
                return
            }
            candidates.add(Candidate(score, streamType, rawUrl, referer))
        }

        fun finishWith(wv: WebView?) {
            if (!finished.compareAndSet(false, true)) return
            mainHandler.post(Runnable {
                val extractJs = """
                    (function() {
                        const srcs = [];
                        document.querySelectorAll('video, video source, audio source').forEach(el => {
                            const s = el.currentSrc || el.src || el.getAttribute('src');
                            if (s) srcs.push(s);
                        });
                        return JSON.stringify({
                            title: (document.querySelector('meta[property="og:title"]')?.content || document.title || '').trim(),
                            image: document.querySelector('meta[property="og:image"]')?.content || null,
                            url: location.href,
                            sources: srcs
                        });
                    })();
                """.trimIndent()

                if (wv == null) {
                    deferred.complete(
                        Result.failure(
                            SnifferException("NO_STREAM_FOUND", "No playable non-DRM stream was detected.")
                        )
                    )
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
                                val src = srcs.optString(i, "")
                                val resolved = runCatching {
                                    URI(currentUrl).resolve(src).toString()
                                }.getOrDefault(src)
                                considerUrl(resolved, currentUrl)
                            }
                        }
                    } catch (_: Throwable) {
                    }

                    runCatching {
                        wv.stopLoading()
                        wv.destroy()
                    }

                    val best = candidates.maxByOrNull { it.score }
                    if (best == null) {
                        when {
                            drmDetected.get() -> deferred.complete(
                                Result.failure(
                                    SnifferException(
                                        "DRM_PROTECTED",
                                        "This page uses DRM protection, so its stream cannot be downloaded."
                                    )
                                )
                            )
                            LOGIN_REDIRECT_RE.containsMatchIn(currentUrl) -> deferred.complete(
                                Result.failure(
                                    SnifferException(
                                        "PRIVATE_OR_AUTH",
                                        "This link redirects to a sign-in page and cannot be downloaded without authentication."
                                    )
                                )
                            )
                            title.lowercase().contains("404") || title.lowercase().contains("not found") -> deferred.complete(
                                Result.failure(
                                    SnifferException(
                                        "NOT_FOUND",
                                        "This media could not be found — it may have been deleted."
                                    )
                                )
                            )
                            else -> deferred.complete(
                                Result.failure(
                                    SnifferException(
                                        "NO_STREAM_FOUND",
                                        "No publicly accessible .mp4, .m3u8, or .mpd stream was found."
                                    )
                                )
                            )
                        }
                    } else {
                        val host = runCatching {
                            URI(currentUrl).host?.removePrefix("www.")?.lowercase()
                        }.getOrNull().orEmpty().ifEmpty { "Web" }
                        deferred.complete(
                            Result.success(
                                SniffedResult(
                                    streamUrl = best.url,
                                    streamType = best.streamType,
                                    title = title.ifEmpty { "Media from $host" },
                                    thumbnail = thumb,
                                    platform = host,
                                    referer = best.referer,
                                    finalPageUrl = currentUrl
                                )
                            )
                        )
                    }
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
                    userAgentString =
                        "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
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
                            considerUrl(reqUrl, ref)
                            if (candidates.any { it.streamType == "mp4" || it.streamType == "hls" }) {
                                mainHandler.postDelayed({ finishWith(wv) }, 900)
                            }
                        }
                        return null
                    }

                    override fun onPageFinished(view: WebView?, url: String?) {
                        mainHandler.postDelayed({ finishWith(wv) }, 3500)
                    }
                }

                wv.loadUrl(pageUrl)
                mainHandler.postDelayed({ finishWith(wv) }, timeoutMs)
            } catch (_: Throwable) {
                deferred.complete(
                    Result.failure(
                        SnifferException("NO_STREAM_FOUND", "Could not scan page for streams.")
                    )
                )
            }
        }

        val outcome = withTimeoutOrNull(timeoutMs + 4_000L) { deferred.await() }
        if (outcome == null) {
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
        return outcome.getOrThrow()
    }
}
