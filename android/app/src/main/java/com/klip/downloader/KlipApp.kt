package com.klip.downloader

import android.app.Application
import android.content.Context
import android.util.Log
import com.yausername.ffmpeg.FFmpeg
import com.yausername.youtubedl_android.YoutubeDL
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock

class KlipApp : Application() {

    override fun onCreate() {
        super.onCreate()
        appScope.launch {
            try {
                YoutubeDL.getInstance().init(applicationContext)
                FFmpeg.getInstance().init(applicationContext)
                initResult.complete(Result.success(Unit))
                Log.i("KlipApp", "Initialized bundled yt-dlp and FFmpeg")
                maybeAutoUpdateYtDlp(applicationContext)
            } catch (e: Throwable) {
                Log.e("KlipApp", "Failed to initialize yt-dlp/FFmpeg", e)
                initResult.complete(Result.failure(e))
            }
        }
    }

    companion object {
        private const val PREFS_NAME = "klip_prefs"
        private const val KEY_LAST_UPDATE_MS = "last_ytdlp_update_ms"
        private const val UPDATE_INTERVAL_MS = 24L * 60L * 60L * 1000L

        private val appScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        private val initResult = CompletableDeferred<Result<Unit>>()
        private val updateMutex = Mutex()

        @Volatile
        var onEngineUpdated: ((String) -> Unit)? = null

        suspend fun awaitEngine(): Result<Unit> = initResult.await()

        suspend fun updateYtDlpSafely(context: Context): Pair<YoutubeDL.UpdateStatus?, String> {
            return updateMutex.withLock {
                val status = YoutubeDL.getInstance()
                    .updateYoutubeDL(context.applicationContext, YoutubeDL.UpdateChannel.STABLE)
                val ver = runCatching {
                    YoutubeDL.getInstance().version(context.applicationContext)
                }.getOrNull().orEmpty()
                context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
                    .edit()
                    .putLong(KEY_LAST_UPDATE_MS, System.currentTimeMillis())
                    .apply()
                status to ver
            }
        }

        private suspend fun maybeAutoUpdateYtDlp(context: Context) {
            try {
                val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
                val lastMs = prefs.getLong(KEY_LAST_UPDATE_MS, 0L)
                val currentVer = runCatching {
                    YoutubeDL.getInstance().version(context)
                }.getOrNull().orEmpty()
                val isStaleBundled = currentVer.isBlank() || currentVer.startsWith("2025.")
                val isDue = System.currentTimeMillis() - lastMs > UPDATE_INTERVAL_MS
                if (!isStaleBundled && !isDue) return

                val (status, newVer) = updateYtDlpSafely(context)
                Log.i("KlipApp", "Auto-update yt-dlp: $status ($newVer)")
                if (newVer.isNotBlank()) {
                    onEngineUpdated?.invoke(newVer)
                }
            } catch (e: Throwable) {
                Log.w("KlipApp", "Background yt-dlp auto-update skipped: ${e.message}")
            }
        }
    }
}
