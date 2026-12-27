package com.mediagrab.app

import android.annotation.SuppressLint
import android.app.Activity
import android.content.Intent
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.webkit.CookieManager
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AppCompatActivity
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat

/**
 * In-app WebView login helper that reads cookies strictly on-device via CookieManager
 * so users never have to manually copy/paste cookie strings from a PC browser.
 */
class CookieLoginActivity : AppCompatActivity() {

    private lateinit var webView: WebView
    private lateinit var progressBar: ProgressBar
    private var platform: String = "bilibili"

    private fun dp(v: Int): Int = (v * resources.displayMetrics.density).toInt()

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        platform = intent.getStringExtra(EXTRA_PLATFORM)?.lowercase()?.trim().orEmpty().ifBlank { "bilibili" }

        val (titleText, loginUrl, cookieDomains) = when (platform) {
            "xiaohongshu" -> Triple(
                "登录小红书获取 Cookie",
                "https://www.xiaohongshu.com/explore",
                listOf("https://www.xiaohongshu.com", "https://edith.xiaohongshu.com", "https://xiaohongshu.com")
            )
            "douyin" -> Triple(
                "登录抖音获取 Cookie",
                "https://www.iesdouyin.com/",
                listOf("https://www.douyin.com", "https://www.iesdouyin.com", "https://douyin.com")
            )
            else -> {
                platform = "bilibili"
                Triple(
                    "登录 B站 获取 Cookie",
                    "https://passport.bilibili.com/login",
                    listOf("https://www.bilibili.com", "https://api.bilibili.com", "https://bilibili.com")
                )
            }
        }

        WindowCompat.setDecorFitsSystemWindows(window, false)
        window.statusBarColor = Color.parseColor("#0A0F1A")
        window.navigationBarColor = Color.parseColor("#0A0F1A")
        val controller = WindowInsetsControllerCompat(window, window.decorView)
        controller.isAppearanceLightStatusBars = false
        controller.isAppearanceLightNavigationBars = false

        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setBackgroundColor(Color.parseColor("#05080F"))
            layoutParams = ViewGroup.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT
            )
        }

        val header = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setBackgroundColor(Color.parseColor("#0A0F1A"))
            setPadding(dp(12), dp(10), dp(12), dp(10))
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT
            )
        }

        val closeBtnBg = GradientDrawable().apply {
            setColor(Color.parseColor("#1A2333"))
            cornerRadius = dp(10).toFloat()
        }
        val closeBtn = Button(this).apply {
            text = "取消"
            isAllCaps = false
            textSize = 13f
            setTextColor(Color.parseColor("#CBD5E1"))
            background = closeBtnBg
            minimumHeight = dp(36)
            minimumWidth = dp(56)
            setPadding(dp(12), 0, dp(12), 0)
            setOnClickListener {
                setResult(Activity.RESULT_CANCELED)
                finish()
            }
        }

        val titleTv = TextView(this).apply {
            text = titleText
            textSize = 14.5f
            setTypeface(Typeface.DEFAULT, Typeface.BOLD)
            setTextColor(Color.parseColor("#F1F5F9"))
            gravity = Gravity.CENTER
            layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f).apply {
                marginStart = dp(8)
                marginEnd = dp(8)
            }
        }

        val saveBtnBg = GradientDrawable().apply {
            setColor(Color.parseColor("#2563EB"))
            cornerRadius = dp(10).toFloat()
        }
        val saveBtn = Button(this).apply {
            text = "完成保存"
            isAllCaps = false
            textSize = 13f
            setTypeface(Typeface.DEFAULT, Typeface.BOLD)
            setTextColor(Color.WHITE)
            background = saveBtnBg
            minimumHeight = dp(36)
            minimumWidth = dp(76)
            setPadding(dp(14), 0, dp(14), 0)
            setOnClickListener {
                val cookie = collectCookies(cookieDomains)
                if (cookie.isBlank()) {
                    Toast.makeText(this@CookieLoginActivity, "暂未读取到登录 Cookie，请先完成登录再点保存", Toast.LENGTH_SHORT).show()
                    return@setOnClickListener
                }
                val data = Intent().apply {
                    putExtra(EXTRA_PLATFORM, platform)
                    putExtra(EXTRA_COOKIE, cookie)
                }
                setResult(Activity.RESULT_OK, data)
                finish()
            }
        }

        header.addView(closeBtn)
        header.addView(titleTv)
        header.addView(saveBtn)
        root.addView(header)

        val tipTv = TextView(this).apply {
            text = "仅在手机本地读取 Cookie，用于解锁高清画质或通过验证，不会上传到任何第三方服务器。"
            textSize = 11.5f
            setTextColor(Color.parseColor("#94A3B8"))
            setBackgroundColor(Color.parseColor("#0F172A"))
            setPadding(dp(12), dp(6), dp(12), dp(6))
        }
        root.addView(tipTv)

        progressBar = ProgressBar(this, null, android.R.attr.progressBarStyleHorizontal).apply {
            max = 100
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                dp(3)
            )
        }
        root.addView(progressBar)

        webView = WebView(this).apply {
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                0,
                1f
            )
            settings.apply {
                javaScriptEnabled = true
                domStorageEnabled = true
                databaseEnabled = true
                useWideViewPort = true
                loadWithOverviewMode = true
                mixedContentMode = WebSettings.MIXED_CONTENT_COMPATIBILITY_MODE
                allowFileAccess = false
                allowContentAccess = false
                userAgentString =
                    "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Mobile Safari/537.36"
            }
        }
        CookieManager.getInstance().setAcceptCookie(true)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.LOLLIPOP) {
            CookieManager.getInstance().setAcceptThirdPartyCookies(webView, true)
        }

        webView.webChromeClient = object : WebChromeClient() {
            override fun onProgressChanged(view: WebView?, newProgress: Int) {
                progressBar.progress = newProgress
                progressBar.visibility = if (newProgress in 1..99) View.VISIBLE else View.GONE
            }
        }
        webView.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView?, request: WebResourceRequest?): Boolean {
                val u = request?.url ?: return false
                val scheme = u.scheme?.lowercase().orEmpty()
                return scheme != "http" && scheme != "https"
            }
        }

        root.addView(webView)
        setContentView(root)

        ViewCompat.setOnApplyWindowInsetsListener(root) { v, insets ->
            val bars = insets.getInsets(WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.displayCutout())
            val ime = insets.getInsets(WindowInsetsCompat.Type.ime())
            v.setPadding(bars.left, bars.top, bars.right, maxOf(bars.bottom, ime.bottom))
            insets
        }

        webView.loadUrl(loginUrl)
    }

    private fun collectCookies(domains: List<String>): String {
        val cm = CookieManager.getInstance()
        try {
            cm.flush()
        } catch (_: Exception) {
        }
        val merged = LinkedHashMap<String, String>()
        val allUrls = ArrayList<String>(domains)
        webView.url?.takeIf { it.startsWith("http") }?.let { allUrls.add(0, it) }
        for (url in allUrls) {
            val raw = try {
                cm.getCookie(url)
            } catch (_: Exception) {
                null
            } ?: continue
            raw.split(';').forEach { part ->
                val idx = part.indexOf('=')
                if (idx > 0) {
                    val k = part.substring(0, idx).trim()
                    val v = part.substring(idx + 1).trim()
                    if (k.isNotEmpty() && v.isNotEmpty() && !merged.containsKey(k)) {
                        merged[k] = v
                    }
                }
            }
        }
        return merged.entries.joinToString("; ") { "${it.key}=${it.value}" }
    }

    override fun onDestroy() {
        try {
            webView.stopLoading()
            webView.destroy()
        } catch (_: Exception) {
        }
        super.onDestroy()
    }

    companion object {
        const val EXTRA_PLATFORM = "platform"
        const val EXTRA_COOKIE = "cookie"
    }
}
