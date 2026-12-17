package com.xmum.attendance

import android.content.Context
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.net.wifi.SupplicantState
import android.net.wifi.WifiInfo
import android.net.wifi.WifiManager
import android.os.Build
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.net.HttpURLConnection
import java.net.URL
import java.net.URLEncoder
import java.util.UUID

data class WifiSnapshot(
    val ssid: String = "",
    val bssid: String = "",
    val band: String = "",
    val signalPct: Int? = null,
    val redacted: Boolean = false
)

data class ApMatchResult(
    val status: String, // matched, different_ap, unknown, off_campus, unavailable
    val matched: Boolean,
    val bssid: String = "",
    val roomName: String = ""
)

object RoomApManager {
    const val DEFAULT_REGISTRY_URL = "https://xmum-ap.149-118-48-80.sslip.io"
    private const val MIN_REPORT_SIGNAL_PCT = 55
    private const val HEARTBEAT_INTERVAL_MS = 24L * 60L * 60L * 1000L

    private val ROOM_RE = Regex("^[A-Z0-9#._/\\- ]{2,40}$")
    private val HEX_MAC_RE = Regex("^[0-9a-f]{12}$")
    private val FORBIDDEN_MACS = setOf("00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff", "02:00:00:00:00:00")
    private val CAMPUS_SSIDS = setOf("student", "student-5g", "student 5g")
    private val UUID_RE = Regex("^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
    private val fileLock = Any()

    fun normalizeRoomName(raw: String?): String {
        val cleaned = raw.orEmpty().trim().uppercase().replace(Regex("\\s+"), " ")
        return if (ROOM_RE.matches(cleaned)) cleaned else ""
    }

    fun normalizeBssid(raw: String?): String {
        val text = raw.orEmpty().trim()
        if (text.isEmpty() || text.contains("redacted", ignoreCase = true) || text.contains("unknown", ignoreCase = true)) {
            return ""
        }
        val hexOnly = if (text.contains(':') || text.contains('-')) {
            val parts = text.split(':', '-').filter { it.isNotEmpty() }
            if (parts.size == 6 && parts.all { it.length in 1..2 && it.all { c -> c.isDigit() || c.lowercaseChar() in 'a'..'f' } }) {
                parts.joinToString("") { it.padStart(2, '0').lowercase() }
            } else {
                text.replace(Regex("[^0-9a-fA-F]"), "").lowercase()
            }
        } else {
            text.replace(Regex("[^0-9a-fA-F]"), "").lowercase()
        }
        if (!HEX_MAC_RE.matches(hexOnly)) return ""
        val mac = hexOnly.chunked(2).joinToString(":")
        return if (mac in FORBIDDEN_MACS) "" else mac
    }

    fun isCampusSsid(ssid: String?): Boolean = ssid.orEmpty().trim().lowercase() in CAMPUS_SSIDS

    fun rssiToSignalPct(rssiDbm: Int?): Int? {
        if (rssiDbm == null || rssiDbm >= 0 || rssiDbm < -120) return null
        return (2 * (rssiDbm + 100)).coerceIn(0, 100)
    }

    fun frequencyToBand(freqMhz: Int, ssid: String = ""): String {
        return when {
            freqMhz >= 5900 -> "6 GHz"
            freqMhz >= 4900 -> "5 GHz"
            freqMhz in 2400..2500 -> "2.4 GHz"
            ssid.contains("5g", ignoreCase = true) -> "5 GHz"
            else -> ""
        }
    }

    private fun cleanWifiSsid(raw: String?): String {
        val cleaned = raw.orEmpty().trim().removeSurrounding("\"")
        return if (cleaned.equals("<unknown ssid>", ignoreCase = true) || cleaned.equals("unknown", ignoreCase = true)) {
            ""
        } else {
            cleaned.take(64)
        }
    }

    @Suppress("DEPRECATION")
    fun readCurrentWifiInfo(context: Context): WifiSnapshot {
        try {
            var capInfo: WifiInfo? = null
            val cm = context.getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager
            val caps = cm?.getNetworkCapabilities(cm.activeNetwork)
            if (cm != null) {
                if (caps == null) return WifiSnapshot()
                val hasWifi = caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI)
                val hasVpn = caps.hasTransport(NetworkCapabilities.TRANSPORT_VPN)
                if (!hasWifi && !hasVpn) return WifiSnapshot()
                if (!hasWifi && hasVpn && caps.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR)) {
                    return WifiSnapshot()
                }
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S && hasWifi) {
                    capInfo = caps.transportInfo as? WifiInfo
                }
            }
            // On Android 12+, synchronous ConnectivityManager.getNetworkCapabilities() always strips
            // SSID/BSSID unless using NetworkCallback(FLAG_INCLUDE_LOCATION_INFO). Fall back to
            // WifiManager.connectionInfo whenever capInfo is null or redacted (only while Wi-Fi is active).
            val capSsid = cleanWifiSsid(capInfo?.ssid)
            val capBssid = normalizeBssid(capInfo?.bssid)
            val wmInfo: WifiInfo? = if (capInfo == null || capSsid.isEmpty() || capBssid.isEmpty()) {
                val wm = context.applicationContext.getSystemService(Context.WIFI_SERVICE) as? WifiManager
                val info = wm?.connectionInfo
                if (info != null && info.supplicantState == SupplicantState.COMPLETED) info else null
            } else {
                null
            }
            val wifiInfo = when {
                wmInfo != null && (cleanWifiSsid(wmInfo.ssid).isNotEmpty() || normalizeBssid(wmInfo.bssid).isNotEmpty()) -> wmInfo
                capInfo != null -> capInfo
                else -> wmInfo
            } ?: return WifiSnapshot()

            val ssid = cleanWifiSsid(wifiInfo.ssid).ifEmpty { capSsid }
            val rawBssid = wifiInfo.bssid.orEmpty().trim()
            val bssid = normalizeBssid(rawBssid).ifEmpty { capBssid }
            val redacted = bssid.isEmpty() && rawBssid.equals("02:00:00:00:00:00", ignoreCase = true)
            val rssi = if (wifiInfo.rssi in -120..-1) wifiInfo.rssi else (capInfo?.rssi ?: wifiInfo.rssi)
            val freq = if (wifiInfo.frequency > 0) wifiInfo.frequency else (capInfo?.frequency ?: 0)
            val sigPct = rssiToSignalPct(rssi)
            val band = frequencyToBand(freq, ssid)
            return WifiSnapshot(ssid = ssid, bssid = bssid, band = band, signalPct = sigPct, redacted = redacted)
        } catch (_: Exception) {
            return WifiSnapshot()
        }
    }

    private fun loadJson(file: File): JSONObject = synchronized(fileLock) {
        try {
            if (file.isFile) JSONObject(file.readText(Charsets.UTF_8)) else JSONObject()
        } catch (_: Exception) {
            JSONObject()
        }
    }

    private fun saveJson(file: File, obj: JSONObject) = synchronized(fileLock) {
        var tmp: File? = null
        try {
            val parent = file.parentFile?.apply { mkdirs() }
            tmp = File.createTempFile(".${file.name}.", ".tmp", parent)
            tmp.writeText(obj.toString(2), Charsets.UTF_8)
            if (!tmp.renameTo(file)) {
                tmp.copyTo(file, overwrite = true)
                tmp.delete()
            }
        } catch (_: Exception) {
            try { tmp?.delete() } catch (_: Exception) {}
        }
    }

    private fun httpGet(urlStr: String, timeoutMs: Int = 3500): String? {
        var conn: HttpURLConnection? = null
        return try {
            conn = (URL(urlStr).openConnection() as HttpURLConnection).apply {
                requestMethod = "GET"
                connectTimeout = timeoutMs
                readTimeout = timeoutMs
                setRequestProperty("Accept", "application/json")
                setRequestProperty("User-Agent", "xmum-attendance-android-app")
            }
            if (conn.responseCode == 200) conn.inputStream.bufferedReader().use { it.readText() } else null
        } catch (_: Exception) {
            null
        } finally {
            conn?.disconnect()
        }
    }

    private fun httpPost(urlStr: String, body: JSONObject, timeoutMs: Int = 3500): Boolean {
        var conn: HttpURLConnection? = null
        return try {
            conn = (URL(urlStr).openConnection() as HttpURLConnection).apply {
                requestMethod = "POST"
                connectTimeout = timeoutMs
                readTimeout = timeoutMs
                doOutput = true
                setRequestProperty("Content-Type", "application/json")
                setRequestProperty("Accept", "application/json")
                setRequestProperty("User-Agent", "xmum-attendance-android-app")
            }
            conn.outputStream.use { it.write(body.toString().toByteArray(Charsets.UTF_8)) }
            conn.responseCode == 200
        } catch (_: Exception) {
            false
        } finally {
            conn?.disconnect()
        }
    }

    fun bssidPhysicalApBase(raw: String?): String {
        val mac = normalizeBssid(raw)
        if (mac.isEmpty()) return ""
        val parts = mac.split(":")
        val baseOctet = parts[5].toInt(16) and 0xE0
        return "${parts.take(5).joinToString(":")}:${"%02x".format(baseOctet)}"
    }

    fun checkRoomApMatch(
        roomName: String,
        wifi: WifiSnapshot,
        cacheFile: File,
        registryUrl: String = DEFAULT_REGISTRY_URL,
        fetchFn: ((String) -> String?)? = null
    ): ApMatchResult {
        val normRoom = normalizeRoomName(roomName)
        if (wifi.ssid.isNotEmpty() && !isCampusSsid(wifi.ssid)) {
            return ApMatchResult("off_campus", false, wifi.bssid, normRoom)
        }
        if (wifi.bssid.isEmpty()) {
            return ApMatchResult("unavailable", false, "", normRoom)
        }
        if (normRoom.isEmpty()) {
            return ApMatchResult("unknown", false, wifi.bssid, "")
        }

        val cache = loadJson(cacheFile)
        val entries = cache.optJSONArray(normRoom) ?: JSONArray().also { cache.put(normRoom, it) }
        val known = HashSet<String>()
        val knownBlocks = HashSet<String>()
        val otherRoomExact = HashSet<String>()
        val keys = cache.keys()
        while (keys.hasNext()) {
            val rk = keys.next()
            val arr = cache.optJSONArray(rk) ?: continue
            for (i in 0 until arr.length()) {
                val mac = normalizeBssid(arr.optJSONObject(i)?.optStr("bssid"))
                if (mac.isEmpty()) continue
                if (rk == normRoom) {
                    known.add(mac)
                    val blk = bssidPhysicalApBase(mac)
                    if (blk.isNotEmpty()) knownBlocks.add(blk)
                } else {
                    otherRoomExact.add(mac)
                }
            }
        }
        val curBlock = bssidPhysicalApBase(wifi.bssid)
        if (wifi.bssid in known || (curBlock.isNotEmpty() && curBlock in knownBlocks && wifi.bssid !in otherRoomExact)) {
            return ApMatchResult("matched", true, wifi.bssid, normRoom)
        }

        val url = "${registryUrl.trimEnd('/')}/api/v1/rooms/${URLEncoder.encode(normRoom, "UTF-8").replace("+", "%20")}"
        val raw = (fetchFn ?: { u -> httpGet(u) })(url)
        if (!raw.isNullOrBlank()) {
            try {
                val aps = JSONObject(raw).optJSONArray("aps") ?: JSONArray()
                synchronized(fileLock) {
                    val freshCache = loadJson(cacheFile)
                    val freshEntries = freshCache.optJSONArray(normRoom) ?: JSONArray().also { freshCache.put(normRoom, it) }
                    val existingOnDisk = HashSet<String>()
                    for (i in 0 until freshEntries.length()) {
                        val m = normalizeBssid(freshEntries.optJSONObject(i)?.optStr("bssid"))
                        if (m.isNotEmpty()) existingOnDisk.add(m)
                    }
                    var dirty = false
                    for (i in 0 until aps.length()) {
                        val item = aps.optJSONObject(i) ?: continue
                        val mac = normalizeBssid(item.optStr("bssid"))
                        if (mac.isNotEmpty()) {
                            known.add(mac)
                            val blk = bssidPhysicalApBase(mac)
                            if (blk.isNotEmpty()) knownBlocks.add(blk)
                            if (existingOnDisk.add(mac)) {
                                freshEntries.put(
                                    JSONObject().apply {
                                        put("roomName", normRoom)
                                        put("bssid", mac)
                                        put("ssid", item.optStr("ssid"))
                                        put("band", item.optStr("band"))
                                    }
                                )
                                dirty = true
                            }
                        }
                    }
                    if (dirty) saveJson(cacheFile, freshCache)
                }
            } catch (_: Exception) {
            }
        }

        if (known.isEmpty()) return ApMatchResult("unknown", false, wifi.bssid, normRoom)
        return if (wifi.bssid in known || (curBlock.isNotEmpty() && curBlock in knownBlocks && wifi.bssid !in otherRoomExact)) {
            ApMatchResult("matched", true, wifi.bssid, normRoom)
        } else {
            ApMatchResult("different_ap", false, wifi.bssid, normRoom)
        }
    }

    fun reportVerifiedRoomAp(
        roomName: String,
        wifi: WifiSnapshot,
        cacheFile: File,
        registryUrl: String = DEFAULT_REGISTRY_URL,
        postFn: ((String, JSONObject) -> Boolean)? = null
    ): Boolean {
        val normRoom = normalizeRoomName(roomName)
        if (normRoom.isEmpty() || wifi.bssid.isEmpty()) return false
        if (wifi.ssid.isNotEmpty() && !isCampusSsid(wifi.ssid)) return false
        if (wifi.signalPct != null && wifi.signalPct < MIN_REPORT_SIGNAL_PCT) return false

        synchronized(fileLock) {
            val cache = loadJson(cacheFile)
            val entries = cache.optJSONArray(normRoom) ?: JSONArray().also { cache.put(normRoom, it) }
            var found = false
            for (i in 0 until entries.length()) {
                val e = entries.optJSONObject(i) ?: continue
                if (normalizeBssid(e.optStr("bssid")) == wifi.bssid) {
                    found = true
                    break
                }
            }
            if (!found) {
                entries.put(
                    JSONObject().apply {
                        put("roomName", normRoom)
                        put("bssid", wifi.bssid)
                        put("ssid", wifi.ssid)
                        put("band", wifi.band)
                    }
                )
                saveJson(cacheFile, cache)
            }
        }

        val payload = JSONObject().apply {
            put("roomName", normRoom)
            put("bssid", wifi.bssid)
            put("ssid", wifi.ssid)
            put("band", wifi.band)
            if (wifi.signalPct != null) put("signalPct", wifi.signalPct)
        }
        val url = "${registryUrl.trimEnd('/')}/api/v1/rooms/report"
        return (postFn ?: { u, b -> httpPost(u, b) })(url, payload)
    }

    fun sendActiveHeartbeat(
        stateFile: File,
        appVersion: String,
        registryUrl: String = DEFAULT_REGISTRY_URL,
        nowMs: Long = System.currentTimeMillis(),
        postFn: ((String, JSONObject) -> Boolean)? = null
    ): Boolean {
        val installId: String = synchronized(fileLock) {
            val state = loadJson(stateFile)
            var id = state.optStr("installId").lowercase()
            if (!UUID_RE.matches(id)) {
                id = UUID.randomUUID().toString().lowercase()
                state.put("installId", id)
                saveJson(stateFile, state)
            }
            val lastMs = state.optLong("lastHeartbeatMs", 0L)
            val lastVer = state.optStr("lastHeartbeatVersion")
            if (lastMs > 0L && (nowMs - lastMs) < HEARTBEAT_INTERVAL_MS && lastVer == appVersion) {
                return false
            }
            id
        }
        val payload = JSONObject().apply {
            put("installId", installId)
            put("platform", "android")
            put("appVersion", appVersion)
        }
        val url = "${registryUrl.trimEnd('/')}/api/v1/heartbeat"
        val ok = (postFn ?: { u, b -> httpPost(u, b, 3000) })(url, payload)
        if (ok) {
            synchronized(fileLock) {
                val state = loadJson(stateFile)
                state.put("installId", installId)
                state.put("lastHeartbeatMs", nowMs)
                state.put("lastHeartbeatVersion", appVersion)
                saveJson(stateFile, state)
            }
        }
        return ok
    }
}
