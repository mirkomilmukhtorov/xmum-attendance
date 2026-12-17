package com.xmum.attendance

import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream
import java.net.HttpURLConnection
import java.net.URI
import java.net.URL
import java.security.MessageDigest
import java.util.zip.ZipFile

data class ReleaseUpdate(
    val version: String,
    val tag: String,
    val downloadUrl: String,
    val isDirectApk: Boolean = downloadUrl.lowercase().endsWith(".apk"),
    val expectedSha256: String = ""
)

data class DownloadProgress(
    val downloadedBytes: Long,
    val totalBytes: Long,
    val speedBps: Long,
    val progress: Float?
)

object UpdateChecker {
    private const val RELEASES_API_URL =
        "https://api.github.com/repos/mirkomilmukhtorov/xmum-attendance/releases/latest"
    private val ALLOWED_HOSTS = setOf(
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com"
    )
    private const val AUTO_FAIL_COOLDOWN_MS = 6L * 60L * 60L * 1000L

    fun shouldAutoDownload(
        failedVersion: String?,
        failedAtMs: Long,
        targetVersion: String,
        nowMs: Long = System.currentTimeMillis()
    ): Boolean {
        val target = targetVersion.trim().removePrefix("v").removePrefix("V")
        if (target.isEmpty()) return false
        val failed = failedVersion?.trim()?.removePrefix("v")?.removePrefix("V").orEmpty()
        if (failed != target) return true
        return failedAtMs <= 0L || (nowMs - failedAtMs) >= AUTO_FAIL_COOLDOWN_MS
    }

    fun sha256Hex(file: File): String {
        val md = MessageDigest.getInstance("SHA-256")
        FileInputStream(file).use { input ->
            val buf = ByteArray(32 * 1024)
            while (true) {
                val r = input.read(buf)
                if (r <= 0) break
                md.update(buf, 0, r)
            }
        }
        return md.digest().joinToString("") { "%02x".format(it) }
    }

    fun verifyApkFile(file: File, expectedSha256: String = ""): Boolean {
        if (!file.isFile || file.length() < 500_000L) return false
        val hasManifest = try {
            ZipFile(file).use { zf -> zf.getEntry("AndroidManifest.xml") != null }
        } catch (_: Exception) {
            false
        }
        if (!hasManifest) return false
        val want = expectedSha256.trim().lowercase()
        if (want.length == 64) {
            val actual = try { sha256Hex(file) } catch (_: Exception) { return false }
            if (actual != want) return false
        }
        return true
    }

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
            var assetSha256 = ""
            val assets = data.optJSONArray("assets") ?: JSONArray()
            for (i in 0 until assets.length()) {
                val a = assets.optJSONObject(i) ?: continue
                if (a.optString("name") == "XMUM-Attendance-Android.apk") {
                    val cand = a.optString("browser_download_url").trim()
                    if (isAllowedDownloadUrl(cand)) {
                        assetUrl = cand
                        val digest = a.optString("digest").trim()
                        if (digest.lowercase().startsWith("sha256:")) {
                            val hex = digest.substringAfter(':').trim().lowercase()
                            if (hex.length == 64 && hex.all { it in '0'..'9' || it in 'a'..'f' }) {
                                assetSha256 = hex
                            }
                        }
                    }
                    break
                }
            }
            val fallback = data.optString("html_url").trim().ifBlank {
                "https://github.com/mirkomilmukhtorov/xmum-attendance/releases/latest"
            }
            val finalUrl = assetUrl.ifBlank { if (isAllowedDownloadUrl(fallback)) fallback else return null }
            ReleaseUpdate(
                version = tag.removePrefix("v").removePrefix("V"),
                tag = tag,
                downloadUrl = finalUrl,
                isDirectApk = assetUrl.isNotBlank(),
                expectedSha256 = assetSha256
            )
        } catch (_: Exception) {
            null
        } finally {
            conn.disconnect()
        }
    }

    fun formatBytes(bytes: Long): String {
        val n = bytes.coerceAtLeast(0L)
        if (n < 1024L) return "$n B"
        if (n < 1024L * 1024L) return "${n / 1024L} KB"
        return String.format(java.util.Locale.US, "%.1f MB", n.toDouble() / (1024.0 * 1024.0))
    }

    fun formatDownloadDetail(p: DownloadProgress): String {
        val base = when {
            p.totalBytes > 0L && p.downloadedBytes > 0L ->
                "${formatBytes(p.downloadedBytes)} / ${formatBytes(p.totalBytes)}"
            p.downloadedBytes > 0L -> formatBytes(p.downloadedBytes)
            p.totalBytes > 0L -> "0.0 MB / ${formatBytes(p.totalBytes)}"
            else -> "Downloading package…"
        }
        return if (p.speedBps >= 1024L && (p.totalBytes <= 0L || p.downloadedBytes < p.totalBytes)) {
            "$base · ${formatBytes(p.speedBps)}/s"
        } else {
            base
        }
    }

    fun downloadApk(
        url: String,
        destFile: File,
        currentVersion: String = "1.0",
        expectedSha256: String = "",
        onProgress: ((DownloadProgress) -> Unit)? = null
    ): File {
        if (!isAllowedDownloadUrl(url)) {
            throw SecurityException("Refusing untrusted update URL")
        }
        var currentUrl = url.trim()
        var conn: HttpURLConnection? = null
        for (hop in 0..5) {
            val c = (URL(currentUrl).openConnection() as HttpURLConnection).apply {
                requestMethod = "GET"
                instanceFollowRedirects = false
                connectTimeout = 10_000
                readTimeout = 30_000
                setRequestProperty("User-Agent", "xmum-attendance-android/$currentVersion")
            }
            val code = c.responseCode
            if (code in setOf(301, 302, 303, 307, 308)) {
                val loc = c.getHeaderField("Location").orEmpty().trim()
                c.disconnect()
                if (loc.isEmpty()) throw IllegalStateException("Empty redirect location")
                val resolved = URI(currentUrl).resolve(loc).toString()
                if (!isAllowedDownloadUrl(resolved)) {
                    throw SecurityException("Blocked redirect to untrusted host")
                }
                currentUrl = resolved
                continue
            }
            if (code != 200) {
                c.disconnect()
                throw IllegalStateException("Download failed (HTTP $code)")
            }
            conn = c
            break
        }
        val activeConn = conn ?: throw IllegalStateException("Too many redirects while downloading update")
        destFile.parentFile?.mkdirs()
        val tmpFile = File(destFile.parentFile, "${destFile.name}.tmp")
        try {
            val total = activeConn.contentLengthLong.coerceAtLeast(0L)
            var downloaded = 0L
            val startNs = System.nanoTime()
            var lastEmitNs = 0L
            var lastSpeedNs = startNs
            var lastSpeedBytes = 0L
            var ewmaBps = 0.0
            val headerBytes = ByteArray(4)
            var headerCaptured = 0
            val digest = MessageDigest.getInstance("SHA-256")

            onProgress?.invoke(
                DownloadProgress(
                    downloadedBytes = 0L,
                    totalBytes = total,
                    speedBps = 0L,
                    progress = if (total > 0L) 0f else null
                )
            )

            activeConn.inputStream.use { input ->
                FileOutputStream(tmpFile).use { output ->
                    val buf = ByteArray(32 * 1024)
                    while (true) {
                        val read = input.read(buf)
                        if (read <= 0) break
                        if (headerCaptured < 4) {
                            val take = minOf(4 - headerCaptured, read)
                            System.arraycopy(buf, 0, headerBytes, headerCaptured, take)
                            headerCaptured += take
                        }
                        output.write(buf, 0, read)
                        digest.update(buf, 0, read)
                        downloaded += read
                        val nowNs = System.nanoTime()
                        val dtSpeed = (nowNs - lastSpeedNs) / 1e9
                        if (dtSpeed >= 0.12) {
                            val inst = (downloaded - lastSpeedBytes) / dtSpeed
                            ewmaBps = if (ewmaBps <= 0.0) inst else (0.35 * inst + 0.65 * ewmaBps)
                            lastSpeedNs = nowNs
                            lastSpeedBytes = downloaded
                        } else if (ewmaBps <= 0.0 && (nowNs - startNs) > 20_000_000L) {
                            ewmaBps = downloaded / ((nowNs - startNs) / 1e9)
                        }
                        val finished = total > 0L && downloaded >= total
                        if (onProgress != null && (finished || lastEmitNs == 0L || (nowNs - lastEmitNs) >= 80_000_000L)) {
                            lastEmitNs = nowNs
                            val prog = if (total > 0L) (downloaded.toFloat() / total.toFloat()).coerceIn(0f, 1f) else null
                            onProgress(
                                DownloadProgress(
                                    downloadedBytes = downloaded,
                                    totalBytes = total,
                                    speedBps = ewmaBps.toLong().coerceAtLeast(0L),
                                    progress = prog
                                )
                            )
                        }
                    }
                }
            }
            val isZipMagic = headerCaptured >= 4 &&
                headerBytes[0] == 0x50.toByte() &&
                headerBytes[1] == 0x4B.toByte() &&
                headerBytes[2] == 0x03.toByte() &&
                headerBytes[3] == 0x04.toByte()
            if (!isZipMagic || downloaded < 500_000L) {
                tmpFile.delete()
                throw IllegalStateException("Downloaded APK appears incomplete or invalid.")
            }
            val wantSha = expectedSha256.trim().lowercase()
            if (wantSha.length == 64) {
                val gotSha = digest.digest().joinToString("") { "%02x".format(it) }
                if (gotSha != wantSha) {
                    tmpFile.delete()
                    throw IllegalStateException("Downloaded APK failed checksum verification.")
                }
            }
            val hasManifest = try {
                ZipFile(tmpFile).use { zf -> zf.getEntry("AndroidManifest.xml") != null }
            } catch (_: Exception) {
                false
            }
            if (!hasManifest) {
                tmpFile.delete()
                throw IllegalStateException("Downloaded APK archive is corrupt.")
            }
            if (destFile.exists()) destFile.delete()
            if (!tmpFile.renameTo(destFile)) {
                tmpFile.copyTo(destFile, overwrite = true)
                tmpFile.delete()
            }
            onProgress?.invoke(
                DownloadProgress(
                    downloadedBytes = downloaded,
                    totalBytes = if (total > 0L) total else downloaded,
                    speedBps = ewmaBps.toLong().coerceAtLeast(0L),
                    progress = 1f
                )
            )
            return destFile
        } catch (t: Throwable) {
            tmpFile.delete()
            throw t
        } finally {
            activeConn.disconnect()
        }
    }
}
