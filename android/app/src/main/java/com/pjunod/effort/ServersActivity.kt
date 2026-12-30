package com.pjunod.effort

import android.Manifest
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import android.os.Bundle
import android.text.InputType
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.widget.ArrayAdapter
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ListView
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import com.google.android.material.appbar.MaterialToolbar
import kotlin.concurrent.thread

class ServersActivity : AppCompatActivity() {

    private sealed class Row {
        data class Header(val title: String) : Row()
        data class Item(val server: Server, val saved: Boolean) : Row()
        data class Note(val text: String) : Row()
    }

    private lateinit var store: ServerStore
    private lateinit var discovery: Discovery
    private lateinit var adapter: ArrayAdapter<Row>
    private lateinit var permissionBanner: LinearLayout
    private var nearby: List<Server> = emptyList()
    private var discoveryAllowed = false

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        store = ServerStore(this)
        discovery = Discovery(this) { list ->
            nearby = list
            refresh()
        }

        val dp = resources.displayMetrics.density
        val root = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }

        val toolbar = MaterialToolbar(this).apply {
            title = getString(R.string.servers_title)
            menu.add(0, MENU_ADD, 0, R.string.add_server)
                .setShowAsAction(android.view.MenuItem.SHOW_AS_ACTION_IF_ROOM)
            setOnMenuItemClickListener {
                if (it.itemId == MENU_ADD) showAddDialog()
                true
            }
        }
        root.addView(toolbar, LinearLayout.LayoutParams(-1, -2))

        permissionBanner = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding((16 * dp).toInt(), (8 * dp).toInt(), (16 * dp).toInt(), (8 * dp).toInt())
            visibility = View.GONE
            addView(TextView(context).apply { setText(R.string.no_permission) })
            addView(Button(context).apply {
                setText(R.string.grant)
                setOnClickListener { requestLocalNetwork() }
            })
        }
        root.addView(permissionBanner, LinearLayout.LayoutParams(-1, -2))

        adapter = object : ArrayAdapter<Row>(this, 0) {
            override fun getViewTypeCount() = 3
            override fun getItemViewType(position: Int) = when (getItem(position)) {
                is Row.Header -> 0
                is Row.Item -> 1
                else -> 2
            }
            override fun isEnabled(position: Int) = getItem(position) is Row.Item

            override fun getView(position: Int, convertView: View?, parent: ViewGroup): View {
                val pad = (16 * dp).toInt()
                return when (val row = getItem(position)!!) {
                    is Row.Header -> textView(convertView, parent).apply {
                        text = row.title
                        textSize = 13f
                        setPadding(pad, (16 * dp).toInt(), pad, (4 * dp).toInt())
                        setTextColor(resolveColor(androidx.appcompat.R.attr.colorPrimary))
                    }
                    is Row.Note -> textView(convertView, parent).apply {
                        text = row.text
                        textSize = 14f
                        setPadding(pad, (8 * dp).toInt(), pad, (8 * dp).toInt())
                    }
                    is Row.Item -> {
                        val box = (convertView as? LinearLayout) ?: LinearLayout(parent.context).apply {
                            orientation = LinearLayout.VERTICAL
                            setPadding(pad, (12 * dp).toInt(), pad, (12 * dp).toInt())
                            minimumHeight = (64 * dp).toInt()
                            gravity = Gravity.CENTER_VERTICAL
                            setBackgroundResource(resolveAttr(android.R.attr.selectableItemBackground))
                            addView(TextView(context).apply {
                                textSize = 16f
                                setTextColor(resolveColor(com.google.android.material.R.attr.colorOnSurface))
                            })
                            addView(TextView(context).apply {
                                textSize = 12f
                                typeface = android.graphics.Typeface.MONOSPACE
                                setTextColor(resolveColor(com.google.android.material.R.attr.colorOnSurfaceVariant))
                            })
                        }
                        (box.getChildAt(0) as TextView).text = row.server.name
                        (box.getChildAt(1) as TextView).text = row.server.url
                        box
                    }
                }
            }

            private fun textView(convertView: View?, parent: ViewGroup): TextView =
                (convertView as? TextView) ?: TextView(parent.context)
        }
        val list = ListView(this).apply {
            adapter = this@ServersActivity.adapter
            divider = null
            setOnItemClickListener { _, _, position, _ ->
                (adapter.getItem(position) as? Row.Item)?.let { open(it.server) }
            }
            setOnItemLongClickListener { _, _, position, _ ->
                (adapter.getItem(position) as? Row.Item)?.let { confirmAction(it) }
                true
            }
        }
        root.addView(list, LinearLayout.LayoutParams(-1, 0, 1f))
        setContentView(root)

        ViewCompat.setOnApplyWindowInsetsListener(root) { v, insets ->
            val bars = insets.getInsets(
                WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.displayCutout()
            )
            v.setPadding(bars.left, bars.top, bars.right, bars.bottom)
            insets
        }
        refresh()
        // Reopen the last dashboard on a cold start, so the app lands where you left it.
        if (intent.action == Intent.ACTION_VIEW) {
            if (savedInstanceState == null || savedInstanceState.getBoolean("pendingBrowser")) handleRecord()
        } else if (savedInstanceState == null) {
            val last = getSharedPreferences(PREFS, MODE_PRIVATE).getString(LAST, null)
            store.all().firstOrNull { it.url == last }?.let { open(it) }
        }
    }

    private var pendingBrowser = false

    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        outState.putBoolean("pendingBrowser", pendingBrowser)
    }

    private fun handleRecord() {
        val link = intent.data ?: return
        if (link.scheme != "effort" || link.encodedAuthority != "record" || link.fragment != null ||
            !link.encodedPath.orEmpty().matches(Regex("/E-[0-9A-F]{10}")) ||
            link.queryParameterNames != setOf("origin") || link.getQueryParameters("origin").size != 1) return
        val origin = canonicalOrigin(link.getQueryParameter("origin")) ?: return
        val id = link.lastPathSegment ?: return
        val server = store.all().firstOrNull { canonicalOrigin(it.url) == origin }
        if (server != null) {
            open(server, server.url.trimEnd('/') + "/#" + id)
        } else {
            pendingBrowser = true
            AlertDialog.Builder(this).setTitle("Open effort in browser?")
                .setMessage("$origin is not a saved Effort server.")
                .setNegativeButton("Cancel", null)
                .setPositiveButton("Open browser") { _, _ ->
                    try {
                        startActivity(Intent(Intent.ACTION_VIEW, android.net.Uri.parse("$origin/#$id")))
                    } catch (_: android.content.ActivityNotFoundException) {
                        Toast.makeText(this, R.string.no_app, Toast.LENGTH_SHORT).show()
                    }
                }.setOnDismissListener { pendingBrowser = false }.show()
        }
    }

    private fun canonicalOrigin(raw: String?): String? {
        val uri = raw?.let { runCatching { java.net.URI(it) }.getOrNull() } ?: return null
        val scheme = uri.scheme?.lowercase() ?: return null
        val host = uri.host?.lowercase() ?: return null
        if (scheme !in setOf("http", "https") || uri.rawUserInfo != null || uri.rawQuery != null ||
            uri.rawFragment != null || uri.rawPath !in listOf("", "/") ||
            (uri.port != -1 && uri.port !in 1..65535)) return null
        val port = uri.port.takeUnless { it == -1 || it == (if (scheme == "http") 80 else 443) }
        return "$scheme://$host" + (port?.let { ":$it" } ?: "")
    }

    override fun onStart() {
        super.onStart()
        startDiscoveryIfAllowed()
    }

    override fun onStop() {
        discovery.stop()
        super.onStop()
    }

    private fun needsLocalNetworkPermission() = Build.VERSION.SDK_INT >= 37

    private fun startDiscoveryIfAllowed() {
        val granted = !needsLocalNetworkPermission() ||
            checkSelfPermission(LOCAL_NETWORK) == PackageManager.PERMISSION_GRANTED
        discoveryAllowed = granted
        permissionBanner.visibility = if (granted) View.GONE else View.VISIBLE
        if (granted) discovery.start() else if (!askedOnce) {
            askedOnce = true
            requestLocalNetwork()
        }
        refresh()
    }

    private fun requestLocalNetwork() {
        requestPermissions(arrayOf(LOCAL_NETWORK), REQ_LOCAL_NETWORK)
    }

    @Deprecated("Deprecated in Java")
    override fun onRequestPermissionsResult(code: Int, perms: Array<out String>, results: IntArray) {
        @Suppress("DEPRECATION")
        super.onRequestPermissionsResult(code, perms, results)
        if (code == REQ_LOCAL_NETWORK) startDiscoveryIfAllowed()
    }

    private fun refresh() {
        val saved = store.all()
        val savedUrls = saved.map { it.url }.toSet()
        val visibleNearby = nearby.filter { it.url !in savedUrls }
        val rows = mutableListOf<Row>()
        if (discoveryAllowed) {
            rows += Row.Header(getString(R.string.nearby))
            if (visibleNearby.isEmpty()) rows += Row.Note(getString(R.string.searching))
            visibleNearby.forEach { rows += Row.Item(it, saved = false) }
        }
        if (saved.isNotEmpty()) {
            rows += Row.Header(getString(R.string.saved))
            saved.forEach { rows += Row.Item(it, saved = true) }
        }
        adapter.setNotifyOnChange(false)
        adapter.clear()
        adapter.addAll(rows)
        adapter.notifyDataSetChanged()
    }

    private fun open(server: Server, dashboard: String = server.url) {
        store.save(server)  // Opening a nearby server remembers it, as on iOS.
        getSharedPreferences(PREFS, MODE_PRIVATE).edit().putString(LAST, server.url).apply()
        refresh()
        startActivity(
            Intent(this, WebActivity::class.java)
                .putExtra(WebActivity.EXTRA_URL, dashboard)
                .putExtra(WebActivity.EXTRA_NAME, server.name)
        )
    }

    private fun confirmAction(item: Row.Item) {
        val title = if (item.saved) R.string.remove_title else R.string.save
        val action = if (item.saved) R.string.remove else R.string.save
        AlertDialog.Builder(this)
            .setTitle(title)
            .setMessage("${item.server.name}\n${item.server.url}")
            .setPositiveButton(action) { _, _ ->
                if (item.saved) store.remove(item.server.url) else store.save(item.server)
                refresh()
            }
            .setNegativeButton(R.string.cancel, null)
            .show()
    }

    private fun showAddDialog() {
        val dp = resources.displayMetrics.density
        val input = EditText(this).apply {
            hint = getString(R.string.url_hint)
            inputType = InputType.TYPE_TEXT_VARIATION_URI
            setSingleLine()
        }
        val box = LinearLayout(this).apply {
            setPadding((20 * dp).toInt(), (8 * dp).toInt(), (20 * dp).toInt(), 0)
            gravity = Gravity.CENTER_VERTICAL
            addView(input, LinearLayout.LayoutParams(-1, -2))
        }
        val dialog = AlertDialog.Builder(this)
            .setTitle(R.string.add_server)
            .setMessage(R.string.add_message)
            .setView(box)
            .setPositiveButton(R.string.save, null)
            .setNegativeButton(R.string.cancel, null)
            .create()
        dialog.setOnShowListener {
            val button = dialog.getButton(AlertDialog.BUTTON_POSITIVE)
            button.setOnClickListener {
                val url = Urls.normalize(input.text.toString())
                if (url == null) {
                    input.error = getString(R.string.not_registry)
                    return@setOnClickListener
                }
                button.isEnabled = false
                input.error = null
                Toast.makeText(this, R.string.checking, Toast.LENGTH_SHORT).show()
                thread {
                    val problem = Urls.checkEffortRegistry(url)
                    runOnUiThread {
                        if (isFinishing || isDestroyed) return@runOnUiThread
                        if (problem == null) {
                            val host = Regex("^https?://([^/]+)/").find(url)?.groupValues?.get(1) ?: url
                            store.save(Server(host, url))
                            dialog.dismiss()
                            refresh()
                        } else {
                            button.isEnabled = true
                            input.error = problem.ifEmpty { getString(R.string.not_registry) }
                        }
                    }
                }
            }
        }
        dialog.show()
    }

    private fun resolveAttr(attr: Int): Int {
        val tv = android.util.TypedValue()
        theme.resolveAttribute(attr, tv, true)
        return tv.resourceId
    }

    private fun resolveColor(attr: Int): Int {
        val tv = android.util.TypedValue()
        theme.resolveAttribute(attr, tv, true)
        return tv.data
    }

    private companion object {
        const val MENU_ADD = 1
        const val PREFS = "effort"
        const val LAST = "last_server"
        const val REQ_LOCAL_NETWORK = 7
        const val LOCAL_NETWORK = "android.permission.ACCESS_LOCAL_NETWORK"
        var askedOnce = false
    }
}
