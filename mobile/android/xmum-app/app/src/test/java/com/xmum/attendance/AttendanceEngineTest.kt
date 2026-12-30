package com.xmum.attendance

import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.nio.file.Files

class AttendanceEngineTest {

    @Test
    fun casRsaMatchesPythonVector() {
        val expected =
            "13b3d46b67b4fb725c124af09718045353b5d59fad7915334c453fed372811d47" +
                "b4e734343e381cb4e5fb19d70c77a87d4bd2d24e7398f1fdeb4fda5c67ab345e" +
                "0ab0aeb01afc5fd447e64b855ca44a5497251ce803a60924aab050c9452eeede" +
                "217b5491f0bfb50ef6edc1b350f3ad1a73f6058f27b39a6317670c9c0dfc3ce"
        assertEquals(expected, CasRsa.encrypt("SecretPassword123"))
        assertEquals("", CasRsa.encrypt(""))
    }

    @Test
    fun bssidRssiAndRoomHelpers() {
        assertEquals("aa:bb:cc:dd:ee:11", RoomApManager.normalizeBssid("AA-BB-CC-DD-EE-11"))
        assertEquals("04:18:d6:0a:00:0c", RoomApManager.normalizeBssid("4:18:d6:a:0:c"))
        assertEquals("", RoomApManager.normalizeBssid("02:00:00:00:00:00"))
        assertEquals("", RoomApManager.normalizeBssid("00:00:00:00:00:00"))
        assertEquals(84, RoomApManager.rssiToSignalPct(-58))
        assertNull(RoomApManager.rssiToSignalPct(0))
        assertTrue(RoomApManager.isCampusSsid("Student-5G"))
        assertEquals("bc:62:0e:09:fe:40", RoomApManager.bssidPhysicalApBase("bc:62:0e:09:fe:41"))
        assertEquals("bc:62:0e:09:fe:40", RoomApManager.bssidPhysicalApBase("bc:62:0e:09:fe:55"))
        assertFalse(RoomApManager.isCampusSsid("Student@APU"))
        assertEquals("5 GHz", RoomApManager.frequencyToBand(5220))
        assertEquals("2.4 GHz", RoomApManager.frequencyToBand(2437))
    }

    @Test
    fun queryOptGuardRejectsBadPayloads() {
        val ok = AttendanceClient.parseQueryClassesResponse(
            JSONObject(
                """{"meta":{"success":true,"statusCode":200},"data":{"records":[{"courseCode":"MAT315","courseName":"Time Series","roomName":"A2#G11","startClassTime":"10:00","endClassTime":"12:00","settingId":"s1","attendanceStatus":"0"}]}}"""
            )
        )
        assertEquals(1, ok.size)
        assertTrue(ok[0].isOpenForStudent)

        var threw = false
        try {
            AttendanceClient.parseQueryClassesResponse(
                JSONObject("""{"meta":{"success":false,"message":"expired"},"data":false}""")
            )
        } catch (_: PortalError) {
            threw = true
        }
        assertTrue(threw)
    }

    @Test
    fun roomApMatchReportAndHeartbeatThrottle() {
        val dir = Files.createTempDirectory("xmum-android-test").toFile()
        try {
            val cache = File(dir, "room_aps.json")
            val state = File(dir, "install.json")
            val wifi = WifiSnapshot("Student-5G", "aa:bb:cc:dd:ee:11", "5 GHz", 86, false)

            // Remote fetch caches AP and matches
            var fetches = 0
            val m1 = RoomApManager.checkRoomApMatch("A2#G11", wifi, cache) {
                fetches++
                """{"aps":[{"bssid":"aa:bb:cc:dd:ee:11","ssid":"Student-5G","band":"5 GHz"}]}"""
            }
            assertTrue(m1.matched)
            assertEquals("matched", m1.status)
            assertEquals(1, fetches)

            // Local cache hit avoids second network fetch
            val m2 = RoomApManager.checkRoomApMatch("A2#G11", wifi, cache) {
                fetches++
                ""
            }
            assertTrue(m2.matched)
            assertEquals(1, fetches)

            // Wrong AP detected
            val mWrong = RoomApManager.checkRoomApMatch(
                "A2#G11",
                WifiSnapshot("Student-5G", "aa:bb:cc:dd:ee:99", "5 GHz", 70, false),
                cache
            ) { "" }
            assertEquals("different_ap", mWrong.status)

            // Weak signal does not report
            val posted = ArrayList<JSONObject>()
            val repWeak = RoomApManager.reportVerifiedRoomAp(
                "A2#G11",
                WifiSnapshot("Student-5G", "aa:bb:cc:dd:ee:22", "5 GHz", 40, false),
                cache
            ) { _, body -> posted.add(body); true }
            assertFalse(repWeak)
            assertTrue(posted.isEmpty())

            // Heartbeat sends once, throttles repeat, re-sends on version bump
            val beats = ArrayList<JSONObject>()
            assertTrue(RoomApManager.sendActiveHeartbeat(state, "1.6.6", nowMs = 10_000L) { _, b -> beats.add(b); true })
            assertFalse(RoomApManager.sendActiveHeartbeat(state, "1.6.6", nowMs = 20_000L) { _, b -> beats.add(b); true })
            assertTrue(RoomApManager.sendActiveHeartbeat(state, "1.7.0", nowMs = 25_000L) { _, b -> beats.add(b); true })
            assertEquals(2, beats.size)
            assertEquals("android", beats[0].getString("platform"))
            assertEquals(beats[0].getString("installId"), beats[1].getString("installId"))
        } finally {
            dir.deleteRecursively()
        }
    }

    @Test
    fun skippedEarlierClassIsNotOpenAndActiveClassPrioritized() {
        val parsed = AttendanceClient.parseQueryClassesResponse(
            JSONObject(
                """{"meta":{"success":true,"statusCode":200},"data":{"records":[""" +
                    """{"arrangeDate":"2026-12-16","courseCode":"CST401*","courseName":"Software Engineering","roomName":"A1#213","startClassTime":"10:00","endClassTime":"12:00","settingId":"s_morning","attendanceStatus":"0","studentCourseSign":"2"},""" +
                    """{"arrangeDate":"2026-12-16","courseCode":"MAT203","courseName":"Statistics","roomName":"A4#G10","startClassTime":"15:00","endClassTime":"17:00","settingId":"s_afternoon","attendanceStatus":"0","studentCourseSign":"1"}""" +
                    """]}}"""
            )
        )
        assertEquals(2, parsed.size)
        val morning = parsed[0]
        val afternoon = parsed[1]

        assertTrue(morning.isEnded("2026-12-16", "15:12"))
        assertFalse(morning.isOpenForStudentAt("2026-12-16", "15:12"))
        assertFalse(afternoon.isEnded("2026-12-16", "15:12"))
        assertTrue(afternoon.isOpenForStudentAt("2026-12-16", "15:12"))

        // Time-based fallback when studentCourseSign is absent
        val endedByTime = morning.copy(studentCourseSign = "")
        assertTrue(endedByTime.isEnded("2026-12-16", "15:12"))
        assertFalse(endedByTime.isOpenForStudentAt("2026-12-16", "15:12"))

        // Back-to-back prioritization at 12:00 puts newly started 12:00 class before ending 10:00 class
        val c10 = morning.copy(studentCourseSign = "1")
        val c12 = afternoon.copy(startClassTime = "12:00", endClassTime = "14:00")
        val ordered = AttendanceClient.prioritizeOpenClasses(listOf(c10, c12), "12:00")
        assertEquals(listOf("s_afternoon", "s_morning"), ordered.map { it.settingId })
    }

    @Test
    fun countdownAndCompactDateFormatting() {
        val cls = ClassSession(
            arrangeDate = "2026-12-16",
            courseCode = "MAT203",
            courseName = "Statistics",
            roomName = "A4#G10",
            roomNumber = "140",
            startClassTime = "15:00",
            endClassTime = "17:00",
            settingId = "s1",
            attendanceStatus = "0",
            signInStatus = "0"
        )
        assertEquals(Pair("In 18m", "soon"), AttendanceClient.formatCountdown(cls, "14:42"))
        assertEquals(Pair("In 2h 15m", "later"), AttendanceClient.formatCountdown(cls, "12:45"))
        assertEquals(Pair("Live · 45m left", "live"), AttendanceClient.formatCountdown(cls, "16:15"))
        assertNull(AttendanceClient.formatCountdown(cls, "17:00"))
        assertEquals("Wed, Dec 16", AttendanceClient.formatCompactDate("2026-12-16", "2026-12-16"))
        assertEquals("Fri, Jan 1, 2027", AttendanceClient.formatCompactDate("2027-01-01", "2026-12-16"))
        assertTrue(AttendanceClient.PORTAL_ATTENDANCE_URL.startsWith("https://acad.xmu.edu.my/"))
    }

    @Test
    fun attendanceRateAndSafeSkipsCalculation() {
        val records = listOf(
            JSONObject(
                """{"courseId":"1","courseCode":"MAT315","courseName":"Time Series","attendedCount":19,"absentCount":4,"attendedLearningTime":38,"absenceHours":8,"actualLearningTime":46,"attendanceRatePercent":83,"noPhysicalClass":false}"""
            ),
            JSONObject(
                """{"courseId":"2","courseCode":"AIT103","courseName":"Intelligence App","attendedCount":20,"absentCount":3,"attendedLearningTime":29,"absenceHours":5,"actualLearningTime":34,"attendanceRatePercent":85,"noPhysicalClass":false}"""
            )
        )
        val upcoming = (0 until 5).map { i ->
            ClassSession(
                arrangeDate = "2026-12-${20 + i}",
                courseCode = "MAT315",
                courseName = "Time Series",
                roomName = "A2#G11",
                roomNumber = "110",
                startClassTime = "13:00",
                endClassTime = "15:00",
                settingId = null,
                attendanceStatus = "",
                signInStatus = "",
                studentCourseSign = "0",
                courseId = "1"
            )
        } + listOf("09:00" to "10:00", "09:00" to "11:00", "09:00" to "11:00", "09:00" to "10:00", "09:00" to "11:00").mapIndexed { idx, (s, e) ->
            ClassSession(
                arrangeDate = "2026-12-${20 + idx}",
                courseCode = "AIT103",
                courseName = "Intelligence App",
                roomName = "A1#101",
                roomNumber = "10",
                startClassTime = s,
                endClassTime = e,
                settingId = null,
                attendanceStatus = "",
                signInStatus = "",
                studentCourseSign = "0",
                courseId = "2"
            )
        }
        val summary = AttendanceClient.computeAttendanceSummary(
            courseRecords = records,
            semesterClasses = upcoming,
            semesterId = "2026/09",
            nowDateIso = "2026-12-16",
            nowHHmm = "16:00"
        )
        val byCode = summary.courses.associateBy { it.courseCode }
        assertEquals(83, byCode["MAT315"]?.ratePercent)
        assertEquals("1 skip left", byCode["MAT315"]?.skipLabel)
        assertEquals("warn", byCode["MAT315"]?.skipTone)
        assertEquals("1–2 skips", byCode["AIT103"]?.skipLabel)
        assertTrue(byCode["AIT103"]?.meta?.contains("3.4h buffer (1×2h or 2×1h)") == true)
        assertEquals(84, summary.overallRatePercent)
    }

    @Test
    fun academicCalendarWeeksAndHolidays() {
        val calRows = listOf(
            JSONObject("""{"week":12,"isCurrentWeek":"1","yearMonth":"2026-12","wednesday":"16","thursday":"17","thursFestivalName":"XMUM Day"}"""),
            JSONObject("""{"week":13,"isCurrentWeek":"0","yearMonth":"2026-12","friday":"25"}""")
        )
        val cal = AttendanceClient.parseAcademicCalendar(calRows, semesterId = "2026/09", todayIso = "2026-12-16")
        assertEquals(12, cal.currentWeek)
        assertEquals(13, cal.totalWeeks)
        assertEquals("W12", AttendanceClient.getDateCalendarInfo("2026-12-16", cal).weekLabel)
        assertEquals("XMUM Day", AttendanceClient.getDateCalendarInfo("2026-12-17", cal).holiday)
        val dec25 = AttendanceClient.getDateCalendarInfo("2026-12-25", cal)
        assertEquals("W13", dec25.weekLabel)
        assertEquals("Christmas Day", dec25.holiday)
    }

    @Test
    fun updaterSemverAndHostAllowlist() {
        assertTrue(UpdateChecker.isNewerVersion("v1.7.0", "1.6.6"))
        assertTrue(UpdateChecker.isAllowedDownloadUrl("https://github.com/mirkomilmukhtorov/xmum-attendance/releases/download/v1.9.4/XMUM-Attendance-Android.apk"))
        assertFalse(UpdateChecker.isAllowedDownloadUrl("https://evil.example.com/app.apk"))
        assertEquals("2.5 MB", UpdateChecker.formatBytes(2_621_440L))
        assertEquals(
            "1.0 MB / 2.0 MB · 512 KB/s",
            UpdateChecker.formatDownloadDetail(DownloadProgress(1_048_576L, 2_097_152L, 524_288L, 0.5f))
        )
        assertTrue(ReleaseUpdate("1.9.4", "v1.9.4", "https://github.com/org/repo/releases/download/v1.9.4/app.apk").isDirectApk)
        assertFalse(ReleaseUpdate("1.9.4", "v1.9.4", "https://github.com/org/repo/releases/latest").isDirectApk)
        val tmpApk = File.createTempFile("xmum-test-", ".apk")
        try {
            var threw = false
            try {
                UpdateChecker.downloadApk("https://evil.example.com/bad.apk", tmpApk)
            } catch (_: SecurityException) {
                threw = true
            }
            assertTrue(threw)
        } finally {
            tmpApk.delete()
        }
        assertFalse(UpdateChecker.isNewerVersion("v1.6.6", "1.6.6"))
        assertTrue(UpdateChecker.isAllowedDownloadUrl("https://github.com/mirkomilmukhtorov/xmum-attendance/releases/download/v1.7.0/XMUM-Attendance-Android.apk"))
        assertFalse(UpdateChecker.isAllowedDownloadUrl("https://evil.example.com/app.apk"))
        assertFalse(UpdateChecker.isAllowedDownloadUrl("http://github.com/app.apk"))

        // Auto-download cooldown & APK verification
        val nowMs = 1_700_000_000_000L
        assertTrue(UpdateChecker.shouldAutoDownload("", 0L, "1.9.7", nowMs))
        assertFalse(UpdateChecker.shouldAutoDownload("1.9.7", nowMs - 10_000L, "1.9.7", nowMs))
        assertTrue(UpdateChecker.shouldAutoDownload("1.9.7", nowMs - 10_000L, "1.9.8", nowMs))
        assertTrue(UpdateChecker.shouldAutoDownload("1.9.7", nowMs - 7L * 3600L * 1000L, "1.9.7", nowMs))

        val validApk = File.createTempFile("xmum-valid-", ".apk")
        try {
            java.util.zip.ZipOutputStream(validApk.outputStream()).use { zos ->
                zos.putNextEntry(java.util.zip.ZipEntry("AndroidManifest.xml"))
                zos.write(ByteArray(32) { 1 })
                zos.closeEntry()
                zos.putNextEntry(java.util.zip.ZipEntry("classes.dex"))
                val payload = ByteArray(550_000)
                java.util.Random(42L).nextBytes(payload)
                zos.write(payload)
                zos.closeEntry()
            }
            val sha = UpdateChecker.sha256Hex(validApk)
            assertEquals(64, sha.length)
            assertTrue(UpdateChecker.verifyApkFile(validApk, sha))
            assertFalse(UpdateChecker.verifyApkFile(validApk, "0".repeat(64)))
        } finally {
            validApk.delete()
        }

        val dnsErr = java.net.UnknownHostException("Unable to resolve host \"release-assets.githubusercontent.com\"")
        assertTrue(UpdateChecker.isTransientNetworkError(dnsErr))
        assertFalse(UpdateChecker.isTransientNetworkError(SecurityException("Refusing untrusted")))
        assertTrue(UpdateChecker.formatUpdateError(dnsErr).contains("Couldn't reach GitHub"))
    }

    @Test
    fun credentialVaultMigratesLegacySwitchesAndRemovesAccounts() {
        // Legacy single-account migration
        val migrated = CredentialStore.parseVault(
            vaultJson = null,
            legacyUser = "cst2309001",
            legacyCt = "ct1",
            legacyIv = "iv1"
        )
        assertEquals("CST2309001", migrated.active)
        assertEquals(listOf("CST2309001"), migrated.orderedUsernames())

        // Add second account -> becomes active & first in order
        val added = CredentialStore.upsertVaultAccount(
            migrated,
            "ait2309002",
            EncryptedAccountRecord("ct2", "iv2")
        )
        assertEquals("AIT2309002", added.active)
        assertEquals(listOf("AIT2309002", "CST2309001"), added.orderedUsernames())

        // Round-trip JSON serialization
        val serialized = CredentialStore.serializeVault(added)
        val reparsed = CredentialStore.parseVault(serialized, null, null, null)
        assertEquals("AIT2309002", reparsed.active)
        assertEquals(listOf("AIT2309002", "CST2309001"), reparsed.orderedUsernames())

        // Switch back to first account
        val switched = CredentialStore.switchVaultAccount(reparsed, "CST2309001")!!
        assertEquals("CST2309001", switched.active)
        assertEquals(listOf("CST2309001", "AIT2309002"), switched.orderedUsernames())

        // Remove non-active preserves active
        val removedOther = CredentialStore.removeVaultAccount(switched, "AIT2309002")
        assertEquals("CST2309001", removedOther.active)
        assertEquals(listOf("CST2309001"), removedOther.orderedUsernames())

        // Remove active promotes remaining (or empties cleanly)
        val removedLast = CredentialStore.removeVaultAccount(removedOther, "CST2309001")
        assertEquals("", removedLast.active)
        assertTrue(removedLast.orderedUsernames().isEmpty())
    }

    @Test
    fun optStrHandlesJsonNullAndRoomUrlEncodesSpacesAsPercent20() {
        val obj = JSONObject()
            .put("nullField", JSONObject.NULL)
            .put("realField", "  A1#201  ")
        assertEquals("", obj.optStr("nullField"))
        assertEquals("", obj.optStr("missingField"))
        assertEquals("A1#201", obj.optStr("realField"))

        // parseAcademicCalendar must not store literal "null" for JSONObject.NULL festival/remark cells
        val calRow = JSONObject()
            .put("yearMonth", "2026-12")
            .put("week", 14)
            .put("isCurrentWeek", "1")
            .put("monday", "14")
            .put("monFestivalName", JSONObject.NULL)
            .put("monRemark", JSONObject.NULL)
        val cal = AttendanceClient.parseAcademicCalendar(listOf(calRow), "2026/09", "2026-12-14")
        assertEquals(14, cal.weeksByDate["2026-12-14"])
        assertEquals("", cal.holidaysByDate["2026-12-14"].orEmpty())

        // parseQueryClassesResponse must not store literal "null" for JSONObject.NULL fields
        val clsPayload = JSONObject().put(
            "data",
            JSONObject().put(
                "records",
                JSONArray().put(
                    JSONObject()
                        .put("arrangeDate", "2026-12-17")
                        .put("courseCode", "CST101")
                        .put("courseName", "Algorithms")
                        .put("roomName", JSONObject.NULL)
                        .put("classroomName", "B1#204")
                        .put("attendanceStatus", JSONObject.NULL)
                        .put("signInStatus", "1")
                        .put("settingId", JSONObject.NULL)
                )
            )
        )
        val classes = AttendanceClient.parseQueryClassesResponse(clsPayload)
        assertEquals(1, classes.size)
        assertEquals("B1#204", classes[0].roomName)
        assertEquals("1", classes[0].statusCode)
        assertNull(classes[0].settingId)

        // RoomApManager encodes spaces in room path as %20 instead of +
        val seenUrls = ArrayList<String>()
        val tmp = File.createTempFile("xmum-room-space-", ".json")
        try {
            RoomApManager.checkRoomApMatch(
                roomName = "D1 G01",
                wifi = WifiSnapshot(ssid = "Student-5G", bssid = "bc:62:0e:09:fe:55"),
                cacheFile = tmp,
                registryUrl = "https://example.test",
                fetchFn = { u -> seenUrls.add(u); "{\"aps\":[]}" }
            )
            assertEquals(1, seenUrls.size)
            assertTrue(seenUrls[0].endsWith("/api/v1/rooms/D1%20G01"))
        } finally {
            tmp.delete()
        }
    }

    @Test
    fun wave2VaultKeyAliasStatsRoundingAndUpdateTransientErrors() {
        // CredentialStore vault preserves non-default keyAlias without breaking default records
        val recDefault = EncryptedAccountRecord("ct1", "iv1")
        val recRotated = EncryptedAccountRecord("ct2", "iv2", "xmum_att_aes_v1_999")
        var state = AccountVaultState(active = "", accounts = LinkedHashMap())
        state = CredentialStore.upsertVaultAccount(state, "CST1", recDefault)
        state = CredentialStore.upsertVaultAccount(state, "CST2", recRotated)
        val raw = CredentialStore.serializeVault(state)
        val parsed = CredentialStore.parseVault(raw, null, null, null)
        assertEquals("CST2", parsed.active)
        assertEquals(CredentialStore.DEFAULT_KEY_ALIAS, parsed.accounts["CST1"]?.keyAlias)
        assertEquals("xmum_att_aes_v1_999", parsed.accounts["CST2"]?.keyAlias)
        assertTrue(CredentialStore.isPermanentKeyFailure(java.security.InvalidKeyException("bad key")))
        assertFalse(CredentialStore.isPermanentKeyFailure(RuntimeException("transient")))

        // AttendanceClient bestFinal 1-decimal rounding parity with Python/iOS (proj=30, absent=6.01 -> 80.0 -> 0 skips left)
        val rec = JSONObject()
            .put("courseId", "c1")
            .put("courseCode", "AIT103")
            .put("courseName", "AI")
            .put("attendedCount", 10)
            .put("absentCount", 3)
            .put("attendedLearningTime", 21.99)
            .put("absenceHours", 6.01)
            .put("actualLearningTime", 28.0)
        val futureCls = ClassSession(
            arrangeDate = "2026-12-20",
            courseCode = "AIT103",
            courseName = "AI",
            roomName = "A1#201",
            roomNumber = "201",
            startClassTime = "10:00",
            endClassTime = "12:00",
            settingId = null,
            attendanceStatus = "",
            signInStatus = "",
            courseId = "c1"
        )
        val summary = AttendanceClient.computeAttendanceSummary(
            courseRecords = listOf(rec),
            semesterClasses = listOf(futureCls),
            semesterId = "2026/09",
            nowDateIso = "2026-12-17",
            nowHHmm = "09:00"
        )
        assertEquals("0 skips left", summary.courses[0].skipLabel)

        // UpdateChecker classifies truncated IOException & HTTP 429 as transient, but InterruptedIOException (cancel) as non-transient
        assertTrue(UpdateChecker.isTransientNetworkError(java.io.IOException("Connection dropped early")))
        assertTrue(UpdateChecker.isTransientNetworkError(IllegalStateException("Download failed (HTTP 429)")))
        assertFalse(UpdateChecker.isTransientNetworkError(java.io.InterruptedIOException("Update download cancelled")))
        assertTrue(UpdateChecker.isTransientNetworkError(java.net.SocketTimeoutException("read timed out")))
    }

    @Test
    fun wave3TransientKeyFailureNeverTriggersPermanentRotation() {
        // Non-permanent KeyStore failures (e.g. IPC timeout, SecurityException) must NEVER be classified as permanent
        assertFalse(CredentialStore.isPermanentKeyFailure(IllegalStateException("Keystore IPC temporarily unavailable")))
        assertFalse(CredentialStore.isPermanentKeyFailure(SecurityException("Keystore service busy")))
        assertTrue(CredentialStore.isPermanentKeyFailure(RuntimeException("wrapped", java.security.InvalidKeyException("key invalid"))))
        assertTrue(CredentialStore.isPermanentKeyFailure(java.security.UnrecoverableKeyException("key wiped")))
    }

    @Test
    fun wave4HeaderAsciiGuardRejectsNonAsciiAndControls() {
        // OkHttp HttpURLConnection.setRequestProperty rejects 0x80..0xFF and control chars (except \t)
        assertTrue(AttendanceClient.isLatin1Clean("CST2309001"))
        assertTrue(AttendanceClient.isLatin1Clean("John Doe\tCS"))
        assertFalse(AttendanceClient.isLatin1Clean(""))
        assertFalse(AttendanceClient.isLatin1Clean("José\u00E9"))
        assertFalse(AttendanceClient.isLatin1Clean("Dept\u00A0Name"))
        assertFalse(AttendanceClient.isLatin1Clean("bad\u0007bell"))
        assertFalse(AttendanceClient.isLatin1Clean("bad\u007Fdel"))
        assertFalse(AttendanceClient.isLatin1Clean("line1\r\nline2"))
    }

    @Test
    fun wave5ThemePaletteTokensMatchAppleCraftLightAndDark() {
        assertFalse(ThemePalette.LIGHT.isDarkMode)
        assertTrue(ThemePalette.DARK.isDarkMode)
        assertEquals(0xFFF5F5F7.toInt(), ThemePalette.LIGHT.bg)
        assertEquals(0xFF0B0E14.toInt(), ThemePalette.DARK.bg)
        assertEquals(0xFF141923.toInt(), ThemePalette.DARK.surface)
        assertEquals(0xFF2A3346.toInt(), ThemePalette.DARK.thumbBg)
        assertEquals(0xFF108253.toInt(), ThemePalette.DARK.primary)
        assertEquals(0xFF3EE0A0.toInt(), ThemePalette.DARK.accentText)
        assertEquals(Pair(ThemePalette.DARK.successBg, ThemePalette.DARK.successFg), ThemePalette.DARK.toneColors("success"))
        assertEquals(Pair(ThemePalette.LIGHT.dangerBg, ThemePalette.LIGHT.dangerFg), ThemePalette.LIGHT.toneColors("danger"))
        assertEquals(Pair(ThemePalette.LIGHT.neutralBg, ThemePalette.LIGHT.neutralFg), ThemePalette.LIGHT.toneColors("other"))
    }

    @Test
    fun wave6BuildConfigVersionAndUnpaddedBssidAndManifestHardening() {
        assertEquals("1.9.33", BuildConfig.VERSION_NAME)
        assertEquals(10933, BuildConfig.VERSION_CODE)
        assertEquals("bc:62:0e:09:fe:41", RoomApManager.normalizeBssid("bc:62:e:9:fe:41"))
        assertEquals("00:0a:0b:0c:0d:0e", RoomApManager.normalizeBssid("0:a:b:c:d:e"))
        assertEquals("", RoomApManager.normalizeBssid("00:00:00:00:00:00"))
    }

    @Test
    fun fastSigninSessionCacheTtlAndExpiredDetection() {
        val baseMs = 1_770_000_000_000L
        val cookies = java.util.concurrent.ConcurrentHashMap<String, String>()
        cookies["JSESSIONID"] = "sid-fast-1"
        val sess = PortalSession(
            authToken = "bearer-fast-1",
            cookies = cookies,
            extraHeaders = mapOf("loginuserid" to "u123")
        )
        val raw = AttendanceClient.serializeSessionCache(sess, "2026/09", nowMs = baseMs)
        assertNotNull(raw)

        // Fresh hit (<4h): restores both session and semesterId
        val fresh = AttendanceClient.deserializeSessionCache(raw, nowMs = baseMs + 600_000L)
        assertNotNull(fresh)
        assertNotNull(fresh!!.session)
        assertEquals("bearer-fast-1", fresh.session!!.authToken)
        assertEquals("sid-fast-1", fresh.session!!.cookies["JSESSIONID"])
        assertEquals("u123", fresh.session!!.extraHeaders["loginuserid"])
        assertEquals("2026/09", fresh.semesterId)

        // After 4h session TTL (<14d): session expires, semesterId survives
        val semOnly = AttendanceClient.deserializeSessionCache(raw, nowMs = baseMs + 5L * 3600_000L)
        assertNotNull(semOnly)
        assertNull(semOnly!!.session)
        assertEquals("2026/09", semOnly.semesterId)

        // After 14d semester TTL: fully expired
        val expired = AttendanceClient.deserializeSessionCache(raw, nowMs = baseMs + 15L * 86_400_000L)
        assertNull(expired)
        assertNull(AttendanceClient.deserializeSessionCache("{broken-json", nowMs = baseMs))

        // Session expiration error classifier
        assertTrue(AttendanceClient.isSessionExpiredError(PortalError("Academic session expired (HTTP 401)")))
        assertTrue(AttendanceClient.isSessionExpiredError(PortalError("Academic API HTTP 302 on /query")))
        assertFalse(AttendanceClient.isSessionExpiredError(PortalError("Network error: connect timed out")))
    }

    @Test
    fun round2OpenClassThreeMinuteCacheTtlAndDateGuard() {
        val baseMs = 1_770_000_000_000L
        val cookies = java.util.concurrent.ConcurrentHashMap<String, String>()
        cookies["JSESSIONID"] = "sid-oc-1"
        val sess = PortalSession(
            authToken = "bearer-oc-1",
            cookies = cookies,
            extraHeaders = mapOf("loginuserid" to "u123")
        )
        val openCls = ClassSession(
            arrangeDate = "2026-12-22",
            courseCode = "SWE301",
            courseName = "Fast Systems",
            roomName = "A2#G11",
            roomNumber = "211",
            startClassTime = "10:00",
            endClassTime = "12:00",
            settingId = "s_open_1",
            attendanceStatus = "0",
            signInStatus = "0"
        )
        val raw = AttendanceClient.serializeSessionCache(
            session = sess,
            semesterId = "2026/09",
            nowMs = baseMs,
            openClass = openCls
        )
        assertNotNull(raw)

        // Fresh (<3 min) and same date: restores openClass
        val fresh = AttendanceClient.deserializeSessionCache(
            raw,
            nowMs = baseMs + 90_000L,
            todayIso = "2026-12-22"
        )
        assertNotNull(fresh)
        assertNotNull(fresh!!.openClass)
        assertEquals("s_open_1", fresh.openClass!!.settingId)
        assertEquals("A2#G11", fresh.openClass!!.roomName)

        // Wrong date: drops openClass while keeping 4h session
        val wrongDate = AttendanceClient.deserializeSessionCache(
            raw,
            nowMs = baseMs + 90_000L,
            todayIso = "2026-12-23"
        )
        assertNotNull(wrongDate)
        assertNotNull(wrongDate!!.session)
        assertNull(wrongDate.openClass)

        // Expired (>3 min, <4h): drops openClass while keeping 4h session
        val expiredOpen = AttendanceClient.deserializeSessionCache(
            raw,
            nowMs = baseMs + 200_000L,
            todayIso = "2026-12-22"
        )
        assertNotNull(expiredOpen)
        assertNotNull(expiredOpen!!.session)
        assertNull(expiredOpen.openClass)
    }

    @Test
    fun exactApiAttendanceStatusClosedEndedLeaveAndNotApplicable() {
        val parsed = AttendanceClient.parseQueryClassesResponse(
            JSONObject(
                """{"meta":{"success":true,"statusCode":200},"data":{"records":[""" +
                    """{"arrangeDate":"2026-12-30","courseCode":"MAT203","courseName":"Stats","roomName":"A4#G10","startClassTime":"14:00","endClassTime":"16:00","settingId":"s1","attendanceStatus":"0","studentCourseSign":"2","backGroundColor":"1","attendanceMethod":"1","attendanceStatusName":"Absent"},""" +
                    """{"arrangeDate":"2026-12-30","courseCode":"CSC101","courseName":"Algo","roomName":"A1#101","startClassTime":"13:00","endClassTime":"15:00","settingId":"s2","attendanceStatus":"0","studentCourseSign":"1","backGroundColor":"2"},""" +
                    """{"arrangeDate":"2026-12-30","courseCode":"AIT103","courseName":"AI","roomName":"A2#205","startClassTime":"14:00","endClassTime":"16:00","settingId":"s3","attendanceStatus":"0","studentCourseSign":"1","backGroundColor":"1","studentOtherStatus":"3"},""" +
                    """{"arrangeDate":"2026-12-30","courseCode":"SWE301","courseName":"SE","roomName":"A2#206","startClassTime":"14:00","endClassTime":"16:00","settingId":"s4","attendanceStatus":"0","studentCourseSign":"1","backGroundColor":"1","notEnrolled":true},""" +
                    """{"arrangeDate":"2026-12-30","courseCode":"PHY101","courseName":"Physics","roomName":"B1#101","startClassTime":"14:00","endClassTime":"16:00","settingId":"s5","attendanceStatus":"","studentCourseSign":"1","backGroundColor":"1"}""" +
                    """]}}"""
            )
        )
        val byCode = parsed.associateBy { it.courseCode }
        val closedMid = byCode["MAT203"]!!
        val endedBg = byCode["CSC101"]!!
        val onLeave = byCode["AIT103"]!!
        val notEnrolled = byCode["SWE301"]!!
        val notStarted = byCode["PHY101"]!!

        assertTrue(closedMid.isAttendanceClosed)
        assertFalse(closedMid.isClassTimeEnded("2026-12-30", "14:20"))
        assertFalse(closedMid.isOpenForStudentAt("2026-12-30", "14:20"))
        assertEquals(Pair("Closed", "danger"), AttendanceClient.classifyClassBadge(closedMid, 0L, "2026-12-30", "14:20"))

        assertTrue(endedBg.isClassTimeEnded("2026-12-30", "14:20"))
        assertFalse(endedBg.isOpenForStudentAt("2026-12-30", "14:20"))
        assertEquals(Pair("Absent", "danger"), AttendanceClient.classifyClassBadge(endedBg, 0L, "2026-12-30", "14:20"))

        // 0-minute grace past endClassTime (15:01 > 15:00)
        val endedByClock = endedBg.copy(backGroundColor = "1")
        assertTrue(endedByClock.isClassTimeEnded("2026-12-30", "15:01"))
        assertFalse(endedByClock.isOpenForStudentAt("2026-12-30", "15:01"))

        assertTrue(onLeave.isOnLeave)
        assertFalse(onLeave.isOpenForStudentAt("2026-12-30", "14:20"))
        assertEquals(Pair("On Leave", "info"), AttendanceClient.classifyClassBadge(onLeave, 0L, "2026-12-30", "14:20"))

        assertTrue(notEnrolled.isNotApplicable)
        assertFalse(notEnrolled.isOpenForStudentAt("2026-12-30", "14:20"))
        assertEquals(Pair("N/A", "neutral"), AttendanceClient.classifyClassBadge(notEnrolled, 0L, "2026-12-30", "14:20"))

        assertFalse(notStarted.isOpenForStudentAt("2026-12-30", "14:20"))
        assertEquals(Pair("Not Open", "neutral"), AttendanceClient.classifyClassBadge(notStarted, 0L, "2026-12-30", "14:20"))

        assertEquals("Attendance closed", AttendanceClient.summarizeTodayStatus(listOf(closedMid), "2026-12-30", "14:20"))
        assertEquals("Attendance ended", AttendanceClient.summarizeTodayStatus(listOf(endedBg), "2026-12-30", "15:01"))
        assertEquals("Attendance not open yet", AttendanceClient.summarizeTodayStatus(listOf(notStarted), "2026-12-30", "14:20"))

        assertTrue(AttendanceClient.isClosedOrEndedError("Attendance has ended"))
        assertTrue(AttendanceClient.isClosedOrEndedError("考勤已结束"))
        assertFalse(AttendanceClient.isClosedOrEndedError("Invalid PIN code"))
        assertTrue(AttendanceClient.isPinError("Invalid PIN code"))
        assertFalse(AttendanceClient.isPinError("Attendance code ended"))
    }
}
