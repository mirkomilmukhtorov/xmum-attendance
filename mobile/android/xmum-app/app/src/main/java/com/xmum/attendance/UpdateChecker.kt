package com.xmum.attendance

import org.json.JSONArray
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URI
import java.net.URL

data class ReleaseUpdate(
    val version: String,
    val tag: String,
    val downloadUrl: String
)

object UpdateChecker {
    private const val RELEASES_API_URL =
        "https://api.github.com/repos/mirkomilmukhtorov/xmum-attendance/releases/latest"
    private val ALLOWED_HOSTS = setOf(
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com"
    )

    fun parseVersion(tag: String): List<Int> {
        val clean = tag.trim().removePrefix("v").removePrefix("V")
        if (clean.isEmpty()) return listOf(0)
        val parts = ArrayList<Int>()
        for (seg in clean.split('.')) {
            val digits = seg.takeWhile { it.isDigit() }
            if (digits.isEmpty()) break
            parts.add(digits.toInt())
        }
        return if (parts.isEmpty()) listOf(0) else parts
    }

    fun isNewerVersion(latest: String, current: String): Boolean {
        val a = parseVersion(latest)
        val b = parseVersion(current)
        val n = maxOf(a.size, b.size)
        for (i in 0 until n) {
            val av = a.getOrElse(i) { 0 }
            val bv = b.getOrElse(i) { 0 }
            if (av != bv) return av > bv
        }
        return false
    }

    fun isAllowedDownloadUrl(url: String): Boolean {
        return try {
            val uri = URI(url.trim())
            val scheme = uri.scheme?.lowercase().orEmpty()
            val host = uri.host?.lowercase()?.trimEnd('.').orEmpty()
            scheme == "https" && host.isNotEmpty() &&
                (host in ALLOWED_HOSTS || host.endsWith(".githubusercontent.com"))
        } catch (_: Exception) {
            false
        }
    }

    fun checkForUpdate(currentVersion: String): ReleaseUpdate? {
        val conn = (URL(RELEASES_API_URL).openConnection() as HttpURLConnection).apply {
            requestMethod = "GET"
            connectTimeout = 4000
            readTimeout = 4000
            setRequestProperty("Accept", "application/vnd.github+json")
            setRequestProperty("User-Agent", "xmum-attendance-android/$currentVersion")
        }
        return try {
            if (conn.responseCode != 200) return null
            val body = conn.inputStream.bufferedReader().use { it.readText() }
            val data = JSONObject(body)
            val tag = data.optString("tag_name").trim()
            if (tag.isEmpty() || !isNewerVersion(tag, currentVersion)) return null

            var assetUrl = ""
            val assets = data.optJSONArray("assets") ?: JSONArray()
            for (i in 0 until assets.length()) {
                val a = assets.optJSONObject(i) ?: continue
                if (a.optString("name") == "XMUM-Attendance-Android.apk") {
                    val cand = a.optString("browser_download_url").trim()
                    if (isAllowedDownloadUrl(cand)) {
                        assetUrl = cand
                    }
                    break
                }
            }
            val fallback = data.optString("html_url").trim().ifBlank {
                "https://github.com/mirkomilmukhtorov/xmum-attendance/releases/latest"
            }
            val finalUrl = assetUrl.ifBlank { if (isAllowedDownloadUrl(fallback)) fallback else return null }
            ReleaseUpdate(version = tag.removePrefix("v").removePrefix("V"), tag = tag, downloadUrl = finalUrl)
        } catch (_: Exception) {
            null
        } finally {
            conn.disconnect()
        }
    }
}
