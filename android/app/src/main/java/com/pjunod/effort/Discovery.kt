package com.pjunod.effort

import android.content.Context
import android.net.nsd.NsdManager
import android.net.nsd.NsdServiceInfo
import android.net.wifi.WifiManager
import android.os.Handler
import android.os.Looper
import android.os.Build
import java.net.Inet4Address
import java.net.InetAddress

/** Browses `_effort._tcp` via NsdManager and reports resolved servers on the main thread. */
@Suppress("DEPRECATION")
class Discovery(
    context: Context,
    private val onChange: (List<Server>) -> Unit,
) {
    private val nsd = context.getSystemService(Context.NSD_SERVICE) as NsdManager
    private val multicast =
        (context.applicationContext.getSystemService(Context.WIFI_SERVICE) as WifiManager)
            .createMulticastLock("effort-nsd").apply { setReferenceCounted(false) }
    private val main = Handler(Looper.getMainLooper())

    private val found = linkedMapOf<String, Server>() // keyed by service name
    private val queue = ArrayDeque<NsdServiceInfo>()
    private var resolving = false
    private var running = false

    private val listener = object : NsdManager.DiscoveryListener {
        override fun onDiscoveryStarted(serviceType: String) {}
        override fun onStartDiscoveryFailed(serviceType: String, errorCode: Int) {
            main.post { running = false }
        }
        override fun onStopDiscoveryFailed(serviceType: String, errorCode: Int) {}
        override fun onDiscoveryStopped(serviceType: String) {}

        override fun onServiceFound(info: NsdServiceInfo) {
            main.post {
                if (!running) return@post
                queue.addLast(info)
                resolveNext()
            }
        }

        override fun onServiceLost(info: NsdServiceInfo) {
            main.post {
                if (found.remove(info.serviceName) != null) publish()
            }
        }
    }

    fun start() {
        if (running) return
        running = true
        runCatching { multicast.acquire() }
        try {
            nsd.discoverServices("_effort._tcp", NsdManager.PROTOCOL_DNS_SD, listener)
        } catch (_: Exception) {
            running = false
        }
    }

    fun stop() {
        if (!running) return
        running = false
        queue.clear()
        resolving = false
        runCatching { nsd.stopServiceDiscovery(listener) }
        runCatching { multicast.release() }
    }

    private fun resolveNext() {
        if (resolving || queue.isEmpty()) return
        resolving = true
        val info = queue.removeFirst()
        try {
            nsd.resolveService(info, object : NsdManager.ResolveListener {
                override fun onResolveFailed(serviceInfo: NsdServiceInfo, errorCode: Int) {
                    main.post { resolving = false; resolveNext() }
                }

                override fun onServiceResolved(serviceInfo: NsdServiceInfo) {
                    main.post {
                        resolving = false
                        val addr = pickAddress(serviceInfo)
                        if (addr != null && running) {
                            val host = if (addr is Inet4Address) addr.hostAddress else "[${addr.hostAddress?.substringBefore('%')}]"
                            val txtPort = serviceInfo.attributes?.get("port")
                                ?.let { String(it) }?.toIntOrNull()
                            val port = txtPort ?: serviceInfo.port
                            found[serviceInfo.serviceName] =
                                Server(serviceInfo.serviceName, "http://$host:$port/")
                            publish()
                        }
                        resolveNext()
                    }
                }
            })
        } catch (_: Exception) {
            resolving = false
        }
    }

    /** Skips link-local (169.254/16, fe80::) addresses; prefers private IPv4. */
    private fun pickAddress(info: NsdServiceInfo): InetAddress? {
        val all: List<InetAddress> = if (Build.VERSION.SDK_INT >= 34) info.hostAddresses
        else listOfNotNull(info.host)
        val usable = all.filter { !it.isLinkLocalAddress && !it.isLoopbackAddress && !it.isAnyLocalAddress }
        return usable.firstOrNull { it is Inet4Address && it.isSiteLocalAddress }
            ?: usable.firstOrNull { it is Inet4Address }
            ?: usable.firstOrNull()
    }

    private fun publish() = onChange(found.values.toList())
}
