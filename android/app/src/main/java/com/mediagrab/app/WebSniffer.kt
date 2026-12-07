package com.mediagrab.app

import android.annotation.SuppressLint
import android.content.Context
import android.net.Uri
import android.os.Handler
import android.os.Looper
import android.webkit.CookieManager
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import org.json.JSONArray
import org.json.JSONObject
import java.io.ByteArrayInputStream
import java.net.InetAddress
import java.util.Locale
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicReference

/**
 * Headless off-screen Android WebView media sniffer for JS-rendered webpages.
 * Strictly blocks loopback/private network requests and destroys the WebView immediately after sniffing.
 */
class WebSniffer(context: Context) {
    private val appContext = context.applicationContext
    private val mainHandler = Handler(Looper.getMainLooper())

    private fun isBlockedUri(uri: Uri?): Boolean {
        if (uri == null) return true
        val scheme = uri.scheme?.lowercase(Locale.ROOT).orEmpty()
        if (scheme != "http" && scheme != "https") return true
        val host = uri.host?.lowercase(Locale.ROOT)?.trim('[', ']').orEmpty()
        if (host.isBlank() || host == "localhost" || host == "localhost.localdomain") return true
        if (host.startsWith("127.") || host == "0.0.0.0" || host == "::1") return true
        if (host.startsWith("10.") || host.startsWith("192.168.") || host.startsWith("169.254.")) return true
        if (host.startsWith("172.")) {
            val second = host.split('.').getOrNull(1)?.toIntOrNull() ?: -1
            if (second in 16..31) return true
        }
        return false
    }

    private fun blockedResponse(): WebResourceResponse =
        WebResourceResponse(
            "text/plain",
            "utf-8",
            403,
            "Blocked",
            emptyMap(),
            ByteArrayInputStream(ByteArray(0))
        )

    private fun isJunkUrl(low: String): Boolean {
        return low.contains("doubleclick") ||
            low.contains("googlesyndication") ||
            low.contains("google-analytics") ||
            low.contains("googletagmanager") ||
            low.contains("/ads/") ||
            low.contains("favicon") ||
            low.contains("blank.mp4") ||
            low.contains("empty.mp4")
    }

    private fun isHlsUrl(low: String): Boolean {
        val path = low.substringBefore('?').substringBefore('#')
        return path.endsWith(".m3u8") || path.contains(".m3u8")
    }

    private fun isVideoUrl(low: String): Boolean {
        val path = low.substringBefore('?').substringBefore('#')
        if (path.endsWith(".mp4") || path.endsWith(".m4v") || path.endsWith(".webm") || path.endsWith(".mov")) {
            return true
        }
        return low.contains("mime=video") || low.contains("video/mp4") || low.contains("video%2fmp4")
    }

    private fun buildMediaEntry(url: String, reqHeaders: Map<String, String>?, pageUrl: String): JSONObject {
        val hdrs = JSONObject()
        hdrs.put("Referer", reqHeaders?.get("Referer") ?: reqHeaders?.get("referer") ?: pageUrl)
        reqHeaders?.forEach { (k, v) ->
            val kl = k.lowercase(Locale.ROOT)
            if ((kl == "origin" || kl == "user-agent") && v.isNotBlank()) {
                hdrs.put(k, v)
            }
        }
        try {
            val ck = CookieManager.getInstance().getCookie(url)
                ?: CookieManager.getInstance().getCookie(pageUrl)
            if (!ck.isNullOrBlank()) {
                hdrs.put("Cookie", ck)
            }
        } catch (_: Exception) {
        }
        return JSONObject().apply {
            put("url", url)
            put("headers", hdrs)
        }
    }

    /** Called synchronously from a Python worker thread; returns JSON payload of captured media. */
    @SuppressLint("SetJavaScriptEnabled")
    fun sniffUrlJson(targetUrl: String, timeoutSec: Int = 10): String {
        val targetUri = try {
            Uri.parse(targetUrl)
        } catch (_: Exception) {
            return "{}"
        }
        if (isBlockedUri(targetUri)) return "{}"

        // Quick DNS pre-check to prevent DNS rebinding onto loopback/private IPs.
        try {
            val host = targetUri.host.orEmpty()
            val addrs = InetAddress.getAllByName(host)
            if (addrs.any { it.isLoopbackAddress || it.isAnyLocalAddress || it.isLinkLocalAddress }) {
                return "{}"
            }
        } catch (_: Exception) {
        }

        val effectiveSec = timeoutSec.coerceIn(4, 15)
        val latch = CountDownLatch(1)
        val finished = AtomicBoolean(false)
        val earlyScheduled = AtomicBoolean(false)

        val videos = CopyOnWriteArrayList<JSONObject>()
        val hlsList = CopyOnWriteArrayList<JSONObject>()
        val images = CopyOnWriteArrayList<String>()
        val posters = CopyOnWriteArrayList<String>()
        val seenUrls = HashSet<String>()
        val seenLock = Any()

        val pageTitleRef = AtomicReference("")
        val webViewRef = AtomicReference<WebView?>(null)

        val pendingRunnables = CopyOnWriteArrayList<Runnable>()

        fun addUnique(url: String): Boolean = synchronized(seenLock) {
            if (url.isBlank() || seenUrls.contains(url)) return@synchronized false
            seenUrls.add(url)
            true
        }

        fun signalDone() {
            if (finished.compareAndSet(false, true)) {
                latch.countDown()
            }
        }

        fun scheduleEarlyFinish(delayMs: Long) {
            if (earlyScheduled.compareAndSet(false, true)) {
                val r = Runnable { signalDone() }
                pendingRunnables.add(r)
                mainHandler.postDelayed(r, delayMs)
            }
        }

        fun runDomProbe(wv: WebView) {
            if (finished.get()) return
            val js = """
                (function(){
                  var res = {title: document.title || '', videos: [], hls: [], posters: [], images: []};
                  try {
                    document.querySelectorAll('video').forEach(function(v){
                      if (v.poster) res.posters.push(v.poster);
                      if (v.currentSrc) res.videos.push(v.currentSrc);
                      if (v.src) res.videos.push(v.src);
                      v.querySelectorAll('source').forEach(function(s){
                        if (s.src) res.videos.push(s.src);
                      });
                      try { v.muted = true; if (v.paused) { var p = v.play(); if (p && p.catch) p.catch(function(){}); } } catch(e){}
                    });
                    if (window.performance && performance.getEntriesByType) {
                      performance.getEntriesByType('resource').forEach(function(e){
                        var u = String(e.name || '');
                        if (/\.m3u8(\?|#|$)/i.test(u)) res.hls.push(u);
                        else if (/\.(mp4|m4v|webm|mov)(\?|#|$)/i.test(u)) res.videos.push(u);
                      });
                    }
                    document.querySelectorAll('img').forEach(function(im){
                      var w = im.naturalWidth || 0, h = im.naturalHeight || 0;
                      var u = im.currentSrc || im.src || '';
                      if (u && w >= 420 && h >= 300 && res.images.length < 24) res.images.push(u);
                    });
                  } catch(e){}
                  return JSON.stringify(res);
                })();
            """.trimIndent()
            try {
                wv.evaluateJavascript(js) { raw ->
                    if (raw.isNullOrBlank() || raw == "null") return@evaluateJavascript
                    try {
                        val unquoted = JSONObject("{\"v\":$raw}").getString("v")
                        val obj = JSONObject(unquoted)
                        val t = obj.optString("title", "").trim()
                        if (t.isNotBlank()) pageTitleRef.set(t)
                        val pArr = obj.optJSONArray("posters")
                        if (pArr != null) {
                            for (i in 0 until pArr.length()) {
                                val pu = pArr.optString(i).trim()
                                if (pu.startsWith("http")) posters.add(pu)
                            }
                        }
                        val vArr = obj.optJSONArray("videos")
                        if (vArr != null) {
                            for (i in 0 until vArr.length()) {
                                val vu = vArr.optString(i).trim()
                                val low = vu.lowercase(Locale.ROOT)
                                if (!vu.startsWith("http") || isJunkUrl(low)) continue
                                if (isHlsUrl(low)) {
                                    if (addUnique(vu)) hlsList.add(buildMediaEntry(vu, null, targetUrl))
                                } else if (!low.startsWith("blob:")) {
                                    if (addUnique(vu)) videos.add(buildMediaEntry(vu, null, targetUrl))
                                }
                            }
                        }
                        val hArr = obj.optJSONArray("hls")
                        if (hArr != null) {
                            for (i in 0 until hArr.length()) {
                                val hu = hArr.optString(i).trim()
                                val low = hu.lowercase(Locale.ROOT)
                                if (hu.startsWith("http") && !isJunkUrl(low) && addUnique(hu)) {
                                    hlsList.add(buildMediaEntry(hu, null, targetUrl))
                                }
                            }
                        }
                        val iArr = obj.optJSONArray("images")
                        if (iArr != null) {
                            for (i in 0 until iArr.length()) {
                                val iu = iArr.optString(i).trim()
                                if (iu.startsWith("http") && !isJunkUrl(iu.lowercase(Locale.ROOT))) {
                                    images.add(iu)
                                }
                            }
                        }
                        if (videos.isNotEmpty() || hlsList.isNotEmpty()) {
                            scheduleEarlyFinish(900L)
                        }
                    } catch (_: Exception) {
                    }
                }
            } catch (_: Exception) {
            }
        }

        mainHandler.post {
            try {
                val wv = WebView(appContext)
                webViewRef.set(wv)
                wv.settings.apply {
                    javaScriptEnabled = true
                    domStorageEnabled = true
                    mediaPlaybackRequiresUserGesture = false
                    blockNetworkImage = false
                    loadsImagesAutomatically = true
                    mixedContentMode = WebSettings.MIXED_CONTENT_COMPATIBILITY_MODE
                    allowFileAccess = false
                    allowContentAccess = false
                    userAgentString =
                        "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36"
                }
                wv.webViewClient = object : WebViewClient() {
                    override fun shouldOverrideUrlLoading(view: WebView?, request: WebResourceRequest?): Boolean {
                        return isBlockedUri(request?.url)
                    }

                    override fun shouldInterceptRequest(
                        view: WebView?,
                        request: WebResourceRequest?
                    ): WebResourceResponse? {
                        val u = request?.url ?: return null
                        if (isBlockedUri(u)) return blockedResponse()
                        val urlStr = u.toString()
                        val low = urlStr.lowercase(Locale.ROOT)
                        if (!isJunkUrl(low)) {
                            if (isHlsUrl(low)) {
                                if (addUnique(urlStr)) {
                                    hlsList.add(buildMediaEntry(urlStr, request.requestHeaders, targetUrl))
                                    scheduleEarlyFinish(1300L)
                                }
                            } else if (isVideoUrl(low)) {
                                if (addUnique(urlStr)) {
                                    videos.add(buildMediaEntry(urlStr, request.requestHeaders, targetUrl))
                                    scheduleEarlyFinish(1300L)
                                }
                            }
                        }
                        return null
                    }

                    override fun onPageFinished(view: WebView?, url: String?) {
                        super.onPageFinished(view, url)
                        if (view == null || finished.get()) return
                        runDomProbe(view)
                        val p1 = Runnable { runDomProbe(view) }
                        val p2 = Runnable {
                            runDomProbe(view)
                            if (videos.isNotEmpty() || hlsList.isNotEmpty() || images.isNotEmpty()) {
                                scheduleEarlyFinish(500L)
                            }
                        }
                        pendingRunnables.add(p1)
                        pendingRunnables.add(p2)
                        mainHandler.postDelayed(p1, 1600L)
                        mainHandler.postDelayed(p2, 3600L)
                    }
                }
                wv.loadUrl(targetUrl)
            } catch (_: Exception) {
                signalDone()
            }
        }

        try {
            latch.await(effectiveSec.toLong(), TimeUnit.SECONDS)
        } catch (_: InterruptedException) {
        } finally {
            finished.set(true)
            val cleanupLatch = CountDownLatch(1)
            mainHandler.post {
                try {
                    pendingRunnables.forEach { mainHandler.removeCallbacks(it) }
                    webViewRef.getAndSet(null)?.apply {
                        stopLoading()
                        webViewClient = WebViewClient()
                        loadUrl("about:blank")
                        destroy()
                    }
                } catch (_: Exception) {
                } finally {
                    cleanupLatch.countDown()
                }
            }
            try {
                cleanupLatch.await(1500L, TimeUnit.MILLISECONDS)
            } catch (_: InterruptedException) {
            }
        }

        return JSONObject().apply {
            put("title", pageTitleRef.get().orEmpty())
            put("videos", JSONArray(videos))
            put("hls", JSONArray(hlsList))
            put("posters", JSONArray(posters.distinct()))
            put("images", JSONArray(images.distinct()))
        }.toString()
    }
}
