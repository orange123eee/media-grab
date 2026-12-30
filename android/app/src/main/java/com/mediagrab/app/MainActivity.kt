package com.mediagrab.app

import android.Manifest
import android.animation.ObjectAnimator
import android.animation.PropertyValuesHolder
import android.animation.ValueAnimator
import android.annotation.SuppressLint
import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.view.Gravity
import android.view.HapticFeedbackConstants
import android.view.View
import android.view.ViewGroup
import android.view.WindowManager
import android.view.animation.AccelerateDecelerateInterpolator
import android.view.animation.DecelerateInterpolator
import android.webkit.JavascriptInterface
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.TextView
import android.widget.Toast
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.app.ActivityCompat
import androidx.core.content.ContextCompat
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import org.json.JSONObject
import java.util.concurrent.Executors

class MainActivity : AppCompatActivity() {

    private lateinit var rootLayout: FrameLayout
    private lateinit var webView: WebView
    private lateinit var splashView: LinearLayout
    private lateinit var splashText: TextView
    private lateinit var fullscreenContainer: FrameLayout

    private lateinit var gallerySaver: GallerySaver
    private lateinit var appUpdater: AppUpdater
    private val mainHandler = Handler(Looper.getMainLooper())
    private val ioExecutor = Executors.newCachedThreadPool()

    private var pageReady = false
    private var splashHidden = false
    private var pendingSharedText: String? = null
    private var customVideoView: View? = null
    private var customViewCallback: WebChromeClient.CustomViewCallback? = null
    private var lastBackPressedAt = 0L
    private var clipCheckRunnable: Runnable? = null
    private var splashPulseAnim: ObjectAnimator? = null

    private val cookieLoginLauncher = registerForActivityResult(
        ActivityResultContracts.StartActivityForResult()
    ) { result ->
        if (result.resultCode == RESULT_OK && result.data != null) {
            val plat = result.data?.getStringExtra(CookieLoginActivity.EXTRA_PLATFORM).orEmpty()
            val ck = result.data?.getStringExtra(CookieLoginActivity.EXTRA_COOKIE).orEmpty()
            if (plat.isNotBlank() && ck.isNotBlank()) {
                val qp = JSONObject.quote(plat)
                val qc = JSONObject.quote(ck)
                mainHandler.post {
                    if (!isFinishing && !isDestroyed) {
                        performNativeHaptic("success")
                        webView.evaluateJavascript(
                            "window.__onNativeCookieCaptured && window.__onNativeCookieCaptured($qp,$qc);",
                            null
                        )
                    }
                }
            }
        }
    }

    private val prefs by lazy { getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE) }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setupEdgeToEdge()
        gallerySaver = GallerySaver(this)
        appUpdater = AppUpdater(this)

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

    override fun onResume() {
        super.onResume()
        ioExecutor.execute { ServerHolder.syncSystemProxy() }
    }

    override fun onWindowFocusChanged(hasFocus: Boolean) {
        super.onWindowFocusChanged(hasFocus)
        if (hasFocus && pageReady) {
            scheduleClipboardCheck(180L)
        }
    }

    override fun onDestroy() {
        clipCheckRunnable?.let { mainHandler.removeCallbacks(it) }
        splashPulseAnim?.cancel()
        try {
            webView.destroy()
        } catch (_: Exception) {
        }
        ioExecutor.shutdownNow()
        super.onDestroy()
    }

    private fun dp(v: Int): Int = (v * resources.displayMetrics.density).toInt()

    private fun setupEdgeToEdge() {
        WindowCompat.setDecorFitsSystemWindows(window, false)
        window.statusBarColor = Color.TRANSPARENT
        window.navigationBarColor = Color.TRANSPARENT
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            window.isNavigationBarContrastEnforced = false
        }
        val controller = WindowInsetsControllerCompat(window, window.decorView)
        controller.isAppearanceLightStatusBars = false
        controller.isAppearanceLightNavigationBars = false
    }

    private fun buildLayout() {
        val bgColor = Color.parseColor("#05080F")
        rootLayout = FrameLayout(this).apply {
            setBackgroundColor(bgColor)
            layoutParams = ViewGroup.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT
            )
        }

        webView = WebView(this).apply {
            setBackgroundColor(bgColor)
            overScrollMode = View.OVER_SCROLL_NEVER
            alpha = 0f
            translationY = dp(10).toFloat()
            layoutParams = FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT
            )
        }
        rootLayout.addView(webView)

        val splashBg = GradientDrawable(
            GradientDrawable.Orientation.TL_BR,
            intArrayOf(
                Color.parseColor("#0B1325"),
                Color.parseColor("#05080F"),
                Color.parseColor("#07101D")
            )
        )

        val iconBoxBg = GradientDrawable(
            GradientDrawable.Orientation.TL_BR,
            intArrayOf(Color.parseColor("#3B82F6"), Color.parseColor("#06B6D4"))
        ).apply {
            cornerRadius = dp(22).toFloat()
        }

        val iconBox = FrameLayout(this).apply {
            background = iconBoxBg
            elevation = dp(14).toFloat()
            layoutParams = LinearLayout.LayoutParams(dp(74), dp(74))
        }
        val iconImg = ImageView(this).apply {
            setImageResource(R.drawable.ic_launcher_foreground)
            scaleType = ImageView.ScaleType.FIT_CENTER
            layoutParams = FrameLayout.LayoutParams(dp(74), dp(74), Gravity.CENTER)
        }
        iconBox.addView(iconImg)

        val brandTitle = TextView(this).apply {
            text = "无水印提取"
            setTextColor(Color.parseColor("#F8FAFC"))
            textSize = 21f
            setTypeface(Typeface.DEFAULT, Typeface.BOLD)
            letterSpacing = 0.04f
            gravity = Gravity.CENTER
            setPadding(0, dp(18), 0, dp(6))
        }

        splashText = TextView(this).apply {
            text = "抖音 · 小红书 · B站 · X · 通用网页"
            setTextColor(Color.parseColor("#7E8DA6"))
            textSize = 12.5f
            gravity = Gravity.CENTER
        }

        splashView = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER
            background = splashBg
            layoutParams = FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT
            )
            addView(iconBox)
            addView(brandTitle)
            addView(splashText)
        }
        rootLayout.addView(splashView)

        splashPulseAnim = ObjectAnimator.ofPropertyValuesHolder(
            iconBox,
            PropertyValuesHolder.ofFloat(View.SCALE_X, 1f, 1.055f),
            PropertyValuesHolder.ofFloat(View.SCALE_Y, 1f, 1.055f),
            PropertyValuesHolder.ofFloat(View.ALPHA, 0.92f, 1f)
        ).apply {
            duration = 950L
            repeatCount = ValueAnimator.INFINITE
            repeatMode = ValueAnimator.REVERSE
            interpolator = AccelerateDecelerateInterpolator()
            start()
        }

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
            val bars = insets.getInsets(WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.displayCutout())
            val ime = insets.getInsets(WindowInsetsCompat.Type.ime())
            v.setPadding(0, 0, 0, ime.bottom)
            val density = resources.displayMetrics.density
            val topCss = (bars.top / density).toInt()
            val bottomCss = if (ime.bottom > 0) 8 else (bars.bottom / density).toInt()
            if (pageReady) {
                applySafeAreaToWeb(topCss, bottomCss)
            } else {
                rootLayout.setTag(R.id.tag_safe_insets, intArrayOf(topCss, bottomCss))
            }
            insets
        }
    }

    private fun applySafeAreaToWeb(topDp: Int, bottomDp: Int) {
        webView.evaluateJavascript(
            "document.documentElement.style.setProperty('--safe-top','${topDp}px');" +
                "document.documentElement.style.setProperty('--safe-bottom','${bottomDp}px');",
            null
        )
    }

    private fun revealWebViewSmoothly() {
        if (splashHidden) return
        splashHidden = true
        splashPulseAnim?.cancel()

        val savedInsets = rootLayout.getTag(R.id.tag_safe_insets) as? IntArray
        if (savedInsets != null && savedInsets.size == 2) {
            applySafeAreaToWeb(savedInsets[0], savedInsets[1])
        }

        webView.animate()
            .alpha(1f)
            .translationY(0f)
            .setDuration(280L)
            .setInterpolator(DecelerateInterpolator(1.8f))
            .start()

        splashView.animate()
            .alpha(0f)
            .scaleX(1.04f)
            .scaleY(1.04f)
            .setDuration(240L)
            .setInterpolator(DecelerateInterpolator())
            .withEndAction { splashView.visibility = View.GONE }
            .start()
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
                ViewCompat.requestApplyInsets(rootLayout)
                revealWebViewSmoothly()
                val shared = pendingSharedText
                if (!shared.isNullOrBlank()) {
                    pendingSharedText = null
                    deliverSharedText(shared)
                } else {
                    scheduleClipboardCheck(300L)
                }
            }
        }

        webView.setDownloadListener { url, _, contentDisposition, mimeType, _ ->
            if (url.isNullOrBlank()) return@setDownloadListener
            performNativeHaptic("light")
            showNativeToast("正在保存到相册…")
            ioExecutor.execute {
                val res = gallerySaver.saveUrlFromLoopback(url, contentDisposition, mimeType)
                mainHandler.post {
                    if (res.ok) {
                        performNativeHaptic("success")
                        val label = if (res.displayName.isNotBlank()) "已保存 ${res.displayName} 到 ${res.folder}" else "已保存到 ${res.folder}"
                        showNativeToast(label)
                    } else {
                        performNativeHaptic("error")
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
                    if (raw == "true") {
                        performNativeHaptic("light")
                        return@evaluateJavascript
                    }
                    if (webView.canGoBack()) {
                        webView.goBack()
                    } else {
                        val now = System.currentTimeMillis()
                        if (now - lastBackPressedAt < 1800L) {
                            finish()
                        } else {
                            lastBackPressedAt = now
                            performNativeHaptic("light")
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
                    splashPulseAnim?.cancel()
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
        performNativeHaptic("medium")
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

    private fun performNativeHaptic(kind: String) {
        val code = when (kind) {
            "success" -> if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                HapticFeedbackConstants.CONFIRM
            } else {
                HapticFeedbackConstants.CONTEXT_CLICK
            }
            "error" -> if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                HapticFeedbackConstants.REJECT
            } else {
                HapticFeedbackConstants.LONG_PRESS
            }
            "medium" -> HapticFeedbackConstants.CONTEXT_CLICK
            else -> HapticFeedbackConstants.CLOCK_TICK
        }
        try {
            rootLayout.performHapticFeedback(code)
        } catch (_: Exception) {
        }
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
        fun getAppVersionCode(): Int = BuildConfig.VERSION_CODE

        @JavascriptInterface
        fun getNativeShellVersion(): Int = BuildConfig.NATIVE_SHELL_VERSION

        @JavascriptInterface
        fun restartApp() {
            mainHandler.post {
                try {
                    val launch = packageManager.getLaunchIntentForPackage(packageName)
                    if (launch?.component != null) {
                        val restart = Intent.makeRestartActivityTask(launch.component)
                        startActivity(restart)
                    }
                } catch (_: Exception) {
                }
                Runtime.getRuntime().exit(0)
            }
        }

        @JavascriptInterface
        fun startApkUpdate(apkUrl: String, expectedSha256: String) {
            ioExecutor.execute {
                appUpdater.downloadAndInstallApk(
                    apkUrl = apkUrl,
                    expectedSha256 = expectedSha256,
                    onProgress = { pct, done, total ->
                        mainHandler.post {
                            if (!isFinishing && !isDestroyed) {
                                webView.evaluateJavascript(
                                    "window.__onNativeApkUpdateProgress && window.__onNativeApkUpdateProgress($pct,$done,$total);",
                                    null
                                )
                            }
                        }
                    },
                    onFinished = { ok, msg ->
                        mainHandler.post {
                            if (!isFinishing && !isDestroyed) {
                                performNativeHaptic(if (ok) "success" else "error")
                                val qMsg = JSONObject.quote(msg)
                                webView.evaluateJavascript(
                                    "window.__onNativeApkUpdateDone && window.__onNativeApkUpdateDone($ok,$qMsg);",
                                    null
                                )
                            }
                        }
                    }
                )
            }
        }

        @JavascriptInterface
        fun haptic(kind: String) {
            mainHandler.post { performNativeHaptic(kind) }
        }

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

        @JavascriptInterface
        fun setKeepAwake(enabled: Boolean) {
            mainHandler.post {
                try {
                    if (enabled) {
                        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
                    } else {
                        window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
                    }
                } catch (_: Exception) {
                }
            }
        }

        @JavascriptInterface
        fun openCookieLogin(platform: String) {
            mainHandler.post {
                try {
                    val intent = Intent(this@MainActivity, CookieLoginActivity::class.java).apply {
                        putExtra(CookieLoginActivity.EXTRA_PLATFORM, platform)
                    }
                    cookieLoginLauncher.launch(intent)
                } catch (e: Exception) {
                    showNativeToast("无法打开登录页: ${e.message ?: "未知错误"}")
                }
            }
        }

        @JavascriptInterface
        fun openGallery() {
            mainHandler.post {
                val intents = listOf(
                    Intent(Intent.ACTION_VIEW).apply { type = "image/*" },
                    Intent(Intent.ACTION_MAIN).apply { addCategory(Intent.CATEGORY_APP_GALLERY) }
                )
                for (it in intents) {
                    try {
                        startActivity(it)
                        return@post
                    } catch (_: Exception) {
                    }
                }
                showNativeToast("请直接打开系统相册查看 DCIM/MediaGrab")
            }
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
            "x.com", "twitter.com", "fxtwitter.com", "vxtwitter.com", "fixupx.com", "t.co",
            "t.me", "telegram.me", "telegram.dog"
        )
    }
}
