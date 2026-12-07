package com.mediagrab.app

import android.content.Context
import com.chaquo.python.Python
import java.io.File

object ServerHolder {
    private val lock = Any()

    @Volatile
    private var boundPort: Int = 0

    private fun readSystemProxyUrl(scheme: String): String {
        val host = System.getProperty("$scheme.proxyHost")?.trim().orEmpty()
        val port = System.getProperty("$scheme.proxyPort")?.trim().orEmpty()
        if (host.isBlank() || port.isBlank()) return ""
        return "http://$host:$port"
    }

    fun syncSystemProxy() {
        if (boundPort <= 0) return
        try {
            val httpProxy = readSystemProxyUrl("http")
            val httpsProxy = readSystemProxyUrl("https").ifBlank { httpProxy }
            val py = Python.getInstance()
            val bridge = py.getModule("android_bridge")
            bridge.callAttr("sync_proxy", httpProxy, httpsProxy)
        } catch (_: Exception) {
        }
    }

    fun syncImageSeqPast(usedSeq: Int) {
        if (boundPort <= 0 || usedSeq <= 0) return
        try {
            val py = Python.getInstance()
            val bridge = py.getModule("android_bridge")
            bridge.callAttr("advance_image_seq", usedSeq)
        } catch (_: Exception) {
        }
    }

    fun ensureStarted(context: Context): Int {
        if (boundPort > 0) {
            syncSystemProxy()
            return boundPort
        }
        synchronized(lock) {
            if (boundPort > 0) {
                syncSystemProxy()
                return boundPort
            }
            val appCtx = context.applicationContext
            val configDir = File(appCtx.filesDir, "config").apply { mkdirs() }
            val stagingDir = File(appCtx.cacheDir, "staging").apply { mkdirs() }
            val saver = GallerySaver(appCtx)
            val muxer = NativeMuxer()
            val sniffer = WebSniffer(appCtx)

            val httpProxy = readSystemProxyUrl("http")
            val httpsProxy = readSystemProxyUrl("https").ifBlank { httpProxy }

            val py = Python.getInstance()
            val bridge = py.getModule("android_bridge")
            bridge.callAttr("sync_proxy", httpProxy, httpsProxy)
            val port = bridge.callAttr(
                "start_server",
                configDir.absolutePath,
                stagingDir.absolutePath,
                saver,
                muxer,
                sniffer,
                BuildConfig.VERSION_CODE,
                BuildConfig.VERSION_NAME,
                BuildConfig.NATIVE_SHELL_VERSION
            ).toInt()
            boundPort = port
            return port
        }
    }
}
