package com.klip.downloader

import android.app.Application
import android.util.Log
import com.yausername.ffmpeg.FFmpeg
import com.yausername.youtubedl_android.YoutubeDL
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.launch

class KlipApp : Application() {

    override fun onCreate() {
        super.onCreate()
        appScope.launch {
            try {
                YoutubeDL.getInstance().init(applicationContext)
                FFmpeg.getInstance().init(applicationContext)
                initResult.complete(Result.success(Unit))
                Log.i("KlipApp", "Initialized bundled yt-dlp and FFmpeg")
            } catch (e: Throwable) {
                Log.e("KlipApp", "Failed to initialize yt-dlp/FFmpeg", e)
                initResult.complete(Result.failure(e))
            }
        }
    }

    companion object {
        private val appScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        private val initResult = CompletableDeferred<Result<Unit>>()

        suspend fun awaitEngine(): Result<Unit> = initResult.await()
    }
}
