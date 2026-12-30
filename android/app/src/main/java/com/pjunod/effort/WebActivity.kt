package com.pjunod.effort

import android.annotation.SuppressLint
import android.content.ActivityNotFoundException
import android.content.Intent
import android.net.Uri
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.view.MenuItem
import android.webkit.CookieManager
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.LinearLayout
import android.widget.Toast
import androidx.activity.OnBackPressedCallback
import androidx.appcompat.app.AppCompatActivity
import androidx.core.net.toUri
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import com.google.android.material.appbar.MaterialToolbar

class WebActivity : AppCompatActivity() {

    private lateinit var webView: WebView
    private lateinit var serverHost: String

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val url = intent.getStringExtra(EXTRA_URL) ?: run { finish(); return }
        serverHost = url.toUri().host.orEmpty()

        val toolbar = MaterialToolbar(this).apply {
            title = intent.getStringExtra(EXTRA_NAME) ?: getString(R.string.app_name)
            setNavigationIcon(R.drawable.ic_back)
            setNavigationContentDescription(R.string.back_to_servers)
            setNavigationOnClickListener { finish() }
            menu.add(0, MENU_RELOAD, 0, R.string.reload)
                .setShowAsAction(MenuItem.SHOW_AS_ACTION_NEVER)
            setOnMenuItemClickListener {
                if (it.itemId == MENU_RELOAD) webView.reload()
                true
            }
        }

        webView = WebView(this).apply {
            settings.javaScriptEnabled = true
            settings.domStorageEnabled = true
            // Without a chrome client, window.confirm()/alert() silently return false; the dashboard
            // uses confirm() for board moves to Completed and for revoking devices.
            webChromeClient = WebChromeClient()
            webViewClient = object : WebViewClient() {
                override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
                    val uri = request.url
                    val web = uri.scheme == "http" || uri.scheme == "https"
                    if (web && uri.host.equals(serverHost, ignoreCase = true)) return false
                    openExternally(uri)
                    return true
                }
            }
        }
        CookieManager.getInstance().apply {
            setAcceptCookie(true)
            setAcceptThirdPartyCookies(webView, false)
        }

        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            addView(toolbar, LinearLayout.LayoutParams(-1, -2))
            addView(webView, LinearLayout.LayoutParams(-1, 0, 1f))
        }
        setContentView(root)
        ViewCompat.setOnApplyWindowInsetsListener(root) { v, insets ->
            val bars = insets.getInsets(
                WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.displayCutout()
            )
            val ime = insets.getInsets(WindowInsetsCompat.Type.ime())
            v.setPadding(bars.left, bars.top, bars.right, maxOf(bars.bottom, ime.bottom))
            insets
        }

        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                if (webView.canGoBack()) webView.goBack() else finish()
            }
        })

        if (savedInstanceState != null) webView.restoreState(savedInstanceState) else webView.loadUrl(url)
    }

    private fun openExternally(uri: Uri) {
        try {
            startActivity(Intent(Intent.ACTION_VIEW, uri).addCategory(Intent.CATEGORY_BROWSABLE))
        } catch (_: ActivityNotFoundException) {
            Toast.makeText(this, R.string.no_app, Toast.LENGTH_SHORT).show()
        }
    }

    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        webView.saveState(outState)
    }

    // The pairing cookie arrives on a fetch() response, not a page load. CookieManager keeps new cookies in
    // memory and writes them lazily, so a process kill before onPause would lose the pairing. Flush often.
    private val handler = Handler(Looper.getMainLooper())
    private val flusher = object : Runnable {
        override fun run() {
            CookieManager.getInstance().flush()
            handler.postDelayed(this, FLUSH_INTERVAL_MS)
        }
    }

    override fun onResume() {
        super.onResume()
        webView.onResume()
        handler.postDelayed(flusher, FLUSH_INTERVAL_MS)
    }

    override fun onPause() {
        handler.removeCallbacks(flusher)
        webView.onPause()
        CookieManager.getInstance().flush()
        super.onPause()
    }

    override fun onDestroy() {
        webView.destroy()
        super.onDestroy()
    }

    companion object {
        const val EXTRA_URL = "url"
        const val EXTRA_NAME = "name"
        private const val MENU_RELOAD = 1
        private const val FLUSH_INTERVAL_MS = 3_000L
    }
}
