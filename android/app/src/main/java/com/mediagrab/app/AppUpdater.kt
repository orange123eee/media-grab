package com.mediagrab.app

import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.provider.Settings
import androidx.core.content.FileProvider
import java.io.File
import java.io.FileOutputStream
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL
import java.security.MessageDigest
import java.util.Locale

class AppUpdater(context: Context) {
    private val appContext = context.applicationContext

    private fun isAllowedApkUrl(rawUrl: String): Boolean {
        val uri = try {
            Uri.parse(rawUrl)
        } catch (_: Exception) {
            return false
        }
        val scheme = uri.scheme?.lowercase(Locale.ROOT).orEmpty()
        val host = uri.host?.lowercase(Locale.ROOT).orEmpty()
        if (scheme != "https") return false
        return host == "github.com" ||
            host == "objects.githubusercontent.com" ||
            host == "release-assets.githubusercontent.com" ||
            host.endsWith(".githubusercontent.com")
    }

    fun downloadAndInstallApk(
        apkUrl: String,
        expectedSha256: String,
        onProgress: (pct: Int, doneBytes: Long, totalBytes: Long) -> Unit,
        onFinished: (ok: Boolean, message: String) -> Unit
    ) {
        if (!isAllowedApkUrl(apkUrl)) {
            onFinished(false, "已拦截非官方来源的更新地址")
            return
        }
        var lastErr: Exception? = null
        for (attempt in 1..2) {
            try {
                downloadAndInstallApkOnce(apkUrl, expectedSha256, onProgress, onFinished)
                return
            } catch (e: Exception) {
                lastErr = e
                if (attempt == 1) {
                    try {
                        Thread.sleep(400L)
                    } catch (_: InterruptedException) {
                    }
                }
            }
        }
        val msg = lastErr?.message ?: "更新下载失败"
        val low = msg.lowercase(Locale.ROOT)
        val hint = if (low.contains("timeout") || low.contains("timed out") || low.contains("ssl") || low.contains("reset") || low.contains("connect")) {
            "下载失败，请检查代理/梯子是否开启后重试：$msg"
        } else {
            msg
        }
        onFinished(false, hint)
    }

    private fun downloadAndInstallApkOnce(
        apkUrl: String,
        expectedSha256: String,
        onProgress: (pct: Int, doneBytes: Long, totalBytes: Long) -> Unit,
        onFinished: (ok: Boolean, message: String) -> Unit
    ) {
        val updatesDir = File(appContext.cacheDir, "updates").apply { mkdirs() }
        val partFile = File(updatesDir, "MediaGrab-update.apk.part")
        val targetFile = File(updatesDir, "MediaGrab-update.apk")
        var conn: HttpURLConnection? = null
        try {
            if (partFile.exists()) partFile.delete()
            var currentUrl = apkUrl
            var redirects = 0
            while (redirects < 6) {
                conn = (URL(currentUrl).openConnection() as HttpURLConnection).apply {
                    connectTimeout = 15000
                    readTimeout = 60000
                    instanceFollowRedirects = false
                    setRequestProperty("User-Agent", "MediaGrab-Android/${BuildConfig.VERSION_NAME}")
                }
                val code = conn.responseCode
                if (code in 300..399) {
                    val loc = conn.getHeaderField("Location").orEmpty()
                    conn.disconnect()
                    if (loc.isBlank()) throw IOException("下载重定向缺少目标地址")
                    currentUrl = URL(URL(currentUrl), loc).toString()
                    if (!isAllowedApkUrl(currentUrl)) {
                        throw IOException("重定向目标不在官方域名白名单中")
                    }
                    redirects++
                    continue
                }
                if (code !in 200..299) {
                    throw IOException("服务器返回 HTTP $code")
                }
                break
            }

            val activeConn = conn ?: throw IOException("无法建立更新下载连接")
            val totalBytes = activeConn.contentLengthLong
            val digest = MessageDigest.getInstance("SHA-256")
            var downloaded = 0L
            var lastEmitAt = 0L

            activeConn.inputStream.use { inp ->
                FileOutputStream(partFile).use { out ->
                    val buf = ByteArray(65536)
                    while (true) {
                        val n = inp.read(buf)
                        if (n <= 0) break
                        out.write(buf, 0, n)
                        digest.update(buf, 0, n)
                        downloaded += n
                        val now = System.currentTimeMillis()
                        if (now - lastEmitAt >= 180L) {
                            lastEmitAt = now
                            val pct = if (totalBytes > 0L) ((downloaded * 100L) / totalBytes).toInt().coerceIn(0, 99) else -1
                            onProgress(pct, downloaded, totalBytes)
                        }
                    }
                }
            }

            val actualSha = digest.digest().joinToString("") { "%02x".format(it) }
            val exp = expectedSha256.trim().lowercase(Locale.ROOT)
            if (exp.isNotBlank() && actualSha != exp) {
                partFile.delete()
                throw IOException("安装包 SHA-256 校验失败，请重试")
            }

            if (targetFile.exists()) targetFile.delete()
            if (!partFile.renameTo(targetFile)) {
                throw IOException("无法准备本地安装包文件")
            }
            onProgress(100, downloaded, if (totalBytes > 0L) totalBytes else downloaded)

            val launchMsg = triggerInstall(targetFile)
            onFinished(true, launchMsg)
        } catch (e: Exception) {
            try {
                partFile.delete()
            } catch (_: Exception) {
            }
            throw e
        } finally {
            try {
                conn?.disconnect()
            } catch (_: Exception) {
            }
        }
    }

    private fun triggerInstall(apkFile: File): String {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O && !appContext.packageManager.canRequestPackageInstalls()) {
            val permIntent = Intent(
                Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                Uri.parse("package:${appContext.packageName}")
            ).apply {
                addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            }
            appContext.startActivity(permIntent)
            return "请开启「允许来自此来源的应用」，返回后再次点击即可安装"
        }
        val uri = FileProvider.getUriForFile(
            appContext,
            "${appContext.packageName}.fileprovider",
            apkFile
        )
        val installIntent = Intent(Intent.ACTION_VIEW).apply {
            setDataAndType(uri, "application/vnd.android.package-archive")
            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
        }
        appContext.startActivity(installIntent)
        return "安装包已下载完成，正在拉起系统安装界面"
    }
}
