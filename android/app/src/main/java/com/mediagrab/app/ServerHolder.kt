package com.mediagrab.app

import android.content.Context
import com.chaquo.python.Python
import java.io.File

object ServerHolder {
    private val lock = Any()

    @Volatile
    private var boundPort: Int = 0

    fun ensureStarted(context: Context): Int {
        if (boundPort > 0) return boundPort
        synchronized(lock) {
            if (boundPort > 0) return boundPort
            val appCtx = context.applicationContext
            val configDir = File(appCtx.filesDir, "config").apply { mkdirs() }
            val stagingDir = File(appCtx.cacheDir, "staging").apply { mkdirs() }
            val saver = GallerySaver(appCtx)

            val py = Python.getInstance()
            val bridge = py.getModule("android_bridge")
            val port = bridge.callAttr(
                "start_server",
                configDir.absolutePath,
                stagingDir.absolutePath,
                saver
            ).toInt()
            boundPort = port
            return port
        }
    }
}
