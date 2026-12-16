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
    val teacherMarkedAbsentLocked: Boolean = false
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

    fun isEnded(todayIso: String? = null, nowHHmm: String? = null): Boolean {
        if (studentCourseSign.trim() == "2" || isEnd) return true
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
        return endM >= 0 && nowM >= 0 && nowM > endM + 5
    }

    fun isOpenForStudentAt(todayIso: String? = null, nowHHmm: String? = null): Boolean {
        if (settingId.isNullOrBlank() || statusCode == "1" || statusCode == "2") return false
        if (teacherMarkedAbsentLocked) return false
        if (isEnded(todayIso, nowHHmm)) return false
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

data class CheckinOutcome(
    val status: String, // signed_in, already_signed_in, none_open, status_only, failed
    val dateIso: String,
    val semesterId: String,
    val classes: List<ClassSession>,
    val primaryClass: ClassSession? = null,
    val message: String = "",
    val needsPin: Boolean = false,
    val session: PortalSession? = null
)

object AttendanceClient {
    private const val CAS_BASE = "https://cas.xmu.edu.my/lyuapServer"
    private const val ACAD_BASE = "https://acad.xmu.edu.my"
    private const val SHIRO_CAS_URL = "$ACAD_BASE/pc/shiro-cas"
    private const val TRY_LOGIN_URL = "$ACAD_BASE/pc/tryLoginUserInfo"
    const val PORTAL_ATTENDANCE_URL = "$ACAD_BASE/pc/#/ly-cea-mlxyjw-jxgc-ktkq/student/myAttendance?index=grd"
    private const val DESKTOP_UA =
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) " +
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"

    private val MYT_OFFSET: ZoneOffset = ZoneOffset.ofHours(8)
    private val PIN_KEYWORDS = listOf("code", "pin", "验证码", "签到码", "口令")

    private val CAS_AUTH_MESSAGES = mapOf(
        "PASSERROR" to "CAS rejected your password for this Student ID. Update your password to continue.",
        "NOUSER" to "XMUM CAS did not recognize this Student ID. Check your Student ID and password.",
        "USERLOCK" to "Your XMUM CAS account is temporarily locked. Unlock it first, then try again.",
        "USERDISABLED" to "Your XMUM CAS account is disabled. Contact XMUM IT support."
    )

    fun isPinError(message: String): Boolean {
        val low = message.lowercase()
        return PIN_KEYWORDS.any { low.contains(it) }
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
                    val kv = raw.substringBefore(";")
                    val eq = kv.indexOf('=')
                    if (eq <= 0) continue
                    val name = kv.substring(0, eq).trim()
                    val value = kv.substring(eq + 1).trim()
                    if (value.isEmpty() || value == "deleteMe") {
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
        val conn = (URL(urlStr).openConnection() as HttpURLConnection).apply {
            requestMethod = method
            instanceFollowRedirects = false
            connectTimeout = timeoutMs
            readTimeout = timeoutMs
            doInput = true
            for ((k, v) in headers) {
                setRequestProperty(k, v)
            }
            val ck = buildCookieHeader(cookies)
            if (ck.isNotEmpty()) {
                setRequestProperty("Cookie", ck)
            }
            if (body != null) {
                doOutput = true
                outputStream.use { it.write(body) }
            }
        }
        try {
            val status = conn.responseCode
            absorbCookies(cookies, conn)
            val stream = if (status in 200..399) conn.inputStream else (conn.errorStream ?: conn.inputStream)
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
            val loc = conn.getHeaderField("Location").orEmpty()
            return HttpResp(status, loc, bytes.toString(Charsets.UTF_8))
        } catch (exc: IOException) {
            throw PortalError("Network error: ${exc.message ?: exc.javaClass.simpleName}")
        } finally {
            conn.disconnect()
        }
    }

    private fun formEncode(pairs: List<Pair<String, String>>): ByteArray {
        return pairs.joinToString("&") { (k, v) ->
            "${URLEncoder.encode(k, "UTF-8")}=${URLEncoder.encode(v, "UTF-8")}"
        }.toByteArray(Charsets.UTF_8)
    }

    private fun isLatin1Clean(value: String): Boolean {
        if (value.isEmpty() || value.contains('\r') || value.contains('\n')) return false
        return value.all { it.code <= 0xFF }
    }

    fun loginCas(username: String, password: String): PortalSession {
        val cleanUser = username.trim().uppercase()
        if (cleanUser.isEmpty() || password.isEmpty()) {
            throw AuthError("Missing Student ID or CAS password.", "MISSING")
        }

        val cookies = LinkedHashMap<String, String>()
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
            cookies = cookies
        )

        val ticketJson = try {
            JSONObject(ticketResp.body)
        } catch (_: Exception) {
            throw PortalError("Invalid CAS response (HTTP ${ticketResp.status})")
        }

        val dataObj = ticketJson.optJSONObject("data")
        val metaObj = ticketJson.optJSONObject("meta")
        val errCode = (dataObj?.optString("code")?.takeIf { it.isNotBlank() }
            ?: ticketJson.optString("code").takeIf { it.isNotBlank() }
            ?: metaObj?.optString("code").orEmpty()).trim().uppercase()
        if (CAS_AUTH_MESSAGES.containsKey(errCode)) {
            throw AuthError(CAS_AUTH_MESSAGES[errCode]!!, errCode)
        }
        if (ticketResp.status >= 400) {
            throw PortalError("CAS login failed (HTTP ${ticketResp.status})")
        }

        val ticket = ticketJson.optString("ticket").takeIf { it.isNotBlank() }
            ?: dataObj?.optString("ticket")?.takeIf { it.isNotBlank() }
            ?: throw PortalError(metaObj?.optString("message")?.takeIf { it.isNotBlank() } ?: "CAS did not return ticket")

        val shiroResp = rawRequest(
            "$SHIRO_CAS_URL?ticket=${URLEncoder.encode(ticket, "UTF-8")}",
            method = "GET",
            headers = mapOf("User-Agent" to DESKTOP_UA),
            cookies = cookies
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
            cookies = cookies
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
        val authToken = cookies["Authorization"]?.takeIf { it.isNotBlank() }
            ?: d.optString("authorization").takeIf { it.isNotBlank() }
            ?: d.optString("tokenId").takeIf { it.isNotBlank() }
            ?: d.optString("accessToken").takeIf { it.isNotBlank() }
            ?: throw PortalError("Academic Portal session initialization failed")

        val extraHeaders = LinkedHashMap<String, String>()
        listOf(
            "loginuserid" to d.optString("userId"),
            "loginusername" to d.optString("userName"),
            "loginuserdepid" to d.optString("departmentId"),
            "loginuserdepname" to d.optString("departmentName"),
            "loginuserorgid" to d.optString("orgId")
        ).forEach { (k, v) ->
            if (isLatin1Clean(v)) extraHeaders[k] = v
        }

        return PortalSession(authToken = authToken, cookies = cookies, extraHeaders = extraHeaders)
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
                        val code = row.optString("semester").ifBlank { row.optString("semesterId") }.trim()
                        if (code.isNotEmpty()) return code
                    }
                }
                for (i in 0 until rawData.length()) {
                    val row = rawData.optJSONObject(i) ?: continue
                    val start = row.optString("ksrq").take(10)
                    val end = row.optString("jsrq").take(10)
                    if (start.isNotEmpty() && end.isNotEmpty() && todayIso in start..end) {
                        val code = row.optString("semester").ifBlank { row.optString("semesterId") }.trim()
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
                throw PortalError(meta.optString("message").ifBlank { "Academic API returned success=false" })
            }
            val sc = meta.opt("statusCode")?.toString()?.trim().orEmpty()
            if (sc.isNotEmpty() && sc != "200") {
                throw PortalError(meta.optString("message").ifBlank { "Academic API statusCode $sc" })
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
            val rawSetting = raw.opt("settingId")
            val settingId = if (rawSetting == null || rawSetting == JSONObject.NULL || rawSetting.toString().isBlank()) {
                null
            } else {
                rawSetting.toString().trim()
            }
            out.add(
                ClassSession(
                    arrangeDate = raw.optString("arrangeDate").trim(),
                    courseCode = raw.optString("courseCode").trim(),
                    courseName = raw.optString("courseName").ifBlank { raw.optString("openGroupName") }.trim(),
                    roomName = raw.optString("roomName").ifBlank { raw.optString("classroomName") }.trim(),
                    roomNumber = raw.optString("roomNumber").ifBlank { raw.optString("roomIdRanges") }.trim(),
                    startClassTime = raw.optString("startClassTime").ifBlank { raw.optString("startTime") }.trim().take(5),
                    endClassTime = raw.optString("endClassTime").ifBlank { raw.optString("endTime") }.trim().take(5),
                    settingId = settingId,
                    attendanceStatus = raw.optString("attendanceStatus").trim(),
                    signInStatus = raw.optString("signInStatus").trim(),
                    studentCourseSign = raw.optString("studentCourseSign").trim(),
                    isEnd = isTruthyFlag(raw.opt("isEnd")),
                    teacherMarkedAbsentLocked = isTruthyFlag(raw.opt("teacherMarkedAbsentLocked"))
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
        nowHHmm: String = getMytHHmm()
    ): CheckinOutcome {
        var sess = existingSession ?: loginCas(username, password)
        var sem = existingSemester?.takeIf { it.isNotBlank() } ?: fetchCurrentSemester(sess)
        val classes = try {
            fetchDailyClasses(sess, dateIso, sem)
        } catch (exc: PortalError) {
            if (existingSession == null) throw exc
            sess = loginCas(username, password)
            sem = fetchCurrentSemester(sess)
            fetchDailyClasses(sess, dateIso, sem)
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
            val activeSigned = classes.firstOrNull { isClassActiveNow(it, nowHHmm) && it.isSignedIn }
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
            } catch (exc: Exception) {
                submitErr = exc.message.orEmpty()
            }

            val meta = submitRes?.optJSONObject("meta")
            val msg = meta?.optString("message").orEmpty().ifBlank { submitErr }
            val submittedOk = submitRes != null &&
                !(meta != null && meta.has("success") && !meta.optBoolean("success", true)) &&
                submitRes.opt("data") != false &&
                (meta?.optBoolean("success", false) == true ||
                    submitRes.opt("data") == true ||
                    meta?.optInt("statusCode", 0) == 200)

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
}
