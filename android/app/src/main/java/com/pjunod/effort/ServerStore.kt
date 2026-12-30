package com.pjunod.effort

import android.content.Context
import androidx.core.content.edit
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL

data class Server(val name: String, val url: String)

/** Saved servers, persisted in SharedPreferences as "name\turl" lines. */
class ServerStore(context: Context) {
    private val prefs = context.getSharedPreferences("servers", Context.MODE_PRIVATE)

    fun all(): List<Server> =
        (prefs.getString(KEY, "") ?: "").lines().mapNotNull { line ->
            val parts = line.split('\t')
            if (parts.size == 2 && parts[1].isNotBlank()) Server(parts[0], parts[1]) else null
        }

    fun save(server: Server) {
        val list = all().filter { it.url != server.url } + server
        write(list)
    }

    fun remove(url: String) = write(all().filter { it.url != url })

    private fun write(list: List<Server>) {
        prefs.edit { putString(KEY, list.joinToString("\n") { "${it.name}\t${it.url}" }) }
    }

    private companion object {
        const val KEY = "list"
    }
}

object Urls {
    /** Normalizes user input to "http://host:port/" or returns null. */
    fun normalize(input: String): String? {
        var s = input.trim()
        if (s.isEmpty()) return null
        if (!s.contains("://")) s = "http://$s"
        val u = runCatching { URL(s) }.getOrNull() ?: return null
        if (u.protocol != "http" && u.protocol != "https") return null
        if (u.host.isNullOrEmpty()) return null
        val port = if (u.port > 0) ":${u.port}" else ""
        return "${u.protocol}://${u.host}$port/"
    }

    /**
     * Blocking (call off the main thread): checks that base/api/session answers like an effort
     * registry. Returns null when it does, otherwise the server's own error message (for example a
     * host-name rejection) or "" when the address is not an effort registry at all.
     * Retries once on a connection failure, since the server may be restarting.
     */
    fun checkEffortRegistry(base: String): String? {
        repeat(2) { attempt ->
            try {
                val c = URL(base + "api/session").openConnection() as HttpURLConnection
                c.connectTimeout = 5000
                c.readTimeout = 5000
                c.instanceFollowRedirects = false
                try {
                    val code = c.responseCode
                    val body = (if (code in 200..299) c.inputStream else c.errorStream)
                        ?.bufferedReader()?.use { it.readText() }.orEmpty()
                    val json = runCatching { JSONObject(body) }.getOrNull() ?: return ""
                    if (code == 200 && json.has("role") && json.has("mode")) return null
                    return json.optString("error", "")
                } finally {
                    c.disconnect()
                }
            } catch (e: java.io.IOException) {
                android.util.Log.w("Effort", "check $base failed (attempt ${attempt + 1})", e)
                if (attempt == 1) return ""
            }
        }
        return ""
    }
}
