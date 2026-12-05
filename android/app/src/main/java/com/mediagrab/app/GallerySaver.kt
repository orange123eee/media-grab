package com.mediagrab.app

import android.content.ContentValues
import android.content.Context
import android.media.MediaScannerConnection
import android.os.Build
import android.os.Environment
import android.provider.MediaStore
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL
import java.net.URLDecoder
import java.util.Locale

class GallerySaver(context: Context) {
    private val appContext = context.applicationContext

    data class DownloadOutcome(
        val ok: Boolean,
        val displayName: String,
        val folder: String,
        val error: String = ""
    )

    private fun guessMime(fileName: String, fallback: String = ""): String {
        val lower = fileName.lowercase(Locale.ROOT)
        return when {
            lower.endsWith(".mp4") || lower.endsWith(".m4v") -> "video/mp4"
            lower.endsWith(".mov") -> "video/quicktime"
            lower.endsWith(".webm") -> "video/webm"
            lower.endsWith(".jpg") || lower.endsWith(".jpeg") -> "image/jpeg"
            lower.endsWith(".png") -> "image/png"
            lower.endsWith(".webp") -> "image/webp"
            lower.endsWith(".gif") -> "image/gif"
            lower.endsWith(".heic") -> "image/heic"
            lower.endsWith(".zip") -> "application/zip"
            fallback.isNotBlank() -> fallback.substringBefore(';').trim()
            else -> "application/octet-stream"
        }
    }

    /** Called by Python (Chaquopy) or Kotlin to save a staged file into DCIM/MediaGrab or Downloads/MediaGrab. */
    fun saveFileToGallery(filePath: String): String {
        val src = File(filePath)
        if (!src.isFile || src.length() <= 0L) {
            throw IOException("待保存文件不存在或为空: $filePath")
        }
        val name = src.name
        val mime = guessMime(name)
        val isZip = mime == "application/zip"
        val isVideo = mime.startsWith("video/")

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            val resolver = appContext.contentResolver
            val (collection, relPath, folderLabel) = when {
                isZip -> Triple(
                    MediaStore.Downloads.EXTERNAL_CONTENT_URI,
                    "${Environment.DIRECTORY_DOWNLOADS}/MediaGrab",
                    "Download/MediaGrab"
                )
                isVideo -> Triple(
                    MediaStore.Video.Media.EXTERNAL_CONTENT_URI,
                    "${Environment.DIRECTORY_DCIM}/MediaGrab",
                    "DCIM/MediaGrab"
                )
                else -> Triple(
                    MediaStore.Images.Media.EXTERNAL_CONTENT_URI,
                    "${Environment.DIRECTORY_DCIM}/MediaGrab",
                    "DCIM/MediaGrab"
                )
            }

            val values = ContentValues().apply {
                put(MediaStore.MediaColumns.DISPLAY_NAME, name)
                put(MediaStore.MediaColumns.MIME_TYPE, mime)
                put(MediaStore.MediaColumns.RELATIVE_PATH, relPath)
                put(MediaStore.MediaColumns.IS_PENDING, 1)
            }
            val uri = resolver.insert(collection, values)
                ?: throw IOException("无法创建相册条目: $name")
            try {
                resolver.openOutputStream(uri)?.use { out ->
                    FileInputStream(src).use { inp ->
                        inp.copyTo(out, 65536)
                    }
                } ?: throw IOException("无法打开相册输出流: $name")

                val done = ContentValues().apply {
                    put(MediaStore.MediaColumns.IS_PENDING, 0)
                }
                resolver.update(uri, done, null, null)
                return folderLabel
            } catch (e: Exception) {
                try {
                    resolver.delete(uri, null, null)
                } catch (_: Exception) {
                }
                throw e
            }
        } else {
            val baseDir = if (isZip) {
                @Suppress("DEPRECATION")
                Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS)
            } else {
                @Suppress("DEPRECATION")
                Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DCIM)
            }
            val targetDir = File(baseDir, "MediaGrab")
            if (!targetDir.exists()) {
                targetDir.mkdirs()
            }
            val dest = File(targetDir, name)
            FileInputStream(src).use { inp ->
                FileOutputStream(dest).use { out ->
                    inp.copyTo(out, 65536)
                }
            }
            if (!isZip) {
                MediaScannerConnection.scanFile(
                    appContext,
                    arrayOf(dest.absolutePath),
                    arrayOf(mime),
                    null
                )
            }
            return if (isZip) "Download/MediaGrab" else "DCIM/MediaGrab"
        }
    }

    private fun extractFileName(contentDisposition: String?, contentType: String?): String {
        val cd = contentDisposition.orEmpty()
        val utf8Match = Regex("filename\\*=UTF-8''([^;\\r\\n]+)", RegexOption.IGNORE_CASE).find(cd)
        if (utf8Match != null) {
            try {
                val decoded = URLDecoder.decode(utf8Match.groupValues[1].trim().trim('"'), "UTF-8")
                if (decoded.isNotBlank()) return sanitizeName(decoded)
            } catch (_: Exception) {
            }
        }
        val plainMatch = Regex("filename=\"?([^\";\\r\\n]+)\"?", RegexOption.IGNORE_CASE).find(cd)
        if (plainMatch != null && plainMatch.groupValues[1].isNotBlank()) {
            return sanitizeName(plainMatch.groupValues[1].trim())
        }
        val ct = contentType.orEmpty().substringBefore(';').trim().lowercase(Locale.ROOT)
        val ext = when (ct) {
            "video/mp4" -> ".mp4"
            "video/quicktime" -> ".mov"
            "video/webm" -> ".webm"
            "image/png" -> ".png"
            "image/webp" -> ".webp"
            "image/gif" -> ".gif"
            "image/heic" -> ".heic"
            "application/zip" -> ".zip"
            else -> ".jpg"
        }
        return "mediagrab_${System.currentTimeMillis()}$ext"
    }

    private fun sanitizeName(raw: String): String {
        val clean = raw.replace(Regex("[\\\\/:*?\"<>|\\r\\n]+"), "_").trim()
        return clean.ifBlank { "mediagrab_${System.currentTimeMillis()}.bin" }
    }

    /** Downloads a single file or ZIP from the local embedded Python server and exports it natively. */
    fun saveUrlFromLoopback(
        urlStr: String,
        contentDisposition: String?,
        mimeType: String?
    ): DownloadOutcome {
        val tmpDir = File(appContext.cacheDir, "dl_tmp").apply { mkdirs() }
        var tmpFile: File? = null
        var conn: HttpURLConnection? = null
        return try {
            conn = (URL(urlStr).openConnection() as HttpURLConnection).apply {
                connectTimeout = 15000
                readTimeout = 60000
                instanceFollowRedirects = true
            }
            val code = conn.responseCode
            if (code !in 200..299) {
                return DownloadOutcome(false, "", "", "本地服务返回 HTTP $code")
            }
            val headerCd = conn.getHeaderField("Content-Disposition") ?: contentDisposition
            val headerCt = conn.getHeaderField("Content-Type") ?: mimeType
            val fileName = extractFileName(headerCd, headerCt)
            val staged = File(tmpDir, fileName)
            tmpFile = staged
            conn.inputStream.use { inp ->
                FileOutputStream(staged).use { out ->
                    inp.copyTo(out, 65536)
                }
            }
            val folder = saveFileToGallery(staged.absolutePath)
            DownloadOutcome(true, fileName, folder)
        } catch (e: Exception) {
            DownloadOutcome(false, "", "", e.message ?: "下载失败")
        } finally {
            try {
                conn?.disconnect()
            } catch (_: Exception) {
            }
            try {
                tmpFile?.delete()
            } catch (_: Exception) {
            }
        }
    }
}
