package com.xmum.attendance

import org.json.JSONArray
import org.json.JSONObject
import java.io.BufferedInputStream
import java.io.ByteArrayOutputStream
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL
import java.net.URLEncoder
import java.time.LocalDate
import java.time.ZoneOffset
import java.time.ZonedDateTime
import java.time.format.DateTimeFormatter
import java.util.Locale
import java.util.concurrent.Callable
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.ExecutionException
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicLong

/**
 * Android's platform org.json.JSONObject.optString() returns literal "null" for JSONObject.NULL.
 * Always use optStr() so JSON null maps cleanly to "".
 */
internal fun JSONObject.optStr(key: String): String {
    val v = opt(key)
    return if (v == null || v == JSONObject.NULL) "" else v.toString().trim()
}

class AuthError(message: String, val casCode: String = "") : Exception(message)
class PortalError(message: String) : Exception(message)

data class ClassSession(
    val arrangeDate: String,
    val courseCode: String,
    val courseName: String,
    val roomName: String,
    val roomNumber: String,
    val startClassTime: String,
    val endClassTime: String,
    val settingId: String?,
    val attendanceStatus: String,
    val signInStatus: String,
    val studentCourseSign: String = "",
    val isEnd: Boolean = false,
    val teacherMarkedAbsentLocked: Boolean = false,
    val courseId: String = "",
    val week: String = "",
    val backGroundColor: String = "",
    val studentOtherStatus: String = "",
    val notEnrolled: Boolean = false,
    val attendanceMethod: String = "",
    val attendanceStatusName: String = ""
) {
    val title: String
        get() = listOf(courseCode, courseName).filter { it.isNotBlank() }.joinToString(" ").ifBlank { "Class" }

    val statusCode: String
        get() {
            val a = attendanceStatus.trim()
            val s = signInStatus.trim()
            if (a == "1" || s == "1") return "1"
            return if (a.isNotEmpty()) a else s
        }

    val isSignedIn: Boolean get() = statusCode == "1"

    val isNotApplicable: Boolean
        get() = statusCode == "2" || notEnrolled || studentOtherStatus.trim() in setOf("1", "2", "4", "5", "6")

    val isOnLeave: Boolean
        get() = !isSignedIn && studentOtherStatus.trim() == "3"

    val isAttendanceClosed: Boolean
        get() = studentCourseSign.trim() == "2" || isEnd

    fun isClassTimeEnded(todayIso: String? = null, nowHHmm: String? = null): Boolean {
        if (backGroundColor.trim() == "2") return true
        val dateStr = arrangeDate.trim().take(10)
        val hasExplicitTime = (todayIso != null) || (nowHHmm != null)
        if (!hasExplicitTime && dateStr.isEmpty()) return false

        val refDate = (todayIso ?: AttendanceClient.getMytDateIso()).trim().take(10)
        val refHHmm = (nowHHmm ?: AttendanceClient.getMytHHmm()).trim()
        if (dateStr.isNotEmpty() && refDate.isNotEmpty()) {
            if (dateStr < refDate) return true
            if (dateStr > refDate) return false
        }
        val endM = AttendanceClient.toMinutes(endClassTime)
        val nowM = AttendanceClient.toMinutes(refHHmm)
        return endM >= 0 && nowM >= 0 && nowM > endM
    }

    fun isEnded(todayIso: String? = null, nowHHmm: String? = null): Boolean {
        if (isAttendanceClosed) return true
        return isClassTimeEnded(todayIso, nowHHmm)
    }

    fun isOpenForStudentAt(todayIso: String? = null, nowHHmm: String? = null): Boolean {
        if (settingId.isNullOrBlank() || statusCode == "1" || statusCode == "2") return false
        if (isNotApplicable || isOnLeave) return false
        if (teacherMarkedAbsentLocked) return false
        if (isEnded(todayIso, nowHHmm)) return false
        if (statusCode.isEmpty() && (backGroundColor.isNotBlank() || studentCourseSign.isNotBlank() || attendanceStatusName.isNotBlank())) {
            return false
        }
        val dateStr = arrangeDate.trim().take(10)
        if (dateStr.isNotEmpty()) {
            val refDate = (todayIso ?: AttendanceClient.getMytDateIso()).trim().take(10)
            if (refDate.isNotEmpty() && dateStr > refDate) return false
        }
        return true
    }

    val isOpenForStudent: Boolean get() = isOpenForStudentAt()
}

data class PortalSession(
    val authToken: String,
    val cookies: MutableMap<String, String>,
    val extraHeaders: Map<String, String>
)

data class CachedPortalSession(
    val session: PortalSession?,
    val semesterId: String,
    val savedAtMs: Long,
    val semesterSavedAtMs: Long,
    val openClass: ClassSession? = null
)

data class CheckinOutcome(
    val status: String, // signed_in, already_signed_in, none_open, status_only, failed
    val dateIso: String,
    val semesterId: String,
    val classes: List<ClassSession>,
    val primaryClass: ClassSession? = null,
    val message: String = "",
    val needsPin: Boolean = false,
    val session: PortalSession? = null,
    val needsVerify: Boolean = false
)

data class CourseAttendanceStat(
    val courseId: String,
    val courseCode: String,
    val courseName: String,
    val title: String,
    val ratePercent: Int?,
    val rateLabel: String,
    val rateTone: String, // success, warn, danger, neutral
    val attendedCount: Int,
    val absentCount: Int,
    val attendedHours: Double,
    val absentHours: Double,
    val conductedHours: Double,
    val remainingCount: Int,
    val remainingHours: Double,
    val safeSkipHours: Double,
    val safeSkipMin: Int,
    val safeSkipMax: Int,
    val skipLabel: String,
    val skipTone: String, // success, warn, danger, neutral
    val meta: String,
    val noPhysicalClass: Boolean = false
)

data class AttendanceSummary(
    val semesterId: String,
    val thresholdPercent: Int,
    val overallRatePercent: Int?,
    val atRiskCount: Int,
    val courses: List<CourseAttendanceStat>,
    val session: PortalSession? = null,
    val semesterClasses: List<ClassSession> = emptyList()
)

data class AcademicCalendar(
    val semesterId: String,
    val totalWeeks: Int,
    val currentWeek: Int?,
    val weeksByDate: Map<String, Int>,
    val holidaysByDate: Map<String, String>
)

data class DateCalendarInfo(
    val week: Int?,
    val weekLabel: String,
    val holiday: String
)

object AttendanceClient {
    private const val CAS_BASE = "https://cas.xmu.edu.my/lyuapServer"
    private const val ACAD_BASE = "https://acad.xmu.edu.my"
    private const val SHIRO_CAS_URL = "$ACAD_BASE/pc/shiro-cas"
    private const val TRY_LOGIN_URL = "$ACAD_BASE/pc/tryLoginUserInfo"
    const val PORTAL_ATTENDANCE_URL = "$ACAD_BASE/pc/#/ly-cea-mlxyjw-jxgc-ktkq/student/myAttendance?index=grd"
    const val SESSION_CACHE_TTL_MS = 4L * 60L * 60L * 1000L
    const val SEMESTER_CACHE_TTL_MS = 14L * 24L * 60L * 60L * 1000L
    const val OPEN_CLASS_CACHE_TTL_MS = 3L * 60L * 1000L
    private const val PREWARM_MIN_INTERVAL_MS = 10_000L
    private val prewarmInFlight = AtomicBoolean(false)
    private val lastPrewarmMs = AtomicLong(0L)
    private const val DESKTOP_UA =
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) " +
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"

    private val MYT_OFFSET: ZoneOffset = ZoneOffset.ofHours(8)
    private val PIN_KEYWORDS = listOf("code", "pin", "验证码", "签到码", "口令")
    private val EXPLICIT_CLOSED_KEYWORDS = listOf("ended", "closed", "expired", "已结束", "已关闭", "已过期", "已停止")
    private val CLOSED_KEYWORDS = listOf(
        "has ended", "already ended", "attendance ended", "ended", "closed", "expired",
        "not started", "not start", "not open", "not begun", "can no longer sign in",
        "no longer sign in", "cannot sign in", "not applicable", "marked this attendance as absent",
        "已结束", "考勤已结束", "签到已结束", "已关闭", "已过期", "已超时",
        "未开始", "未发起", "尚未开始", "不能再签到", "不可签到", "标记为缺勤", "已停止"
    )

    private val CAS_AUTH_MESSAGES = mapOf(
        "PASSERROR" to "CAS rejected your password for this Student ID. Update your password to continue.",
        "NOUSER" to "XMUM CAS did not recognize this Student ID. Check your Student ID and password.",
        "USERLOCK" to "Your XMUM CAS account is temporarily locked. Unlock it first, then try again.",
        "USERDISABLED" to "Your XMUM CAS account is disabled. Contact XMUM IT support."
    )

    fun isPinError(message: String): Boolean {
        val low = message.lowercase()
        return PIN_KEYWORDS.any { low.contains(it) } && EXPLICIT_CLOSED_KEYWORDS.none { low.contains(it) }
    }

    fun isClosedOrEndedError(message: String): Boolean {
        val low = message.trim().lowercase()
        if (low.isEmpty()) return false
        if (PIN_KEYWORDS.any { low.contains(it) } && EXPLICIT_CLOSED_KEYWORDS.none { low.contains(it) }) return false
        return CLOSED_KEYWORDS.any { low.contains(it) }
    }

    fun classifyClassBadge(
        cls: ClassSession,
        dayOffset: Long = 0L,
        todayIso: String? = null,
        nowHHmm: String? = null
    ): Pair<String, String> {
        val openNow = dayOffset == 0L && cls.isOpenForStudentAt(todayIso, nowHHmm)
        val closedAtt = cls.isAttendanceClosed
        val timeEnded = cls.isClassTimeEnded(todayIso, nowHHmm)
        val hasRecordedSlot = !cls.settingId.isNullOrBlank() && (
            cls.statusCode.isNotEmpty() ||
                (cls.backGroundColor.isBlank() && cls.studentCourseSign.isBlank() && cls.attendanceStatusName.isBlank())
        )
        return when {
            cls.isSignedIn -> Pair("Signed In", "success")
            openNow -> Pair("Open", "warn")
            cls.isOnLeave -> Pair("On Leave", "info")
            cls.isNotApplicable -> Pair("N/A", "neutral")
            cls.teacherMarkedAbsentLocked -> Pair("Absent", "danger")
            dayOffset > 0L -> Pair("Upcoming", "info")
            dayOffset < 0L -> if (hasRecordedSlot) Pair("Absent", "danger") else Pair("Past", "neutral")
            closedAtt && !timeEnded -> if (hasRecordedSlot) Pair("Closed", "danger") else Pair("Closed", "neutral")
            timeEnded || closedAtt -> if (hasRecordedSlot) Pair("Absent", "danger") else Pair("Ended", "neutral")
            else -> Pair("Not Open", "neutral")
        }
    }

    fun summarizeTodayStatus(
        classes: List<ClassSession>,
        todayIso: String = getMytDateIso(),
        nowHHmm: String = getMytHHmm()
    ): String {
        val openCls = classes.filter { it.isOpenForStudentAt(todayIso, nowHHmm) }
        if (openCls.isNotEmpty()) return "${openCls.size} open"
        if (classes.isEmpty()) return "No open attendance"
        val relevant = classes.filter { !it.isNotApplicable && !it.isOnLeave }
        if (relevant.isNotEmpty() && relevant.all { it.isSignedIn }) return "All signed in"

        val nowM = toMinutes(nowHHmm)
        fun isOngoing(c: ClassSession): Boolean {
            if (c.isClassTimeEnded(todayIso, nowHHmm)) return false
            val bg = c.backGroundColor.trim()
            if (bg == "1") return true
            if (bg == "0") return false
            val sM = toMinutes(c.startClassTime)
            val eM = toMinutes(c.endClassTime)
            return nowM >= 0 && sM >= 0 && eM >= 0 && nowM in sM..eM
        }

        if (relevant.any { !it.isSignedIn && (it.isAttendanceClosed || it.teacherMarkedAbsentLocked) && isOngoing(it) }) {
            return "Attendance closed"
        }
        if (relevant.isNotEmpty() && relevant.all { it.isSignedIn || it.isEnded(todayIso, nowHHmm) || it.teacherMarkedAbsentLocked }) {
            val anyMissed = relevant.any {
                !it.isSignedIn && (!it.settingId.isNullOrBlank() || it.isAttendanceClosed || it.teacherMarkedAbsentLocked)
            }
            return if (anyMissed) "Attendance ended" else "All classes ended"
        }
        if (relevant.any { !it.isSignedIn && isOngoing(it) }) {
            return "Attendance not open yet"
        }
        return "No open attendance"
    }

    fun getMytDateIso(deltaDays: Long = 0L): String {
        return ZonedDateTime.now(MYT_OFFSET).toLocalDate().plusDays(deltaDays).format(DateTimeFormatter.ISO_LOCAL_DATE)
    }

    fun getMytHHmm(): String {
        return ZonedDateTime.now(MYT_OFFSET).format(DateTimeFormatter.ofPattern("HH:mm"))
    }

    fun formatCompactDate(dateIso: String, todayIso: String = getMytDateIso(0L)): String {
        return try {
            val d = LocalDate.parse(dateIso.trim().take(10))
            val refYear = try {
                LocalDate.parse(todayIso.trim().take(10)).year
            } catch (_: Exception) {
                d.year
            }
            val pattern = if (d.year == refYear) "EEE, MMM d" else "EEE, MMM d, yyyy"
            d.format(DateTimeFormatter.ofPattern(pattern, Locale.ENGLISH))
        } catch (_: Exception) {
            dateIso
        }
    }

    fun formatCountdown(cls: ClassSession, nowHHmm: String = getMytHHmm()): Pair<String, String>? {
        val nowM = toMinutes(nowHHmm)
        val startM = toMinutes(cls.startClassTime)
        val endM = toMinutes(cls.endClassTime)
        if (nowM < 0 || startM < 0 || endM < 0) return null
        fun fmtDur(mins: Int): String {
            if (mins <= 0) return "now"
            val h = mins / 60
            val m = mins % 60
            return when {
                h > 0 && m > 0 -> "${h}h ${m}m"
                h > 0 -> "${h}h"
                else -> "${m}m"
            }
        }
        if (nowM in startM until endM) {
            return Pair("Live · ${fmtDur(endM - nowM)} left", "live")
        }
        if (nowM < startM) {
            val diff = startM - nowM
            return Pair("In ${fmtDur(diff)}", if (diff <= 30) "soon" else "later")
        }
        return null
    }

    fun inferSemesterId(date: LocalDate = ZonedDateTime.now(MYT_OFFSET).toLocalDate()): String {
        val y = date.year
        val m = date.monthValue
        return when {
            m >= 9 -> "$y/09"
            m == 1 -> "${y - 1}/09"
            m <= 3 -> "$y/02"
            else -> "$y/04"
        }
    }

    internal fun toMinutes(hhmm: String): Int {
        val parts = hhmm.trim().split(":")
        if (parts.size < 2) return -1
        val h = parts[0].toIntOrNull() ?: return -1
        val m = parts[1].take(2).toIntOrNull() ?: return -1
        return h * 60 + m
    }

    private fun isTruthyFlag(raw: Any?): Boolean {
        if (raw == null || raw == JSONObject.NULL) return false
        if (raw is Boolean) return raw
        if (raw is Number) return raw.toDouble() != 0.0
        return raw.toString().trim().lowercase() in setOf("1", "true", "yes", "y")
    }

    fun prioritizeOpenClasses(open: List<ClassSession>, nowHHmm: String = getMytHHmm()): List<ClassSession> {
        if (open.size <= 1) return open
        val nowM = toMinutes(nowHHmm)
        if (nowM < 0) return open
        return open.withIndex()
            .sortedWith(
                compareBy<IndexedValue<ClassSession>>(
                    { (_, cls) ->
                        val startM = toMinutes(cls.startClassTime)
                        val endM = toMinutes(cls.endClassTime)
                        when {
                            startM < 0 || endM < 0 -> 3
                            nowM in startM..endM -> 0
                            nowM < startM -> 1
                            else -> 2
                        }
                    },
                    { (_, cls) ->
                        val startM = toMinutes(cls.startClassTime)
                        val endM = toMinutes(cls.endClassTime)
                        when {
                            startM < 0 || endM < 0 -> 0
                            nowM in startM..endM -> -startM
                            nowM < startM -> startM
                            else -> -endM
                        }
                    },
                    { it.index }
                )
            )
            .map { it.value }
    }

    fun isClassActiveNow(cls: ClassSession, nowHHmm: String): Boolean {
        val nowM = toMinutes(nowHHmm)
        val startM = toMinutes(cls.startClassTime)
        val endM = toMinutes(cls.endClassTime)
        if (nowM < 0 || startM < 0 || endM < 0) return false
        return nowM in (startM - 5)..(endM + 5)
    }

    private fun absorbCookies(cookies: MutableMap<String, String>, conn: HttpURLConnection) {
        val headers = conn.headerFields ?: return
        for ((k, values) in headers) {
            if (k != null && k.equals("Set-Cookie", ignoreCase = true) && values != null) {
                for (raw in values) {
                    val parts = raw.split(";")
                    val kv = parts[0]
                    val eq = kv.indexOf('=')
                    if (eq <= 0) continue
                    val name = kv.substring(0, eq).trim()
                    val value = kv.substring(eq + 1).trim()
                    var expired = false
                    for (i in 1 until parts.size) {
                        val attr = parts[i].trim()
                        if (attr.lowercase().startsWith("max-age=")) {
                            val age = attr.substringAfter('=').trim().toLongOrNull()
                            if (age != null && age <= 0L) expired = true
                        }
                    }
                    if (expired || value.isEmpty() || value == "deleteMe") {
                        cookies.remove(name)
                    } else {
                        cookies[name] = value
                    }
                }
            }
        }
    }

    private fun buildCookieHeader(cookies: Map<String, String>): String {
        return cookies.entries.joinToString("; ") { "${it.key}=${it.value}" }
    }

    private data class HttpResp(val status: Int, val location: String, val body: String)

    private fun rawRequest(
        urlStr: String,
        method: String = "GET",
        headers: Map<String, String> = emptyMap(),
        body: ByteArray? = null,
        cookies: MutableMap<String, String>,
        timeoutMs: Int = 15000
    ): HttpResp {
        var conn: HttpURLConnection? = null
        try {
            val c = (URL(urlStr).openConnection() as HttpURLConnection).apply {
                requestMethod = method
                instanceFollowRedirects = false
                connectTimeout = timeoutMs
                readTimeout = timeoutMs
                doInput = true
                var hasConnectionHdr = false
                for ((k, v) in headers) {
                    if (k.equals("Connection", ignoreCase = true)) hasConnectionHdr = true
                    setRequestProperty(k, v)
                }
                if (!hasConnectionHdr) {
                    setRequestProperty("Connection", "keep-alive")
                }
                val ck = buildCookieHeader(cookies)
                if (ck.isNotEmpty()) {
                    setRequestProperty("Cookie", ck)
                }
                if (body != null) {
                    doOutput = true
                }
            }
            conn = c
            if (body != null) {
                c.outputStream.use { it.write(body) }
            }
            val status = c.responseCode
            absorbCookies(cookies, c)
            val stream = if (status in 200..399) c.inputStream else c.errorStream
            val bytes = if (stream != null) {
                BufferedInputStream(stream).use { input ->
                    val baos = ByteArrayOutputStream()
                    val buf = ByteArray(8192)
                    while (true) {
                        val n = input.read(buf)
                        if (n < 0) break
                        baos.write(buf, 0, n)
                    }
                    baos.toByteArray()
                }
            } else {
                ByteArray(0)
            }
            val loc = c.getHeaderField("Location").orEmpty()
            // Keep underlying TCP/TLS socket in Android HttpURLConnection's keep-alive pool
            // instead of calling c.disconnect() on normal completion.
            return HttpResp(status, loc, bytes.toString(Charsets.UTF_8))
        } catch (exc: IOException) {
            try { conn?.disconnect() } catch (_: Exception) {}
            throw PortalError("Network error: ${exc.message ?: exc.javaClass.simpleName}")
        }
    }

    /** Eagerly establish a pooled keep-alive TLS socket to acad.xmu.edu.my in the background. */
    fun prewarmAcadAsync() {
        val now = System.currentTimeMillis()
        if (now - lastPrewarmMs.get() < PREWARM_MIN_INTERVAL_MS) return
        if (!prewarmInFlight.compareAndSet(false, true)) return
        val t = Thread({
            try {
                val c = (URL("$ACAD_BASE/").openConnection() as HttpURLConnection).apply {
                    requestMethod = "HEAD"
                    instanceFollowRedirects = false
                    connectTimeout = 3000
                    readTimeout = 3000
                    setRequestProperty("Connection", "keep-alive")
                    setRequestProperty("User-Agent", DESKTOP_UA)
                }
                val status = c.responseCode
                val s = if (status in 200..399) c.inputStream else c.errorStream
                s?.use { input ->
                    val buf = ByteArray(1024)
                    while (input.read(buf) >= 0) {
                        // drain cleanly so socket returns to keep-alive pool
                    }
                }
                lastPrewarmMs.set(System.currentTimeMillis())
            } catch (_: Exception) {
            } finally {
                prewarmInFlight.set(false)
            }
        }, "xmum-tls-prewarm")
        t.isDaemon = true
        t.start()
    }

    fun serializeSessionCache(
        session: PortalSession?,
        semesterId: String,
        nowMs: Long = System.currentTimeMillis(),
        openClass: ClassSession? = null
    ): String? {
        val cleanToken = session?.authToken?.trim().orEmpty()
        val cleanSem = semesterId.trim()
        val validOpen = openClass?.takeIf { !it.settingId.isNullOrBlank() }
        if (cleanToken.isEmpty() && cleanSem.isEmpty() && validOpen == null) return null
        val obj = JSONObject()
        obj.put("version", 1)
        if (cleanToken.isNotEmpty() && session != null) {
            obj.put("authToken", cleanToken)
            val ckObj = JSONObject()
            for ((k, v) in session.cookies) {
                if (k.isNotBlank() && v.isNotBlank() && v != "deleteMe") ckObj.put(k, v)
            }
            obj.put("cookies", ckObj)
            val hdrObj = JSONObject()
            for ((k, v) in session.extraHeaders) {
                if (k.isNotBlank() && isLatin1Clean(v)) hdrObj.put(k, v)
            }
            obj.put("extraHeaders", hdrObj)
            obj.put("savedAtMs", nowMs)
        }
        if (cleanSem.isNotEmpty()) {
            obj.put("semesterId", cleanSem)
            obj.put("semesterSavedAtMs", nowMs)
        }
        if (validOpen != null) {
            val ocObj = JSONObject().apply {
                put("arrangeDate", validOpen.arrangeDate)
                put("courseCode", validOpen.courseCode)
                put("courseName", validOpen.courseName)
                put("roomName", validOpen.roomName)
                put("roomNumber", validOpen.roomNumber)
                put("startClassTime", validOpen.startClassTime)
                put("endClassTime", validOpen.endClassTime)
                put("settingId", validOpen.settingId)
                put("attendanceStatus", validOpen.attendanceStatus)
                put("signInStatus", validOpen.signInStatus)
                put("studentCourseSign", validOpen.studentCourseSign)
                put("isEnd", validOpen.isEnd)
                put("teacherMarkedAbsentLocked", validOpen.teacherMarkedAbsentLocked)
                put("courseId", validOpen.courseId)
                put("week", validOpen.week)
                put("backGroundColor", validOpen.backGroundColor)
                put("studentOtherStatus", validOpen.studentOtherStatus)
                put("notEnrolled", validOpen.notEnrolled)
                put("attendanceMethod", validOpen.attendanceMethod)
                put("attendanceStatusName", validOpen.attendanceStatusName)
            }
            obj.put("openClass", ocObj)
            obj.put("openClassSavedAtMs", nowMs)
        }
        return obj.toString()
    }

    fun deserializeSessionCache(
        raw: String?,
        nowMs: Long = System.currentTimeMillis(),
        todayIso: String? = null
    ): CachedPortalSession? {
        if (raw.isNullOrBlank()) return null
        return try {
            val obj = JSONObject(raw)
            val token = obj.optStr("authToken")
            val savedAt = obj.optLong("savedAtMs", 0L)
            val sem = obj.optStr("semesterId")
            val semSavedAt = obj.optLong("semesterSavedAtMs", savedAt)

            val sessValid = token.isNotEmpty() && savedAt > 0L && (nowMs - savedAt) in 0L..SESSION_CACHE_TTL_MS
            val semValid = sem.isNotEmpty() && semSavedAt > 0L && (nowMs - semSavedAt) in 0L..SEMESTER_CACHE_TTL_MS
            val ocObj = obj.optJSONObject("openClass")
            val ocSavedAt = obj.optLong("openClassSavedAtMs", 0L)
            val cleanToday = todayIso?.trim()?.take(10).orEmpty()
            val restoredOpen: ClassSession? = if (
                ocObj != null &&
                ocSavedAt > 0L &&
                (nowMs - ocSavedAt) in 0L..OPEN_CLASS_CACHE_TTL_MS
            ) {
                val sid = ocObj.optStr("settingId").ifBlank { null }
                val ocDate = ocObj.optStr("arrangeDate").take(10)
                if (sid != null && (cleanToday.isEmpty() || ocDate.isEmpty() || ocDate == cleanToday)) {
                    ClassSession(
                        arrangeDate = ocObj.optStr("arrangeDate"),
                        courseCode = ocObj.optStr("courseCode"),
                        courseName = ocObj.optStr("courseName"),
                        roomName = ocObj.optStr("roomName"),
                        roomNumber = ocObj.optStr("roomNumber"),
                        startClassTime = ocObj.optStr("startClassTime"),
                        endClassTime = ocObj.optStr("endClassTime"),
                        settingId = sid,
                        attendanceStatus = ocObj.optStr("attendanceStatus"),
                        signInStatus = ocObj.optStr("signInStatus"),
                        studentCourseSign = ocObj.optStr("studentCourseSign"),
                        isEnd = isTruthyFlag(ocObj.opt("isEnd")),
                        teacherMarkedAbsentLocked = isTruthyFlag(ocObj.opt("teacherMarkedAbsentLocked")),
                        courseId = ocObj.optStr("courseId"),
                        week = ocObj.optStr("week"),
                        backGroundColor = ocObj.optStr("backGroundColor"),
                        studentOtherStatus = ocObj.optStr("studentOtherStatus"),
                        notEnrolled = isTruthyFlag(ocObj.opt("notEnrolled")),
                        attendanceMethod = ocObj.optStr("attendanceMethod"),
                        attendanceStatusName = ocObj.optStr("attendanceStatusName")
                    )
                } else {
                    null
                }
            } else {
                null
            }
            if (!sessValid && !semValid && restoredOpen == null) return null

            val restoredSession = if (sessValid) {
                val cookies = ConcurrentHashMap<String, String>()
                val ckObj = obj.optJSONObject("cookies")
                if (ckObj != null) {
                    val ks = ckObj.keys()
                    while (ks.hasNext()) {
                        val k = ks.next()
                        val v = ckObj.optStr(k)
                        if (k.isNotBlank() && v.isNotEmpty() && v != "deleteMe") cookies[k] = v
                    }
                }
                val hdrs = LinkedHashMap<String, String>()
                val hdrObj = obj.optJSONObject("extraHeaders")
                if (hdrObj != null) {
                    val ks = hdrObj.keys()
                    while (ks.hasNext()) {
                        val k = ks.next()
                        val v = hdrObj.optStr(k)
                        if (k.isNotBlank() && isLatin1Clean(v)) hdrs[k] = v
                    }
                }
                PortalSession(authToken = token, cookies = cookies, extraHeaders = hdrs)
            } else {
                null
            }
            CachedPortalSession(
                session = restoredSession,
                semesterId = if (semValid) sem else "",
                savedAtMs = if (sessValid) savedAt else 0L,
                semesterSavedAtMs = if (semValid) semSavedAt else 0L,
                openClass = restoredOpen
            )
        } catch (_: Exception) {
            null
        }
    }

    internal fun isSessionExpiredError(exc: Throwable): Boolean {
        val msg = exc.message.orEmpty().lowercase()
        return msg.contains("session expired") ||
            msg.contains("http 401") ||
            msg.contains("http 403") ||
            msg.contains("http 301") ||
            msg.contains("http 302")
    }

    private fun formEncode(pairs: List<Pair<String, String>>): ByteArray {
        return pairs.joinToString("&") { (k, v) ->
            "${URLEncoder.encode(k, "UTF-8")}=${URLEncoder.encode(v, "UTF-8")}"
        }.toByteArray(Charsets.UTF_8)
    }

    internal fun isLatin1Clean(value: String): Boolean {
        if (value.isEmpty()) return false
        return value.all { it == '\t' || it.code in 0x20..0x7E }
    }

    fun loginCas(username: String, password: String): PortalSession {
        val cleanUser = username.trim().uppercase()
        if (cleanUser.isEmpty() || password.isEmpty()) {
            throw AuthError("Missing Student ID or CAS password.", "MISSING")
        }

        // Overlap acad.xmu.edu.my TCP/TLS handshake with CAS TGT authentication
        prewarmAcadAsync()

        val casCookies = ConcurrentHashMap<String, String>()
        val acadCookies = ConcurrentHashMap<String, String>()
        val form = formEncode(
            listOf(
                "username" to cleanUser,
                "password" to CasRsa.encrypt(password),
                "service" to SHIRO_CAS_URL,
                "loginType" to "",
                "id" to "",
                "code" to "",
                "otpcode" to ""
            )
        )

        val ticketResp = rawRequest(
            "$CAS_BASE/v1/tickets",
            method = "POST",
            headers = mapOf(
                "Content-Type" to "application/x-www-form-urlencoded",
                "X-Requested-With" to "XMLHttpRequest",
                "loginToken" to "loginToken",
                "User-Agent" to DESKTOP_UA
            ),
            body = form,
            cookies = casCookies
        )

        val ticketJson = try {
            JSONObject(ticketResp.body)
        } catch (_: Exception) {
            throw PortalError("Invalid CAS response (HTTP ${ticketResp.status})")
        }

        val dataObj = ticketJson.optJSONObject("data")
        val metaObj = ticketJson.optJSONObject("meta")
        val errCode = (dataObj?.optStr("code")?.takeIf { it.isNotBlank() }
            ?: ticketJson.optStr("code").takeIf { it.isNotBlank() }
            ?: metaObj?.optStr("code").orEmpty()).trim().uppercase()
        if (CAS_AUTH_MESSAGES.containsKey(errCode)) {
            throw AuthError(CAS_AUTH_MESSAGES[errCode]!!, errCode)
        }
        if (ticketResp.status >= 400) {
            throw PortalError("CAS login failed (HTTP ${ticketResp.status})")
        }

        val ticket = ticketJson.optStr("ticket").takeIf { it.isNotBlank() }
            ?: dataObj?.optStr("ticket")?.takeIf { it.isNotBlank() }
            ?: throw PortalError(metaObj?.optStr("message")?.takeIf { it.isNotBlank() } ?: "CAS did not return ticket")

        val shiroResp = rawRequest(
            "$SHIRO_CAS_URL?ticket=${URLEncoder.encode(ticket, "UTF-8")}",
            method = "GET",
            headers = mapOf("User-Agent" to DESKTOP_UA),
            cookies = acadCookies
        )
        if (shiroResp.location.lowercase().contains("cas.xmu.edu.my")) {
            throw PortalError("CAS ticket validation redirected back to login")
        }
        if (shiroResp.status >= 400) {
            throw PortalError("Academic Portal CAS validation failed (HTTP ${shiroResp.status})")
        }

        val infoResp = rawRequest(
            "$TRY_LOGIN_URL?_t=${System.currentTimeMillis() / 1000L}",
            method = "POST",
            headers = mapOf(
                "User-Agent" to DESKTOP_UA,
                "Content-Type" to "application/x-www-form-urlencoded;charset=UTF-8",
                "X-Requested-With" to "XMLHttpRequest",
                "gatewayappid" to "ly-cea-mlxyjwxt",
                "gatewayserviceid" to "ly-cea-mlxyjwxt"
            ),
            body = ByteArray(0),
            cookies = acadCookies
        )
        if (infoResp.status >= 400) {
            throw PortalError("Academic Portal user info failed (HTTP ${infoResp.status})")
        }

        val infoJson = try {
            JSONObject(infoResp.body)
        } catch (_: Exception) {
            JSONObject()
        }
        val d = infoJson.optJSONObject("data") ?: JSONObject()
        val authToken = acadCookies["Authorization"]?.takeIf { it.isNotBlank() }
            ?: d.optStr("authorization").takeIf { it.isNotBlank() }
            ?: d.optStr("tokenId").takeIf { it.isNotBlank() }
            ?: d.optStr("accessToken").takeIf { it.isNotBlank() }
            ?: throw PortalError("Academic Portal session initialization failed")

        val extraHeaders = LinkedHashMap<String, String>()
        listOf(
            "loginuserid" to d.optStr("userId"),
            "loginusername" to d.optStr("userName"),
            "loginuserdepid" to d.optStr("departmentId"),
            "loginuserdepname" to d.optStr("departmentName"),
            "loginuserorgid" to d.optStr("orgId")
        ).forEach { (k, v) ->
            if (isLatin1Clean(v)) extraHeaders[k] = v
        }

        return PortalSession(authToken = authToken, cookies = acadCookies, extraHeaders = extraHeaders)
    }

    private fun acadRequest(
        session: PortalSession,
        apiPath: String,
        method: String = "POST",
        body: JSONObject? = null
    ): JSONObject {
        val sep = if (apiPath.contains("?")) "&" else "?"
        val url = "$ACAD_BASE$apiPath${sep}_t=${System.currentTimeMillis()}"
        val headers = LinkedHashMap<String, String>().apply {
            put("User-Agent", DESKTOP_UA)
            put("Accept", "application/json, text/plain, */*")
            put("Origin", ACAD_BASE)
            put("Referer", "$ACAD_BASE/mobile/")
            put("gatewayappid", "ly-cea-mlxyjw-mobile")
            put("originflag", "1")
            put("X-Requested-With", "XMLHttpRequest")
            put("Authorization", session.authToken)
            putAll(session.extraHeaders)
        }
        val payloadBytes = if (body != null) {
            headers["Content-Type"] = "application/json;charset=UTF-8"
            body.toString().toByteArray(Charsets.UTF_8)
        } else {
            null
        }

        val resp = rawRequest(url, method = method, headers = headers, body = payloadBytes, cookies = session.cookies)
        if (resp.status in listOf(301, 302, 401, 403) || resp.location.lowercase().contains("cas.xmu.edu.my")) {
            throw PortalError("Academic session expired (HTTP ${resp.status})")
        }
        if (resp.status >= 400) {
            throw PortalError("Academic API HTTP ${resp.status} on $apiPath")
        }
        return try {
            JSONObject(resp.body)
        } catch (_: Exception) {
            throw PortalError("Invalid JSON from $apiPath")
        }
    }

    fun fetchCurrentSemester(session: PortalSession): String {
        try {
            val res = acadRequest(session, "/mobile/api/jwxt-jcsj/common/semester/selectXnXqListTy", method = "GET")
            val rawData = res.opt("data")
            if (rawData is String && rawData.isNotBlank()) return rawData.trim()
            if (rawData is JSONArray && rawData.length() > 0) {
                val todayIso = getMytDateIso()
                for (i in 0 until rawData.length()) {
                    val row = rawData.optJSONObject(i) ?: continue
                    val flag = row.opt("sfdqxq")
                    if (flag == true || flag?.toString() == "1") {
                        val code = row.optStr("semester").ifBlank { row.optStr("semesterId") }
                        if (code.isNotEmpty()) return code
                    }
                }
                for (i in 0 until rawData.length()) {
                    val row = rawData.optJSONObject(i) ?: continue
                    val start = row.optStr("ksrq").take(10)
                    val end = row.optStr("jsrq").take(10)
                    if (start.isNotEmpty() && end.isNotEmpty() && todayIso in start..end) {
                        val code = row.optStr("semester").ifBlank { row.optStr("semesterId") }
                        if (code.isNotEmpty()) return code
                    }
                }
            }
        } catch (_: Exception) {
        }
        return inferSemesterId()
    }

    fun parseQueryClassesResponse(res: JSONObject): List<ClassSession> {
        val meta = res.optJSONObject("meta")
        if (meta != null) {
            if (meta.has("success") && !meta.optBoolean("success", true)) {
                throw PortalError(meta.optStr("message").ifBlank { "Academic API returned success=false" })
            }
            val sc = meta.optStr("statusCode")
            if (sc.isNotEmpty() && sc != "200") {
                throw PortalError(meta.optStr("message").ifBlank { "Academic API statusCode $sc" })
            }
        }
        val data = res.optJSONObject("data")
            ?: throw PortalError("Academic API returned invalid data payload on attendance query/opt")
        val records = data.optJSONArray("records")
            ?: data.optJSONArray("list")
            ?: data.optJSONArray("rows")
            ?: JSONArray()

        val out = ArrayList<ClassSession>(records.length())
        for (i in 0 until records.length()) {
            val raw = records.optJSONObject(i) ?: continue
            val settingId = raw.optStr("settingId").ifBlank { null }
            out.add(
                ClassSession(
                    arrangeDate = raw.optStr("arrangeDate"),
                    courseCode = raw.optStr("courseCode"),
                    courseName = raw.optStr("courseName").ifBlank { raw.optStr("openGroupName") },
                    roomName = raw.optStr("roomName").ifBlank { raw.optStr("classroomName") },
                    roomNumber = raw.optStr("roomNumber").ifBlank { raw.optStr("roomIdRanges") },
                    startClassTime = raw.optStr("startClassTime").ifBlank { raw.optStr("startTime") }.take(5),
                    endClassTime = raw.optStr("endClassTime").ifBlank { raw.optStr("endTime") }.take(5),
                    settingId = settingId,
                    attendanceStatus = raw.optStr("attendanceStatus"),
                    signInStatus = raw.optStr("signInStatus"),
                    studentCourseSign = raw.optStr("studentCourseSign"),
                    isEnd = isTruthyFlag(raw.opt("isEnd")),
                    teacherMarkedAbsentLocked = isTruthyFlag(raw.opt("teacherMarkedAbsentLocked")),
                    courseId = raw.optStr("courseId"),
                    week = raw.optStr("week"),
                    backGroundColor = raw.optStr("backGroundColor"),
                    studentOtherStatus = raw.optStr("studentOtherStatus"),
                    notEnrolled = isTruthyFlag(raw.opt("notEnrolled")),
                    attendanceMethod = raw.optStr("attendanceMethod"),
                    attendanceStatusName = raw.optStr("attendanceStatusName")
                )
            )
        }
        out.sortBy { it.startClassTime }
        return out
    }

    fun fetchDailyClasses(session: PortalSession, dateIso: String, semesterId: String): List<ClassSession> {
        val body = JSONObject().apply {
            put("pageNo", 1)
            put("pageSize", 1000)
            put(
                "param",
                JSONObject().apply {
                    put("menuType", "4")
                    put("arrangeDate", dateIso)
                    put("semesterId", semesterId)
                }
            )
        }
        val res = acadRequest(session, "/mobile/api/jwxt-ktkq/mobile/attendanceStudent/query/opt", method = "POST", body = body)
        return parseQueryClassesResponse(res)
    }

    fun runAttendanceCheckin(
        username: String,
        password: String,
        code: String = "",
        statusOnly: Boolean = false,
        dateIso: String = getMytDateIso(),
        existingSession: PortalSession? = null,
        existingSemester: String? = null,
        targetSettingId: String? = null,
        nowDateIso: String = getMytDateIso(),
        nowHHmm: String = getMytHHmm(),
        prefetchedClasses: List<ClassSession>? = null,
        verify: Boolean = true,
        speculativePrefetch: Boolean = false
    ): CheckinOutcome {
        var sess = existingSession ?: loginCas(username, password)
        var sem = existingSemester?.takeIf { it.isNotBlank() } ?: fetchCurrentSemester(sess)
        var reauthed = existingSession == null
        val usedPrefetch = !statusOnly && existingSession != null && !prefetchedClasses.isNullOrEmpty()
        val classes = if (usedPrefetch) {
            prefetchedClasses!!
        } else {
            try {
                fetchDailyClasses(sess, dateIso, sem)
            } catch (exc: PortalError) {
                if (reauthed) throw exc
                sess = loginCas(username, password)
                reauthed = true
                if (sem.isBlank()) sem = fetchCurrentSemester(sess)
                fetchDailyClasses(sess, dateIso, sem)
            }
        }

        if (statusOnly) {
            return CheckinOutcome("status_only", dateIso, sem, classes, session = sess)
        }

        var open = classes.filter { it.isOpenForStudentAt(nowDateIso, nowHHmm) }
        val cleanTarget = targetSettingId?.trim().orEmpty()
        if (cleanTarget.isNotEmpty()) {
            val matched = open.filter { it.settingId?.trim() == cleanTarget }
            if (matched.isNotEmpty()) open = matched
        }
        open = prioritizeOpenClasses(open, nowHHmm)

        if (open.isEmpty()) {
            if (usedPrefetch && speculativePrefetch) {
                return runAttendanceCheckin(
                    username = username,
                    password = password,
                    code = code,
                    statusOnly = statusOnly,
                    dateIso = dateIso,
                    existingSession = sess,
                    existingSemester = sem,
                    targetSettingId = targetSettingId,
                    nowDateIso = nowDateIso,
                    nowHHmm = nowHHmm,
                    prefetchedClasses = null,
                    verify = verify,
                    speculativePrefetch = false
                )
            }
            val nowM = toMinutes(nowHHmm)
            val hasUnsignedNow = classes.any { c ->
                val arr = c.arrangeDate.trim().take(10)
                val sameDay = arr.isEmpty() || arr == nowDateIso
                val sM = toMinutes(c.startClassTime)
                val eM = toMinutes(c.endClassTime)
                sameDay && !c.isSignedIn && !c.isEnded(nowDateIso, nowHHmm) && !c.isNotApplicable && !c.isOnLeave &&
                    !c.teacherMarkedAbsentLocked && nowM >= 0 && sM >= 0 && eM >= 0 && nowM in sM..eM
            }
            val activeSigned = if (hasUnsignedNow) {
                null
            } else {
                classes.firstOrNull { isClassActiveNow(it, nowHHmm) && it.isSignedIn }
            }
            if (activeSigned != null) {
                return CheckinOutcome("already_signed_in", dateIso, sem, classes, primaryClass = activeSigned, session = sess)
            }
            return CheckinOutcome("none_open", dateIso, sem, classes, session = sess)
        }

        var primaryFailCls = open.first()
        var primaryFailMsg = ""
        var primaryRefreshed: List<ClassSession> = emptyList()

        for ((idx, cls) in open.withIndex()) {
            val submitBody = JSONObject().apply {
                put("menuType", "4")
                put("settingId", cls.settingId)
                put("roomNumber", cls.roomNumber)
                put("studentId", username.trim().uppercase())
                put("attendanceStatus", "1")
                put("modifySource", "2")
                if (code.trim().isNotEmpty()) put("quickResponse", code.trim())
            }

            var submitRes: JSONObject? = null
            var submitErr = ""
            try {
                submitRes = acadRequest(
                    sess,
                    "/mobile/api/jwxt-ktkq/mobile/attendanceStudent/updateStuAttendance",
                    method = "POST",
                    body = submitBody
                )
            } catch (exc: PortalError) {
                if (!reauthed && isSessionExpiredError(exc)) {
                    sess = loginCas(username, password)
                    reauthed = true
                    if (sem.isBlank()) sem = fetchCurrentSemester(sess)
                    try {
                        submitRes = acadRequest(
                            sess,
                            "/mobile/api/jwxt-ktkq/mobile/attendanceStudent/updateStuAttendance",
                            method = "POST",
                            body = submitBody
                        )
                    } catch (exc2: Exception) {
                        submitErr = exc2.message.orEmpty()
                    }
                } else {
                    submitErr = exc.message.orEmpty()
                }
            } catch (exc: Exception) {
                submitErr = exc.message.orEmpty()
            }

            val meta = submitRes?.optJSONObject("meta")
            val msg = meta?.optStr("message").orEmpty().ifBlank { submitErr }
            val submittedOk = submitRes != null &&
                !(meta != null && meta.has("success") && !meta.optBoolean("success", true)) &&
                submitRes.opt("data") != false &&
                (meta?.optBoolean("success", false) == true ||
                    submitRes.opt("data") == true ||
                    meta?.optInt("statusCode", 0) == 200)

            if (!verify && submittedOk) {
                val optimisticClasses = classes.map { item ->
                    if ((cls.settingId != null && item.settingId == cls.settingId) ||
                        (item.courseCode == cls.courseCode && item.startClassTime == cls.startClassTime)
                    ) {
                        item.copy(attendanceStatus = "1", signInStatus = "1")
                    } else {
                        item
                    }
                }
                return CheckinOutcome(
                    status = "signed_in",
                    dateIso = dateIso,
                    semesterId = sem,
                    classes = optimisticClasses,
                    primaryClass = cls.copy(attendanceStatus = "1", signInStatus = "1"),
                    session = sess,
                    needsVerify = true
                )
            }

            val refreshed = try {
                fetchDailyClasses(sess, dateIso, sem)
            } catch (_: Exception) {
                emptyList()
            }
            val verified = refreshed.any {
                ((cls.settingId != null && it.settingId == cls.settingId) ||
                    (it.courseCode == cls.courseCode && it.startClassTime == cls.startClassTime)) &&
                    it.isSignedIn
            }

            if (verified || submittedOk) {
                return CheckinOutcome(
                    status = "signed_in",
                    dateIso = dateIso,
                    semesterId = sem,
                    classes = refreshed.ifEmpty { classes },
                    primaryClass = cls,
                    session = sess
                )
            }

            if (idx == 0) {
                primaryFailCls = cls
                primaryFailMsg = msg
                primaryRefreshed = refreshed
            }
            if (isPinError(msg)) {
                primaryFailCls = cls
                primaryFailMsg = msg
                primaryRefreshed = refreshed
                break
            }
        }

        if (usedPrefetch && speculativePrefetch && !isPinError(primaryFailMsg)) {
            return runAttendanceCheckin(
                username = username,
                password = password,
                code = code,
                statusOnly = statusOnly,
                dateIso = dateIso,
                existingSession = sess,
                existingSemester = sem,
                targetSettingId = targetSettingId,
                nowDateIso = nowDateIso,
                nowHHmm = nowHHmm,
                prefetchedClasses = null,
                verify = verify,
                speculativePrefetch = false
            )
        }

        if (primaryRefreshed.isNotEmpty() && !isPinError(primaryFailMsg)) {
            val stillOpenRefreshed = primaryRefreshed.filter {
                it.isOpenForStudentAt(nowDateIso, nowHHmm) &&
                    (cleanTarget.isEmpty() || it.settingId?.trim() == cleanTarget)
            }
            if (stillOpenRefreshed.isEmpty()) {
                return CheckinOutcome(
                    status = "none_open",
                    dateIso = dateIso,
                    semesterId = sem,
                    classes = primaryRefreshed,
                    message = primaryFailMsg,
                    session = sess
                )
            }
        }

        return CheckinOutcome(
            status = "failed",
            dateIso = dateIso,
            semesterId = sem,
            classes = primaryRefreshed.ifEmpty { classes },
            primaryClass = primaryFailCls,
            message = primaryFailMsg.ifBlank { "Connect to Student / Student-5G Wi-Fi inside the classroom." },
            needsPin = isPinError(primaryFailMsg),
            session = sess
        )
    }

    private fun sessionDurationHours(cls: ClassSession): Double {
        val s = toMinutes(cls.startClassTime)
        val e = toMinutes(cls.endClassTime)
        return if (s >= 0 && e > s) kotlin.math.round(((e - s) / 60.0) * 100.0) / 100.0 else 2.0
    }

    private fun formatHours(v: Double): String {
        val r = kotlin.math.round(v * 10.0) / 10.0
        val whole = kotlin.math.round(r)
        return if (kotlin.math.abs(r - whole) < 0.05) "${whole.toInt()}h" else String.format(Locale.ENGLISH, "%.1fh", r)
    }

    private fun pickSkippable(durations: List<Double>, budget: Double, reverse: Boolean): List<Double> {
        if (durations.isEmpty() || budget <= 1e-6) return emptyList()
        val ordered = if (reverse) durations.sortedDescending() else durations.sorted()
        var used = 0.0
        val picked = ArrayList<Double>()
        for (d in ordered) {
            if (d <= 0.0) continue
            if (used + d <= budget + 1e-6) {
                used += d
                picked.add(d)
            } else {
                break
            }
        }
        return picked
    }

    private fun countSkippable(durations: List<Double>, budget: Double, reverse: Boolean): Int {
        return pickSkippable(durations, budget, reverse).size
    }

    private fun formatDurationCombo(picked: List<Double>): String {
        if (picked.isEmpty()) return ""
        val grouped = LinkedHashMap<String, Int>()
        for (d in picked) {
            val key = formatHours(d)
            grouped[key] = (grouped[key] ?: 0) + 1
        }
        return grouped.entries.joinToString("+") { (lbl, cnt) -> "${cnt}×$lbl" }
    }

    private fun formatSkipBreakdown(remDurs: List<Double>, safeSkipH: Double, safeMin: Int, safeMax: Int): String {
        if (safeMax <= 0 || safeMin == safeMax) return ""
        val shortCombo = formatDurationCombo(pickSkippable(remDurs, safeSkipH, reverse = false))
        if (shortCombo.isBlank()) return ""
        if (safeMin == 0) return "$shortCombo only"
        val longCombo = formatDurationCombo(pickSkippable(remDurs, safeSkipH, reverse = true))
        if (longCombo.isBlank() || longCombo == shortCombo) return shortCombo
        return "$longCombo or $shortCombo"
    }

    private fun optDoubleSafe(obj: JSONObject, key: String): Double {
        val raw = obj.opt(key)
        if (raw == null || raw == JSONObject.NULL) return 0.0
        return when (raw) {
            is Number -> raw.toDouble()
            else -> raw.toString().trim().toDoubleOrNull() ?: 0.0
        }
    }

    private fun optIntNullable(obj: JSONObject, key: String): Int? {
        val raw = obj.opt(key)
        if (raw == null || raw == JSONObject.NULL) return null
        val d = when (raw) {
            is Number -> raw.toDouble()
            else -> raw.toString().trim().toDoubleOrNull()
        } ?: return null
        return kotlin.math.round(d).toInt()
    }

    fun fetchSemesterClasses(session: PortalSession, semesterId: String): List<ClassSession> {
        val body = JSONObject().apply {
            put("pageNo", 1)
            put("pageSize", 1000)
            put(
                "param",
                JSONObject().apply {
                    put("menuType", "4")
                    put("semesterId", semesterId)
                }
            )
        }
        val res = acadRequest(
            session,
            "/mobile/api/jwxt-ktkq/mobile/attendanceStudent/query/opt",
            method = "POST",
            body = body
        )
        return parseQueryClassesResponse(res)
    }

    fun fetchCourseAttendanceRecords(session: PortalSession, semesterId: String): List<JSONObject> {
        val body = JSONObject().apply {
            put("pageNo", 1)
            put("pageSize", 500)
            put("param", JSONObject().apply { put("termId", semesterId) })
        }
        val res = acadRequest(
            session,
            "/mobile/api/jwxt-ktkq/mobile/attendance/queryStudentCourse",
            method = "POST",
            body = body
        )
        val meta = res.optJSONObject("meta")
        if (meta != null && meta.has("success") && !meta.optBoolean("success", true)) {
            throw PortalError(meta.optStr("message").ifBlank { "queryStudentCourse failed" })
        }
        val data = res.opt("data")
        val records = when (data) {
            is JSONObject -> data.optJSONArray("records") ?: data.optJSONArray("list") ?: JSONArray()
            is JSONArray -> data
            else -> JSONArray()
        }
        val out = ArrayList<JSONObject>()
        for (i in 0 until records.length()) {
            val row = records.optJSONObject(i) ?: continue
            val term = row.optStr("termId").ifBlank { row.optStr("semesterId") }
            if (semesterId.isNotBlank() && term.isNotBlank() && term != semesterId) continue
            out.add(row)
        }
        return out
    }

    fun computeAttendanceSummary(
        courseRecords: List<JSONObject>,
        semesterClasses: List<ClassSession>,
        semesterId: String = "",
        nowDateIso: String = getMytDateIso(),
        nowHHmm: String = getMytHHmm(),
        threshold: Double = 0.80
    ): AttendanceSummary {
        val remById = HashMap<String, MutableList<Double>>()
        val remByCode = HashMap<String, MutableList<Double>>()
        val fallbackMap = LinkedHashMap<String, JSONObject>()

        for (cls in semesterClasses) {
            val dur = sessionDurationHours(cls)
            val st = cls.statusCode
            val ended = cls.isEnded(nowDateIso, nowHHmm)
            val arrDate = cls.arrangeDate.trim().take(10)
            val isFutureOrActive = st !in setOf("0", "1", "2") &&
                !cls.isNotApplicable &&
                !cls.isOnLeave &&
                cls.studentCourseSign.trim() != "2" &&
                !ended &&
                (arrDate.isEmpty() || arrDate >= nowDateIso)
            if (isFutureOrActive) {
                if (cls.courseId.isNotBlank()) remById.getOrPut(cls.courseId) { ArrayList() }.add(dur)
                if (cls.courseCode.isNotBlank()) remByCode.getOrPut(cls.courseCode) { ArrayList() }.add(dur)
            }

            val key = cls.courseCode.ifBlank { cls.courseId }
            if (key.isNotBlank()) {
                val fb = fallbackMap.getOrPut(key) {
                    JSONObject().apply {
                        put("courseId", cls.courseId)
                        put("courseCode", cls.courseCode)
                        put("courseName", cls.courseName)
                        put("attendedCount", 0)
                        put("absentCount", 0)
                        put("attendedLearningTime", 0.0)
                        put("absenceHours", 0.0)
                        put("actualLearningTime", 0.0)
                        put("leaveLearningTime", 0.0)
                        put("noPhysicalClass", false)
                    }
                }
                if (cls.courseName.isNotBlank() && fb.optStr("courseName").isBlank()) {
                    fb.put("courseName", cls.courseName)
                }
                if (st == "1") {
                    fb.put("attendedCount", fb.optInt("attendedCount") + 1)
                    fb.put("attendedLearningTime", fb.optDouble("attendedLearningTime") + dur)
                    fb.put("actualLearningTime", fb.optDouble("actualLearningTime") + dur)
                } else if (st == "0" && !cls.settingId.isNullOrBlank() && ended) {
                    fb.put("absentCount", fb.optInt("absentCount") + 1)
                    fb.put("absenceHours", fb.optDouble("absenceHours") + dur)
                    fb.put("actualLearningTime", fb.optDouble("actualLearningTime") + dur)
                }
            }
        }

        val source = if (courseRecords.isNotEmpty()) courseRecords else fallbackMap.values.toList()
        val stats = ArrayList<CourseAttendanceStat>()
        for (raw in source) {
            val cid = raw.optStr("courseId")
            val code = raw.optStr("courseCode")
            val name = raw.optStr("courseName").ifBlank { raw.optStr("courseEnglishName") }
            if (code.isBlank() && name.isBlank()) continue

            val noPhys = raw.optBoolean("noPhysicalClass", false)
            val attendedCnt = optIntNullable(raw, "attendedCount") ?: 0
            val absentCnt = optIntNullable(raw, "absentCount") ?: 0
            val attendedH = optDoubleSafe(raw, "attendedLearningTime")
            val absentH = optDoubleSafe(raw, "absenceHours")
            val leaveH = optDoubleSafe(raw, "leaveLearningTime")
            var conductedH = optDoubleSafe(raw, "actualLearningTime")
            if (conductedH <= 0.0 && (attendedH > 0.0 || absentH > 0.0)) {
                conductedH = attendedH + absentH + leaveH
            }

            val remDurs = remById[cid] ?: remByCode[code] ?: emptyList()
            val remCount = remDurs.size
            val remH = kotlin.math.round(remDurs.sum() * 100.0) / 100.0
            val projTotalH = kotlin.math.round((conductedH + remH) * 100.0) / 100.0

            val ratePct: Int? = optIntNullable(raw, "attendanceRatePercent") ?: if (conductedH > 0.0) {
                kotlin.math.round(100.0 * kotlin.math.max(0.0, conductedH - absentH) / conductedH).toInt()
            } else {
                null
            }

            val maxAbsentH = projTotalH * (1.0 - threshold)
            val safeSkipH = if (projTotalH > 0.0) {
                kotlin.math.round(kotlin.math.min(remH, kotlin.math.max(0.0, maxAbsentH - absentH)) * 100.0) / 100.0
            } else {
                0.0
            }
            val safeMin = countSkippable(remDurs, safeSkipH, reverse = true)
            val safeMax = countSkippable(remDurs, safeSkipH, reverse = false)
            val bestFinal = if (projTotalH > 0.0) {
                kotlin.math.round((100.0 * kotlin.math.max(0.0, projTotalH - absentH) / projTotalH) * 10.0) / 10.0
            } else {
                100.0
            }

            val (skipLabel, skipTone, rateTone) = when {
                noPhys || (conductedH <= 0.0 && remCount == 0) -> Triple("N/A", "neutral", "neutral")
                bestFinal + 1e-6 < threshold * 100.0 -> Triple("Below 80%", "danger", "danger")
                remCount == 0 -> {
                    val ok = ratePct == null || ratePct >= kotlin.math.round(threshold * 100.0).toInt()
                    Triple(if (ok) "Final" else "Below 80%", if (ok) "success" else "danger", if (ok) "success" else "danger")
                }
                safeMax == 0 -> Triple("0 skips left", "danger", if (ratePct != null && ratePct < 80) "danger" else "warn")
                safeMin == 0 -> Triple("${formatHours(safeSkipH)} left", "warn", if (ratePct != null && ratePct < 85) "warn" else "success")
                safeMin == 1 -> Triple(
                    if (safeMax == 1) "1 skip left" else "1–$safeMax skips",
                    "warn",
                    if (ratePct != null && ratePct < 85) "warn" else "success"
                )
                else -> Triple(
                    if (safeMin == safeMax) "$safeMin skips left" else "$safeMin–$safeMax skips",
                    "success",
                    if (ratePct == null || ratePct >= 85) "success" else "warn"
                )
            }

            val skipBreakdown = if (remCount > 0) formatSkipBreakdown(remDurs, safeSkipH, safeMin, safeMax) else ""
            val metaParts = ArrayList<String>()
            if (conductedH > 0.0) metaParts.add("${formatHours(attendedH)}/${formatHours(conductedH)}")
            if (absentCnt > 0) metaParts.add("$absentCnt absent") else if (conductedH > 0.0) metaParts.add("0 absent")
            if (remCount > 0) metaParts.add("$remCount left")
            if (remCount > 0 && safeSkipH > 0.0) {
                val buf = "${formatHours(safeSkipH)} buffer"
                metaParts.add(if (skipBreakdown.isNotBlank()) "$buf ($skipBreakdown)" else buf)
            }

            val title = listOf(code, name).filter { it.isNotBlank() }.joinToString(" ").ifBlank { "Course" }
            stats.add(
                CourseAttendanceStat(
                    courseId = cid,
                    courseCode = code,
                    courseName = name,
                    title = title,
                    ratePercent = ratePct,
                    rateLabel = if (ratePct != null) "$ratePct%" else "N/A",
                    rateTone = rateTone,
                    attendedCount = attendedCnt,
                    absentCount = absentCnt,
                    attendedHours = attendedH,
                    absentHours = absentH,
                    conductedHours = conductedH,
                    remainingCount = remCount,
                    remainingHours = remH,
                    safeSkipHours = safeSkipH,
                    safeSkipMin = safeMin,
                    safeSkipMax = safeMax,
                    skipLabel = skipLabel,
                    skipTone = skipTone,
                    meta = metaParts.joinToString(" · ").ifBlank { "No records yet" },
                    noPhysicalClass = noPhys
                )
            )
        }

        stats.sortWith(
            compareBy<CourseAttendanceStat>(
                { if (it.noPhysicalClass || it.ratePercent == null) 1 else 0 },
                { it.safeSkipMin },
                { it.safeSkipHours },
                { it.ratePercent ?: 999 },
                { it.courseCode }
            )
        )
        val rated = stats.mapNotNull { if (!it.noPhysicalClass) it.ratePercent else null }
        val overall = if (rated.isNotEmpty()) kotlin.math.round(rated.average()).toInt() else null
        val atRisk = stats.count { it.skipTone == "danger" || it.skipTone == "warn" }
        return AttendanceSummary(
            semesterId = semesterId,
            thresholdPercent = kotlin.math.round(threshold * 100.0).toInt(),
            overallRatePercent = overall,
            atRiskCount = atRisk,
            courses = stats
        )
    }

    private val parallelPool = Executors.newCachedThreadPool { r ->
        Thread(r, "xmum-http-worker").apply { isDaemon = true }
    }

    fun fetchAttendanceSummary(
        username: String,
        password: String,
        existingSession: PortalSession? = null,
        existingSemester: String? = null
    ): AttendanceSummary {
        var sess = existingSession ?: loginCas(username, password)
        var sem = existingSemester?.takeIf { it.isNotBlank() } ?: fetchCurrentSemester(sess)

        fun pull(s: PortalSession, semester: String): Pair<List<JSONObject>, List<ClassSession>> {
            val futRecs = parallelPool.submit(
                Callable {
                    try {
                        fetchCourseAttendanceRecords(s, semester)
                    } catch (exc: PortalError) {
                        val msg = exc.message.orEmpty().lowercase()
                        if (msg.contains("expired") || msg.contains("401")) throw exc
                        emptyList()
                    }
                }
            )
            val futClasses = parallelPool.submit(Callable { fetchSemesterClasses(s, semester) })
            try {
                return Pair(futRecs.get(), futClasses.get())
            } catch (exec: ExecutionException) {
                futRecs.cancel(true)
                futClasses.cancel(true)
                throw (exec.cause ?: exec)
            } catch (t: Throwable) {
                futRecs.cancel(true)
                futClasses.cancel(true)
                throw t
            }
        }

        val (recs, classes) = try {
            pull(sess, sem)
        } catch (exc: PortalError) {
            if (existingSession == null) throw exc
            sess = loginCas(username, password)
            sem = fetchCurrentSemester(sess)
            pull(sess, sem)
        }
        return computeAttendanceSummary(recs, classes, semesterId = sem).copy(
            session = sess,
            semesterClasses = classes
        )
    }

    private val mySelangorHolidays: Map<String, String> = mapOf(
        "2025-01-01" to "New Year's Day",
        "2025-01-29" to "Chinese New Year",
        "2025-01-30" to "Chinese New Year",
        "2025-02-11" to "Thaipusam",
        "2025-03-18" to "Nuzul Al-Quran",
        "2025-03-31" to "Hari Raya Aidilfitri",
        "2025-04-01" to "Hari Raya Aidilfitri",
        "2025-05-01" to "Labour Day",
        "2025-05-12" to "Wesak Day",
        "2025-06-02" to "Agong's Birthday",
        "2025-06-07" to "Hari Raya Haji",
        "2025-06-27" to "Awal Muharram",
        "2025-08-31" to "National Day",
        "2025-09-01" to "National Day (Observed)",
        "2025-09-05" to "Maulidur Rasul",
        "2025-09-16" to "Malaysia Day",
        "2025-10-20" to "Deepavali",
        "2025-12-11" to "Sultan of Selangor's Birthday",
        "2025-12-25" to "Christmas Day",
        "2026-01-01" to "New Year's Day",
        "2026-02-01" to "Thaipusam",
        "2026-02-02" to "Thaipusam (Observed)",
        "2026-02-17" to "Chinese New Year",
        "2026-02-18" to "Chinese New Year",
        "2026-03-07" to "Nuzul Al-Quran",
        "2026-03-20" to "Hari Raya Aidilfitri",
        "2026-03-21" to "Hari Raya Aidilfitri",
        "2026-05-01" to "Labour Day",
        "2026-05-27" to "Hari Raya Haji",
        "2026-05-31" to "Wesak Day",
        "2026-06-01" to "Agong's Birthday",
        "2026-06-17" to "Awal Muharram",
        "2026-08-25" to "Maulidur Rasul",
        "2026-08-31" to "National Day",
        "2026-09-16" to "Malaysia Day",
        "2026-11-08" to "Deepavali",
        "2026-11-09" to "Deepavali (Observed)",
        "2026-12-11" to "Sultan of Selangor's Birthday",
        "2026-12-25" to "Christmas Day",
        "2027-01-01" to "New Year's Day",
        "2027-01-22" to "Thaipusam",
        "2027-02-06" to "Chinese New Year",
        "2027-02-07" to "Chinese New Year",
        "2027-02-08" to "Chinese New Year (Observed)",
        "2027-02-24" to "Nuzul Al-Quran",
        "2027-03-10" to "Hari Raya Aidilfitri",
        "2027-03-11" to "Hari Raya Aidilfitri",
        "2027-05-01" to "Labour Day",
        "2027-05-17" to "Hari Raya Haji",
        "2027-05-20" to "Wesak Day",
        "2027-06-06" to "Awal Muharram",
        "2027-06-07" to "Agong's Birthday",
        "2027-08-15" to "Maulidur Rasul",
        "2027-08-31" to "National Day",
        "2027-09-16" to "Malaysia Day",
        "2027-10-28" to "Deepavali",
        "2027-12-11" to "Sultan of Selangor's Birthday",
        "2027-12-25" to "Christmas Day"
    )

    private val calDayCols = listOf(
        Triple("sunday", "sunFestivalName", "sunRemark"),
        Triple("monday", "monFestivalName", "monRemark"),
        Triple("tuesday", "tuesFestivalName", "tuesRemark"),
        Triple("wednesday", "wednesFestivalName", "wednesRemark"),
        Triple("thursday", "thursFestivalName", "thursRemark"),
        Triple("friday", "friFestivalName", "friRemark"),
        Triple("saturday", "saturFestivalName", "saturRemark")
    )

    fun parseAcademicCalendar(
        records: List<JSONObject>,
        semesterId: String = "",
        todayIso: String = getMytDateIso()
    ): AcademicCalendar {
        val weeksByDate = HashMap<String, Int>()
        val holidaysByDate = HashMap<String, String>(mySelangorHolidays)
        var currentWeek: Int? = null
        var maxWeek = 0

        for (row in records) {
            val ym = row.optStr("yearMonth").take(7)
            val wk = optIntNullable(row, "week")
            if (wk != null && wk > maxWeek) maxWeek = wk
            if (wk != null && row.optStr("isCurrentWeek") == "1") {
                currentWeek = wk
            }
            if (ym.length != 7 || ym[4] != '-') continue
            for ((dayCol, festCol, remCol) in calDayCols) {
                val dayNum = row.optStr(dayCol).toIntOrNull() ?: continue
                val iso = String.format(Locale.ENGLISH, "%s-%02d", ym, dayNum)
                if (wk != null) weeksByDate[iso] = wk
                val label = row.optStr(festCol).ifBlank { row.optStr(remCol) }
                if (label.isNotEmpty()) holidaysByDate[iso] = label
            }
        }
        if (currentWeek == null) currentWeek = weeksByDate[todayIso.take(10)]
        return AcademicCalendar(
            semesterId = semesterId,
            totalWeeks = maxWeek,
            currentWeek = currentWeek,
            weeksByDate = weeksByDate,
            holidaysByDate = holidaysByDate
        )
    }

    fun fetchAcademicCalendar(session: PortalSession, semesterId: String): AcademicCalendar {
        val q = URLEncoder.encode(semesterId, "UTF-8")
        val records = try {
            val res = acadRequest(
                session,
                "/mobile/api/jwxt-jcsj/calendar/query?yearSemesterId=$q&pageNo=1&pageSize=100",
                method = "GET"
            )
            val data = res.opt("data")
            val arr = when (data) {
                is JSONObject -> data.optJSONArray("records") ?: data.optJSONArray("list") ?: JSONArray()
                is JSONArray -> data
                else -> JSONArray()
            }
            (0 until arr.length()).mapNotNull { arr.optJSONObject(it) }
        } catch (_: Exception) {
            emptyList()
        }
        return parseAcademicCalendar(records, semesterId = semesterId)
    }

    fun getDateCalendarInfo(
        dateIso: String,
        calendar: AcademicCalendar? = null,
        classes: List<ClassSession>? = null
    ): DateCalendarInfo {
        val clean = dateIso.trim().take(10)
        var wk = calendar?.weeksByDate?.get(clean)
        if (wk == null && classes != null) {
            for (c in classes) {
                val parsed = c.week.trim().toIntOrNull()
                if (parsed != null) {
                    wk = parsed
                    break
                }
            }
        }
        val hol = (calendar?.holidaysByDate ?: mySelangorHolidays)[clean].orEmpty()
        return DateCalendarInfo(week = wk, weekLabel = if (wk != null) "W$wk" else "", holiday = hol)
    }
}
