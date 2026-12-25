package com.klip.downloader

import android.content.ContentValues
import android.content.Context
import android.content.Intent
import android.media.MediaScannerConnection
import android.net.Uri
import android.os.Build
import android.os.Environment
import android.provider.MediaStore
import android.provider.OpenableColumns
import android.webkit.MimeTypeMap
import androidx.core.content.FileProvider
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream

data class SavedMedia(
    val uri: Uri?,
    val displayName: String,
    val mimeType: String,
    val sizeBytes: Long,
    val locationLabel: String
)

object MediaSaver {

    fun sanitizeFileName(rawTitle: String?, ext: String): String {
        val cleanExt = ext.trim().trimStart('.').lowercase()
            .replace(Regex("[^a-z0-9]"), "")
            .ifEmpty { "mp4" }
        var stem = (rawTitle ?: "media").trim()
            .replace(Regex("""[<>:"/\\|?*\x00-\x1f]+"""), " ")
            .replace(Regex("""\s+"""), " ")
            .trim(' ', '.', '_')
        if (stem.isEmpty()) stem = "media"
        if (stem.length > 80) stem = stem.take(80).trimEnd(' ', '.', '_')
        return "$stem.$cleanExt"
    }

    fun mimeForFile(fileName: String): String {
        val ext = fileName.substringAfterLast('.', "").lowercase()
        return when (ext) {
            "mp4" -> "video/mp4"
            "mp3" -> "audio/mpeg"
            "m4a" -> "audio/mp4"
            "webm" -> "video/webm"
            "mkv" -> "video/x-matroska"
            else -> MimeTypeMap.getSingleton().getMimeTypeFromExtension(ext)
                ?: "application/octet-stream"
        }
    }

    /**
     * Publishes a completed temp file into Downloads/Klip/ using MediaStore on Android 10+
     * or FileProvider + MediaScanner on Android 7–9 (avoiding FileUriExposedException).
     */
    fun saveToDownloads(context: Context, sourceFile: File, desiredName: String): SavedMedia {
        val mime = mimeForFile(desiredName)
        val size = sourceFile.length()

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            val resolver = context.contentResolver
            val values = ContentValues().apply {
                put(MediaStore.Downloads.DISPLAY_NAME, desiredName)
                put(MediaStore.Downloads.MIME_TYPE, mime)
                put(MediaStore.Downloads.RELATIVE_PATH, "${Environment.DIRECTORY_DOWNLOADS}/Klip")
                put(MediaStore.Downloads.IS_PENDING, 1)
            }
            val uri = resolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values)
                ?: throw IllegalStateException("Could not create entry in Downloads folder.")

            try {
                resolver.openOutputStream(uri)?.use { out ->
                    FileInputStream(sourceFile).use { input ->
                        input.copyTo(out, bufferSize = 64 * 1024)
                    }
                } ?: throw IllegalStateException("Could not write to Downloads folder.")

                values.clear()
                values.put(MediaStore.Downloads.IS_PENDING, 0)
                resolver.update(uri, values, null, null)
            } catch (e: Throwable) {
                resolver.delete(uri, null, null)
                throw e
            }

            // Read back actual display name in case MediaStore renamed a duplicate
            val actualName = runCatching {
                resolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)?.use { c ->
                    if (c.moveToFirst()) c.getString(0) else null
                }
            }.getOrNull()?.takeIf { it.isNotBlank() } ?: desiredName

            return SavedMedia(
                uri = uri,
                displayName = actualName,
                mimeType = mime,
                sizeBytes = size,
                locationLabel = "Downloads/Klip/$actualName"
            )
        } else {
            @Suppress("DEPRECATION")
            val downloadsDir = File(
                Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS),
                "Klip"
            )
            downloadsDir.mkdirs()
            var target = File(downloadsDir, desiredName)
            var counter = 1
            val stem = desiredName.substringBeforeLast('.')
            val ext = desiredName.substringAfterLast('.', "")
            while (target.exists() && counter < 99) {
                val suffix = if (ext.isNotEmpty()) ".$ext" else ""
                target = File(downloadsDir, "$stem ($counter)$suffix")
                counter++
            }
            FileInputStream(sourceFile).use { input ->
                FileOutputStream(target).use { out ->
                    input.copyTo(out, bufferSize = 64 * 1024)
                }
            }
            runCatching {
                MediaScannerConnection.scanFile(
                    context.applicationContext,
                    arrayOf(target.absolutePath),
                    arrayOf(mime),
                    null
                )
            }
            val uri = FileProvider.getUriForFile(
                context,
                "${context.packageName}.fileprovider",
                target
            )
            return SavedMedia(
                uri = uri,
                displayName = target.name,
                mimeType = mime,
                sizeBytes = size,
                locationLabel = "Downloads/Klip/${target.name}"
            )
        }
    }

    fun openSavedMedia(context: Context, uriString: String, mimeType: String): Boolean {
        return try {
            val uri = Uri.parse(uriString)
            val intent = Intent(Intent.ACTION_VIEW).apply {
                setDataAndType(uri, mimeType)
                addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
            }
            context.startActivity(intent)
            true
        } catch (_: Throwable) {
            false
        }
    }
}
