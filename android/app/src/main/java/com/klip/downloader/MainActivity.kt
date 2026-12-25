package com.klip.downloader

import android.annotation.SuppressLint
import android.content.Intent
import android.graphics.Color
import android.os.Bundle
import android.view.ViewGroup
import android.webkit.WebChromeClient
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import androidx.activity.OnBackPressedCallback
import androidx.activity.SystemBarStyle
import androidx.activity.enableEdgeToEdge
import androidx.appcompat.app.AppCompatActivity
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import org.json.JSONObject

class MainActivity : AppCompatActivity() {

    private lateinit var webView: WebView
    private var bridge: KlipBridge? = null
    private var pageReady = false
    private var pendingSharedUrl: String? = null

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        enableEdgeToEdge(
            statusBarStyle = SystemBarStyle.dark(Color.BLACK),
            navigationBarStyle = SystemBarStyle.dark(Color.BLACK)
        )
        super.onCreate(savedInstanceState)

        window.decorView.setBackgroundColor(Color.BLACK)
        WindowInsetsControllerCompat(window, window.decorView).apply {
            isAppearanceLightStatusBars = false
            isAppearanceLightNavigationBars = false
        }

        webView = WebView(this).apply {
            setBackgroundColor(Color.BLACK)
            overScrollMode = WebView.OVER_SCROLL_NEVER
            settings.apply {
                javaScriptEnabled = true
                domStorageEnabled = true
                allowFileAccess = false
                allowContentAccess = false
                loadsImagesAutomatically = true
                mixedContentMode = WebSettings.MIXED_CONTENT_COMPATIBILITY_MODE
                textZoom = 100
            }
            webChromeClient = WebChromeClient()
            webViewClient = object : WebViewClient() {
                override fun onPageFinished(view: WebView?, url: String?) {
                    pageReady = true
                    pendingSharedUrl?.let { shared ->
                        pendingSharedUrl = null
                        dispatchSharedUrl(shared)
                    }
                }
            }
            val klipBridge = KlipBridge(this@MainActivity.applicationContext, this)
            bridge = klipBridge
            addJavascriptInterface(klipBridge, "KlipNative")
        }

        // WebView ignores View.setPadding() for web content on Android 15+ edge-to-edge.
        // Apply system bar, cutout, and IME insets to a pitch-black FrameLayout wrapper instead,
        // and consume them so Chromium doesn't double-apply env(safe-area-inset-*).
        val container = FrameLayout(this).apply {
            setBackgroundColor(Color.BLACK)
            layoutParams = ViewGroup.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT
            )
            addView(
                webView,
                FrameLayout.LayoutParams(
                    FrameLayout.LayoutParams.MATCH_PARENT,
                    FrameLayout.LayoutParams.MATCH_PARENT
                )
            )
        }

        ViewCompat.setOnApplyWindowInsetsListener(container) { v, insets ->
            val bars = insets.getInsets(
                WindowInsetsCompat.Type.systemBars() or
                    WindowInsetsCompat.Type.displayCutout() or
                    WindowInsetsCompat.Type.ime()
            )
            v.setPadding(bars.left, bars.top, bars.right, bars.bottom)
            WindowInsetsCompat.CONSUMED
        }

        setContentView(container)
        ViewCompat.requestApplyInsets(container)
        extractSharedUrl(intent)?.let { pendingSharedUrl = it }

        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                webView.evaluateJavascript(
                    "(window.__klipHandleBack && window.__klipHandleBack()) ? 'handled' : 'exit'"
                ) { result ->
                    if (result != "\"handled\"") {
                        finish()
                    }
                }
            }
        })

        webView.loadUrl("file:///android_asset/www/index.html")
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        extractSharedUrl(intent)?.let { url ->
            if (pageReady) dispatchSharedUrl(url) else pendingSharedUrl = url
        }
    }

    private fun extractSharedUrl(intent: Intent?): String? {
        if (intent?.action != Intent.ACTION_SEND || intent.type != "text/plain") return null
        val text = intent.getStringExtra(Intent.EXTRA_TEXT) ?: return null
        return Regex("""https?://[^\s<>"'\])]+""", RegexOption.IGNORE_CASE)
            .find(text)?.value?.trimEnd('.', ',', ';', '!', '?')
    }

    private fun dispatchSharedUrl(url: String) {
        val js = "window.__klipNativeEvent && window.__klipNativeEvent('shared_url', ${JSONObject().put("url", url)});"
        webView.post { webView.evaluateJavascript(js, null) }
    }

    override fun onDestroy() {
        bridge?.dispose()
        bridge = null
        super.onDestroy()
        webView.destroy()
    }
}
