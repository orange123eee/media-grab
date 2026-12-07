package com.mediagrab.app

import android.content.ContentResolver
import android.content.ContentValues
import android.content.Context
import android.media.MediaScannerConnection
import android.net.Uri
import android.os.Build
import android.os.Environment
import android.provider.MediaStore
import androidx.annotation.RequiresApi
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

    private fun formatSeqName(seq: Int, ext: String): String =
        String.format(Locale.US, "%02d%s", seq, ext)

    private fun parseNumericNameParts(fileName: String): Pair<Int, String>? {
        val m = NUMERIC_NAME_PARTS_RE.matchEntire(fileName.trim()) ?: return null
        val num = m.groupValues[1].toLongOrNull() ?: return null
        if (num !in 1L..MAX_REASONABLE_SEQ.toLong()) return null
        return Pair(num.toInt(), m.groupValues[2].lowercase(Locale.ROOT))
    }

    private fun parseNumericImageSeq(fileName: String): Int {
        val m = NUMERIC_IMG_RE.matchEntire(fileName.trim()) ?: return 0
        val num = m.groupValues[1].toLongOrNull() ?: return 0
        return if (num in 1L..MAX_REASONABLE_SEQ.toLong()) num.toInt() else 0
    }

    /** Return the highest pure-numeric image sequence currently visible in DCIM/MediaGrab. */
    fun getMaxExistingImageSeq(): Int {
        var highest = lastSavedImageSeq
        try {
            val resolver = appContext.contentResolver
            val projection = arrayOf(MediaStore.MediaColumns.DISPLAY_NAME)
            val selection = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                "${MediaStore.MediaColumns.RELATIVE_PATH} LIKE ?"
            } else {
                null
            }
            val selectionArgs = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                arrayOf("%MediaGrab%")
            } else {
                null
            }
            resolver.query(
                MediaStore.Images.Media.EXTERNAL_CONTENT_URI,
                projection,
                selection,
                selectionArgs,
                null
            )?.use { cursor ->
                val col = cursor.getColumnIndex(MediaStore.MediaColumns.DISPLAY_NAME)
                if (col >= 0) {
                    while (cursor.moveToNext()) {
                        val seq = parseNumericImageSeq(cursor.getString(col).orEmpty())
                        if (seq > highest) highest = seq
                    }
                }
            }
        } catch (_: Exception) {
        }

        // Best-effort direct directory scan (works on Android 7-9 and relaxed Android 10 storage).
        try {
            @Suppress("DEPRECATION")
            val dcimDir = Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DCIM)
            val targetDir = File(dcimDir, "MediaGrab")
            targetDir.listFiles()?.forEach { f ->
                if (f.isFile) {
                    val seq = parseNumericImageSeq(f.name)
                    if (seq > highest) highest = seq
                }
            }
        } catch (_: Exception) {
        }
        return highest
    }

    fun getLastSavedImageSeq(): Int = lastSavedImageSeq

    private fun queryDisplayName(resolver: ContentResolver, uri: Uri): String {
        return try {
            resolver.query(uri, arrayOf(MediaStore.MediaColumns.DISPLAY_NAME), null, null, null)?.use { c ->
                if (c.moveToFirst()) c.getString(0).orEmpty() else ""
            }.orEmpty()
        } catch (_: Exception) {
            ""
        }
    }

    @RequiresApi(Build.VERSION_CODES.Q)
    private fun tryInsertExactNumericImage(
        resolver: ContentResolver,
        collection: Uri,
        relPath: String,
        mime: String,
        seq: Int,
        ext: String
    ): Pair<Uri, String>? {
        val candidate = formatSeqName(seq, ext)
        val values = ContentValues().apply {
            put(MediaStore.MediaColumns.DISPLAY_NAME, candidate)
            put(MediaStore.MediaColumns.MIME_TYPE, mime)
            put(MediaStore.MediaColumns.RELATIVE_PATH, relPath)
            put(MediaStore.MediaColumns.IS_PENDING, 1)
        }
        val uri = resolver.insert(collection, values) ?: return null
        val actual = queryDisplayName(resolver, uri)
        if (actual.isBlank() || actual.equals(candidate, ignoreCase = true)) {
            return Pair(uri, candidate)
        }
        // MediaProvider auto-suffixed (e.g. "01 (1).jpg") because candidate already exists on disk.
        try {
            resolver.delete(uri, null, null)
        } catch (_: Exception) {
        }
        return null
    }

    @RequiresApi(Build.VERSION_CODES.Q)
    private fun insertCollisionFreeNumericImage(
        resolver: ContentResolver,
        collection: Uri,
        relPath: String,
        mime: String,
        requestedSeq: Int,
        ext: String
    ): Triple<Uri, String, Int>? {
        // Fast path: requested number is free (99%+ of saves).
        tryInsertExactNumericImage(resolver, collection, relPath, mime, requestedSeq, ext)?.let {
            return Triple(it.first, it.second, requestedSeq)
        }
        // If a previous save in this session already jumped past an occupied block, try right after it.
        val baseSeq = if (lastSavedImageSeq >= requestedSeq) lastSavedImageSeq else requestedSeq
        for (delta in 1..2) {
            val cand = baseSeq + delta
            if (cand > MAX_REASONABLE_SEQ) break
            tryInsertExactNumericImage(resolver, collection, relPath, mime, cand, ext)?.let {
                return Triple(it.first, it.second, cand)
            }
        }
        // Exponential probe + binary search to skip past existing numeric blocks quickly.
        var lo = baseSeq + 2
        var step = 4
        var best: Triple<Uri, String, Int>? = null
        var hi = -1
        while (lo + step <= MAX_REASONABLE_SEQ) {
            val probe = lo + step
            val res = tryInsertExactNumericImage(resolver, collection, relPath, mime, probe, ext)
            if (res != null) {
                best = Triple(res.first, res.second, probe)
                hi = probe
                break
            }
            lo = probe
            step *= 2
        }
        var currentBest: Triple<Uri, String, Int> = best ?: return null
        var left = lo + 1
        var right = hi - 1
        while (left <= right) {
            val mid = (left + right) ushr 1
            val res = tryInsertExactNumericImage(resolver, collection, relPath, mime, mid, ext)
            if (res != null) {
                try {
                    resolver.delete(currentBest.first, null, null)
                } catch (_: Exception) {
                }
                currentBest = Triple(res.first, res.second, mid)
                right = mid - 1
            } else {
                left = mid + 1
            }
        }
        return currentBest
    }

    /** Called by Python (Chaquopy) or Kotlin to save a staged file into DCIM/MediaGrab or Downloads/MediaGrab. */
    fun saveFileToGallery(filePath: String): String = saveFileToGalleryDetailed(filePath).first

    private fun saveFileToGalleryDetailed(filePath: String): Pair<String, String> {
        return synchronized(saveLock) {
            saveFileToGalleryLocked(filePath)
        }
    }

    private fun saveFileToGalleryLocked(filePath: String): Pair<String, String> {
        val src = File(filePath)
        if (!src.isFile || src.length() <= 0L) {
            throw IOException("待保存文件不存在或为空: $filePath")
        }
        val name = src.name
        val mime = guessMime(name)
        val isZip = mime == "application/zip"
        val isVideo = mime.startsWith("video/")
        val numericParts = if (!isZip && !isVideo) parseNumericNameParts(name) else null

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

            var actualName = name
            var savedSeq = 0
            val uri: Uri = if (numericParts != null) {
                val chosen = insertCollisionFreeNumericImage(
                    resolver,
                    collection,
                    relPath,
                    mime,
                    numericParts.first,
                    numericParts.second
                )
                if (chosen != null) {
                    actualName = chosen.second
                    savedSeq = chosen.third
                    chosen.first
                } else {
                    val values = ContentValues().apply {
                        put(MediaStore.MediaColumns.DISPLAY_NAME, name)
                        put(MediaStore.MediaColumns.MIME_TYPE, mime)
                        put(MediaStore.MediaColumns.RELATIVE_PATH, relPath)
                        put(MediaStore.MediaColumns.IS_PENDING, 1)
                    }
                    resolver.insert(collection, values)
                        ?: throw IOException("无法创建相册条目: $name")
                }
            } else {
                val values = ContentValues().apply {
                    put(MediaStore.MediaColumns.DISPLAY_NAME, name)
                    put(MediaStore.MediaColumns.MIME_TYPE, mime)
                    put(MediaStore.MediaColumns.RELATIVE_PATH, relPath)
                    put(MediaStore.MediaColumns.IS_PENDING, 1)
                }
                resolver.insert(collection, values)
                    ?: throw IOException("无法创建相册条目: $name")
            }

            try {
                resolver.openOutputStream(uri)?.use { out ->
                    FileInputStream(src).use { inp ->
                        inp.copyTo(out, 65536)
                    }
                } ?: throw IOException("无法打开相册输出流: $actualName")

                val done = ContentValues().apply {
                    put(MediaStore.MediaColumns.IS_PENDING, 0)
                }
                resolver.update(uri, done, null, null)
                if (savedSeq > 0) {
                    recordSavedImageSeq(savedSeq)
                }
                return Pair(folderLabel, actualName)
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
            var actualName = name
            var savedSeq = 0
            var dest = File(targetDir, actualName)
            if (numericParts != null) {
                var seq = numericParts.first
                actualName = formatSeqName(seq, numericParts.second)
                dest = File(targetDir, actualName)
                while (dest.exists() && seq < MAX_REASONABLE_SEQ) {
                    seq++
                    actualName = formatSeqName(seq, numericParts.second)
                    dest = File(targetDir, actualName)
                }
                savedSeq = seq
            }
            FileInputStream(src).use { inp ->
                FileOutputStream(dest).use { out ->
                    inp.copyTo(out, 65536)
                }
            }
            if (savedSeq > 0) {
                recordSavedImageSeq(savedSeq)
            }
            if (!isZip) {
                MediaScannerConnection.scanFile(
                    appContext,
                    arrayOf(dest.absolutePath),
                    arrayOf(mime),
                    null
                )
            }
            return Pair(if (isZip) "Download/MediaGrab" else "DCIM/MediaGrab", actualName)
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
            val (folder, actualName) = saveFileToGalleryDetailed(staged.absolutePath)
            val savedSeq = parseNumericImageSeq(actualName)
            if (savedSeq > 0) {
                ServerHolder.syncImageSeqPast(savedSeq)
            }
            DownloadOutcome(true, actualName, folder)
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

    companion object {
        private const val MAX_REASONABLE_SEQ = 999_999
        private val saveLock = Any()
        private val NUMERIC_IMG_RE = Regex("^(\\d+)\\.(jpe?g|png|webp|gif|heic|heif|avif|bmp)$", RegexOption.IGNORE_CASE)
        private val NUMERIC_NAME_PARTS_RE = Regex("^(\\d+)(\\.[A-Za-z0-9]+)$")

        @Volatile
        private var lastSavedImageSeq: Int = 0

        private fun recordSavedImageSeq(seq: Int) {
            if (seq in 1..MAX_REASONABLE_SEQ && seq > lastSavedImageSeq) {
                lastSavedImageSeq = seq
            }
        }
    }
}
