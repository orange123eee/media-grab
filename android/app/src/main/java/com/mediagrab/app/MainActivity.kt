package com.mediagrab.app

import android.Manifest
import android.annotation.SuppressLint
import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.webkit.JavascriptInterface
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.TextView
import android.widget.Toast
import androidx.activity.OnBackPressedCallback
import androidx.appcompat.app.AppCompatActivity
import androidx.core.app.ActivityCompat
import androidx.core.content.ContextCompat
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import org.json.JSONObject
import java.util.concurrent.Executors

class MainActivity : AppCompatActivity() {

    private lateinit var rootLayout: FrameLayout
    private lateinit var webView: WebView
    private lateinit var splashView: LinearLayout
    private lateinit var splashText: TextView
    private lateinit var fullscreenContainer: FrameLayout

    private lateinit var gallerySaver: GallerySaver
    private val mainHandler = Handler(Looper.getMainLooper())
    private val ioExecutor = Executors.newCachedThreadPool()

    private var pageReady = false
    private var pendingSharedText: String? = null
    private var customVideoView: View? = null
    private var customViewCallback: WebChromeClient.CustomViewCallback? = null
    private var lastBackPressedAt = 0L
    private var clipCheckRunnable: Runnable? = null

    private val prefs by lazy { getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE) }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        gallerySaver = GallerySaver(this)

        buildLayout()
        setupWebView()
        setupBackNavigation()
        maybeRequestLegacyStoragePermission()

        handleIncomingIntent(intent)
        bootServerAndLoad()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        handleIncomingIntent(intent)
    }

    override fun onWindowFocusChanged(hasFocus: Boolean) {
        super.onWindowFocusChanged(hasFocus)
        if (hasFocus && pageReady) {
            scheduleClipboardCheck(180L)
        }
    }

    override fun onDestroy() {
        clipCheckRunnable?.let { mainHandler.removeCallbacks(it) }
        try {
            webView.destroy()
        } catch (_: Exception) {
        }
        ioExecutor.shutdownNow()
        super.onDestroy()
    }

    private fun buildLayout() {
        rootLayout = FrameLayout(this).apply {
            setBackgroundColor(Color.parseColor("#06090F"))
            layoutParams = ViewGroup.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT
            )
        }

        webView = WebView(this).apply {
            setBackgroundColor(Color.parseColor("#06090F"))
            layoutParams = FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT
            )
        }
        rootLayout.addView(webView)

        splashText = TextView(this).apply {
            text = "正在启动内置解析引擎…"
            setTextColor(Color.parseColor("#94A3B8"))
            textSize = 14f
            gravity = Gravity.CENTER
            setPadding(0, 28, 0, 0)
        }

        splashView = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER
            setBackgroundColor(Color.parseColor("#06090F"))
            layoutParams = FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT
            )
            addView(ProgressBar(this@MainActivity))
            addView(splashText)
        }
        rootLayout.addView(splashView)

        fullscreenContainer = FrameLayout(this).apply {
            setBackgroundColor(Color.BLACK)
            visibility = View.GONE
            layoutParams = FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT
            )
        }
        rootLayout.addView(fullscreenContainer)

        setContentView(rootLayout)

        ViewCompat.setOnApplyWindowInsetsListener(rootLayout) { v, insets ->
            val bars = insets.getInsets(WindowInsetsCompat.Type.systemBars())
            v.setPadding(bars.left, bars.top, bars.right, bars.bottom)
            insets
        }
    }

    @SuppressLint("SetJavaScriptEnabled")
    private fun setupWebView() {
        webView.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            databaseEnabled = true
            mediaPlaybackRequiresUserGesture = false
            useWideViewPort = true
            loadWithOverviewMode = true
            mixedContentMode = WebSettings.MIXED_CONTENT_COMPATIBILITY_MODE
            cacheMode = WebSettings.LOAD_DEFAULT
            allowFileAccess = false
            allowContentAccess = true
            setSupportMultipleWindows(false)
        }

        webView.addJavascriptInterface(NativeBridge(), "MediaGrabNative")

        webView.webChromeClient = object : WebChromeClient() {
            override fun onShowCustomView(view: View?, callback: CustomViewCallback?) {
                if (view == null) return
                if (customVideoView != null) {
                    callback?.onCustomViewHidden()
                    return
                }
                customVideoView = view
                customViewCallback = callback
                fullscreenContainer.addView(
                    view,
                    FrameLayout.LayoutParams(
                        FrameLayout.LayoutParams.MATCH_PARENT,
                        FrameLayout.LayoutParams.MATCH_PARENT
                    )
                )
                fullscreenContainer.visibility = View.VISIBLE
                webView.visibility = View.GONE
            }

            override fun onHideCustomView() {
                exitCustomVideoView()
            }
        }

        webView.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView?, request: WebResourceRequest?): Boolean {
                val uri = request?.url ?: return false
                val host = (uri.host ?: "").lowercase()
                if (host == "127.0.0.1" || host == "localhost") {
                    return false
                }
                return try {
                    startActivity(Intent(Intent.ACTION_VIEW, uri))
                    true
                } catch (_: Exception) {
                    false
                }
            }

            override fun onPageFinished(view: WebView?, url: String?) {
                super.onPageFinished(view, url)
                pageReady = true
                splashView.visibility = View.GONE
                val shared = pendingSharedText
                if (!shared.isNullOrBlank()) {
                    pendingSharedText = null
                    deliverSharedText(shared)
                } else {
                    scheduleClipboardCheck(260L)
                }
            }
        }

        webView.setDownloadListener { url, _, contentDisposition, mimeType, _ ->
            if (url.isNullOrBlank()) return@setDownloadListener
            showNativeToast("正在保存到相册…")
            ioExecutor.execute {
                val res = gallerySaver.saveUrlFromLoopback(url, contentDisposition, mimeType)
                mainHandler.post {
                    if (res.ok) {
                        showNativeToast("已保存到 ${res.folder}")
                    } else {
                        showNativeToast("保存失败: ${res.error}")
                    }
                }
            }
        }
    }

    private fun exitCustomVideoView() {
        val view = customVideoView ?: return
        fullscreenContainer.removeView(view)
        fullscreenContainer.visibility = View.GONE
        webView.visibility = View.VISIBLE
        customVideoView = null
        try {
            customViewCallback?.onCustomViewHidden()
        } catch (_: Exception) {
        }
        customViewCallback = null
    }

    private fun setupBackNavigation() {
        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                if (customVideoView != null) {
                    exitCustomVideoView()
                    return
                }
                if (!pageReady) {
                    finish()
                    return
                }
                webView.evaluateJavascript(
                    "(function(){return !!(window.__handleNativeBack && window.__handleNativeBack());})()"
                ) { raw ->
                    if (raw == "true") return@evaluateJavascript
                    if (webView.canGoBack()) {
                        webView.goBack()
                    } else {
                        val now = System.currentTimeMillis()
                        if (now - lastBackPressedAt < 1800L) {
                            finish()
                        } else {
                            lastBackPressedAt = now
                            showNativeToast("再按一次返回退出")
                        }
                    }
                }
            }
        })
    }

    private fun maybeRequestLegacyStoragePermission() {
        if (Build.VERSION.SDK_INT <= Build.VERSION_CODES.P) {
            val granted = ContextCompat.checkSelfPermission(
                this,
                Manifest.permission.WRITE_EXTERNAL_STORAGE
            ) == PackageManager.PERMISSION_GRANTED
            if (!granted) {
                ActivityCompat.requestPermissions(
                    this,
                    arrayOf(Manifest.permission.WRITE_EXTERNAL_STORAGE),
                    1001
                )
            }
        }
    }

    private fun bootServerAndLoad() {
        ioExecutor.execute {
            try {
                val port = ServerHolder.ensureStarted(applicationContext)
                mainHandler.post {
                    if (!isFinishing && !isDestroyed) {
                        webView.loadUrl("http://127.0.0.1:$port/")
                    }
                }
            } catch (e: Exception) {
                mainHandler.post {
                    splashText.text = "本地引擎启动失败: ${e.message ?: e.javaClass.simpleName}"
                }
            }
        }
    }

    private fun handleIncomingIntent(intent: Intent?) {
        if (intent == null) return
        if (intent.action == Intent.ACTION_SEND && intent.type?.startsWith("text/") == true) {
            val shared = (intent.getStringExtra(Intent.EXTRA_TEXT)
                ?: intent.getStringExtra(Intent.EXTRA_SUBJECT))?.trim()
            if (!shared.isNullOrBlank()) {
                extractFirstHttpUrl(shared)?.let { saveLastSeenClipUrl(it) }
                if (pageReady) {
                    deliverSharedText(shared)
                } else {
                    pendingSharedText = shared
                }
            }
        }
    }

    private fun deliverSharedText(text: String) {
        val q = JSONObject.quote(text)
        webView.evaluateJavascript("window.__onNativeSharedText && window.__onNativeSharedText($q);", null)
    }

    private fun scheduleClipboardCheck(delayMs: Long) {
        clipCheckRunnable?.let { mainHandler.removeCallbacks(it) }
        val task = Runnable { checkClipboardForNewLink() }
        clipCheckRunnable = task
        mainHandler.postDelayed(task, delayMs)
    }

    private fun readClipboardText(): String {
        val cm = getSystemService(Context.CLIPBOARD_SERVICE) as? ClipboardManager ?: return ""
        val clip = try {
            cm.primaryClip
        } catch (_: Exception) {
            null
        } ?: return ""
        if (clip.itemCount <= 0) return ""
        return try {
            clip.getItemAt(0).coerceToText(this)?.toString()?.trim().orEmpty()
        } catch (_: Exception) {
            ""
        }
    }

    private fun extractFirstHttpUrl(text: String): String? {
        val matches = URL_REGEX.findAll(text).map {
            it.value.trimEnd('.', ',', ';', ':', '!', '?', ')', '"', '\'')
        }.filter { it.isNotBlank() }.toList()
        if (matches.isEmpty()) return null
        for (u in matches) {
            val host = try {
                Uri.parse(u).host?.lowercase().orEmpty()
            } catch (_: Exception) {
                ""
            }
            if (PRIORITY_HOSTS.any { d -> host == d || host.endsWith(".$d") }) {
                return u
            }
        }
        return matches.first()
    }

    private fun isLoopbackUrl(url: String): Boolean {
        val host = try {
            Uri.parse(url).host?.lowercase().orEmpty()
        } catch (_: Exception) {
            ""
        }
        return host == "127.0.0.1" || host == "localhost" || host == "::1" || host == "0.0.0.0"
    }

    private fun saveLastSeenClipUrl(url: String) {
        prefs.edit().putString(KEY_LAST_CLIP_URL, url).apply()
    }

    private fun checkClipboardForNewLink() {
        if (!pageReady || isFinishing || isDestroyed) return
        val raw = readClipboardText()
        if (raw.isBlank()) return
        val url = extractFirstHttpUrl(raw) ?: return
        if (isLoopbackUrl(url)) return

        val lastUrl = prefs.getString(KEY_LAST_CLIP_URL, "") ?: ""
        if (url == lastUrl) return

        saveLastSeenClipUrl(url)
        val qRaw = JSONObject.quote(raw)
        val qUrl = JSONObject.quote(url)
        webView.evaluateJavascript(
            "window.__onNativeClipboardLink && window.__onNativeClipboardLink($qRaw, $qUrl);",
            null
        )
    }

    private fun showNativeToast(msg: String) {
        Toast.makeText(this, msg, Toast.LENGTH_SHORT).show()
    }

    inner class NativeBridge {
        @JavascriptInterface
        fun isApp(): Boolean = true

        @JavascriptInterface
        fun getAppVersion(): String = BuildConfig.VERSION_NAME

        @JavascriptInterface
        fun readClipboard(): String {
            val txt = readClipboardText()
            extractFirstHttpUrl(txt)?.let {
                if (!isLoopbackUrl(it)) saveLastSeenClipUrl(it)
            }
            return txt
        }

        @JavascriptInterface
        fun writeClipboard(text: String): Boolean {
            return try {
                val cm = getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
                cm.setPrimaryClip(ClipData.newPlainText("MediaGrab", text))
                extractFirstHttpUrl(text)?.let { saveLastSeenClipUrl(it) }
                true
            } catch (_: Exception) {
                false
            }
        }

        @JavascriptInterface
        fun toast(msg: String) {
            mainHandler.post { showNativeToast(msg) }
        }
    }

    companion object {
        private const val PREFS_NAME = "media_grab_prefs"
        private const val KEY_LAST_CLIP_URL = "last_seen_clip_url"
        private val URL_REGEX = Regex("https?://[A-Za-z0-9\\-._~:/?#\\[\\]@!$&'()*+,;=%]+")
        private val PRIORITY_HOSTS = listOf(
            "douyin.com", "iesdouyin.com",
            "xhslink.com", "xhslink.cn", "xiaohongshu.com",
            "b23.tv", "bilibili.com", "bili2233.cn",
            "x.com", "twitter.com", "fxtwitter.com", "vxtwitter.com", "fixupx.com", "t.co"
        )
    }
}
