package com.xmum.attendance

import android.Manifest
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import android.text.InputType
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.widget.Button
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.ScrollView
import android.widget.TextView
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.core.app.ActivityCompat
import androidx.core.content.ContextCompat
import java.io.File
import java.util.concurrent.Executors

class MainActivity : AppCompatActivity() {

    companion object {
        const val EXTRA_AUTO_CHECKIN = "com.xmum.attendance.AUTO_CHECKIN"
        private const val REQ_LOCATION = 401
    }

    private val executor = Executors.newCachedThreadPool()
    private lateinit var credStore: CredentialStore
    private lateinit var apCacheFile: File
    private lateinit var installStateFile: File

    private lateinit var updateBannerSlot: LinearLayout
    private lateinit var cardContainer: LinearLayout
    private lateinit var footerContainer: LinearLayout

    private var activeReqId = 0
    private var currentSession: PortalSession? = null
    private var currentSemester: String? = null
    private var activeDayKey = "today"
    private val scheduleCache = HashMap<String, List<ClassSession>>()
    private var lastTodayOutcome: CheckinOutcome? = null

    private val cBg = Color.parseColor("#F3F6F4")
    private val cSurface = Color.parseColor("#FFFFFF")
    private val cSurfaceAlt = Color.parseColor("#F7FAF8")
    private val cBorder = Color.parseColor("#DCE4DF")
    private val cPrimary = Color.parseColor("#164630")
    private val cHero = Color.parseColor("#143E2B")
    private val cHeroAccent = Color.parseColor("#2B7A54")
    private val cHeroSub = Color.parseColor("#B8DBC9")
    private val cSecBg = Color.parseColor("#EDF1EE")
    private val cText = Color.parseColor("#111827")
    private val cMuted = Color.parseColor("#52605A")
    private val cSuccessBg = Color.parseColor("#E8F5EE")
    private val cSuccessFg = Color.parseColor("#14532D")
    private val cWarnBg = Color.parseColor("#FEF3C7")
    private val cWarnFg = Color.parseColor("#92400E")
    private val cDangerBg = Color.parseColor("#FEE2E2")
    private val cDangerFg = Color.parseColor("#B91C1C")
    private val cNeutralBg = Color.parseColor("#EEF2EF")
    private val cNeutralFg = Color.parseColor("#4B5563")

    private fun dp(v: Int): Int = TypedValue.applyDimension(
        TypedValue.COMPLEX_UNIT_DIP,
        v.toFloat(),
        resources.displayMetrics
    ).toInt()

    private fun roundedBg(fill: Int, radiusDp: Int, strokeColor: Int? = null, strokeDp: Int = 1): GradientDrawable {
        return GradientDrawable().apply {
            setColor(fill)
            cornerRadius = dp(radiusDp).toFloat()
            if (strokeColor != null) setStroke(dp(strokeDp), strokeColor)
        }
    }

    private fun currentVersionName(): String {
        return try {
            packageManager.getPackageInfo(packageName, 0).versionName ?: "1.6.6"
        } catch (_: Exception) {
            "1.6.6"
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.statusBarColor = cHero
        credStore = CredentialStore(this)
        apCacheFile = File(filesDir, "room_aps.json")
        installStateFile = File(filesDir, "install.json")

        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setBackgroundColor(cBg)
            layoutParams = ViewGroup.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT
            )
        }

        // XMUM Forest Green Hero Banner
        val hero = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setBackgroundColor(cHero)
            setPadding(dp(20), dp(18), dp(20), dp(16))
        }
        val logo = ImageView(this).apply {
            setImageResource(R.drawable.ic_xmum_logo)
            layoutParams = LinearLayout.LayoutParams(dp(44), dp(44)).apply { marginEnd = dp(12) }
        }
        val titleCol = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }
        titleCol.addView(TextView(this).apply {
            text = "XMUM Attendance"
            setTextColor(Color.WHITE)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 20f)
            setTypeface(null, Typeface.BOLD)
        })
        titleCol.addView(TextView(this).apply {
            text = "1-Tap Classroom Check-In"
            setTextColor(cHeroSub)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
        })
        hero.addView(logo)
        hero.addView(titleCol)
        root.addView(hero)
        root.addView(View(this).apply {
            setBackgroundColor(cHeroAccent)
            layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(3))
        })

        val scroll = ScrollView(this).apply {
            isFillViewport = true
            layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f)
        }
        val body = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(16), dp(14), dp(16), dp(18))
        }

        updateBannerSlot = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            visibility = View.GONE
        }
        body.addView(updateBannerSlot)

        cardContainer = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            background = roundedBg(cSurface, 12, cBorder, 1)
            setPadding(dp(18), dp(16), dp(18), dp(16))
        }
        body.addView(cardContainer)

        footerContainer = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT
            ).apply { topMargin = dp(12) }
        }
        body.addView(footerContainer)

        scroll.addView(body)
        root.addView(scroll)
        setContentView(root)

        // Non-blocking background update check + 24h anonymous heartbeat
        val ver = currentVersionName()
        executor.execute {
            RoomApManager.sendActiveHeartbeat(installStateFile, ver)
        }
        executor.execute {
            val upd = UpdateChecker.checkForUpdate(ver)
            if (upd != null) {
                safeUi { showUpdateBanner(upd) }
            }
        }

        requestWifiLocationIfNeeded()
        startInitialFlow()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        if (intent.getBooleanExtra(EXTRA_AUTO_CHECKIN, false) && credStore.load() != null) {
            runCheckinFlow()
        }
    }

    override fun onDestroy() {
        super.onDestroy()
        executor.shutdownNow()
    }

    private fun safeUi(block: () -> Unit) {
        runOnUiThread {
            if (!isFinishing && !isDestroyed) block()
        }
    }

    private fun requestWifiLocationIfNeeded() {
        val granted = ContextCompat.checkSelfPermission(this, Manifest.permission.ACCESS_FINE_LOCATION) ==
            PackageManager.PERMISSION_GRANTED
        if (!granted) {
            val pref = getSharedPreferences("xmum_att_ui", MODE_PRIVATE)
            if (!pref.getBoolean("asked_loc_once", false)) {
                pref.edit().putBoolean("asked_loc_once", true).apply()
                ActivityCompat.requestPermissions(
                    this,
                    arrayOf(Manifest.permission.ACCESS_FINE_LOCATION),
                    REQ_LOCATION
                )
            }
        }
    }

    private fun showUpdateBanner(upd: ReleaseUpdate) {
        updateBannerSlot.removeAllViews()
        val bar = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            background = roundedBg(cSuccessBg, 10, Color.parseColor("#BFE3CE"), 1)
            setPadding(dp(12), dp(10), dp(12), dp(10))
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT
            ).apply { bottomMargin = dp(12) }
        }
        val txt = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)
        }
        txt.addView(TextView(this).apply {
            text = "Update v${upd.version} available"
            setTextColor(cSuccessFg)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            setTypeface(null, Typeface.BOLD)
        })
        txt.addView(TextView(this).apply {
            text = "Saved login stays preserved."
            setTextColor(cMuted)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
        })
        val btn = makeButton("Update", primary = true) {
            startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(upd.downloadUrl)))
        }.apply {
            setPadding(dp(14), dp(6), dp(14), dp(6))
            minHeight = dp(34)
        }
        bar.addView(txt)
        bar.addView(btn)
        updateBannerSlot.addView(bar)
        updateBannerSlot.visibility = View.VISIBLE
    }

    private fun startInitialFlow() {
        val saved = credStore.load()
        if (saved != null) {
            runCheckinFlow()
        } else {
            showLoginScreen()
        }
    }

    private fun makeButton(label: String, primary: Boolean, onClick: () -> Unit): Button {
        return Button(this).apply {
            text = label
            isAllCaps = false
            setTextColor(if (primary) Color.WHITE else cText)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
            setTypeface(null, Typeface.BOLD)
            background = roundedBg(if (primary) cPrimary else cSecBg, 10, if (primary) null else cBorder, 1)
            setPadding(dp(16), dp(10), dp(16), dp(10))
            setOnClickListener { onClick() }
        }
    }

    private fun makePill(label: String, bg: Int, fg: Int): TextView {
        return TextView(this).apply {
            text = label
            setTextColor(fg)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
            setTypeface(null, Typeface.BOLD)
            background = roundedBg(bg, 6)
            setPadding(dp(8), dp(4), dp(8), dp(4))
        }
    }

    private fun renderDayTabs(selectedKey: String) {
        activeDayKey = selectedKey
        val row = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT
            ).apply { bottomMargin = dp(12) }
        }
        val items = listOf("yesterday" to "Yesterday", "today" to "Today", "tomorrow" to "Tomorrow")
        items.forEachIndexed { idx, (key, title) ->
            val btn = makeButton(title, primary = (key == selectedKey)) {
                loadScheduleTab(key)
            }.apply {
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
                setPadding(dp(8), dp(8), dp(8), dp(8))
                layoutParams = LinearLayout.LayoutParams(0, dp(38), 1f).apply {
                    if (idx > 0) marginStart = dp(8)
                }
            }
            row.addView(btn)
        }
        cardContainer.addView(row)
    }

    private fun renderFooter() {
        footerContainer.removeAllViews()
        val checkBtn = makeButton("Check Again", primary = true) { runCheckinFlow() }.apply {
            layoutParams = LinearLayout.LayoutParams(0, dp(44), 1f).apply { marginEnd = dp(8) }
        }
        val switchBtn = makeButton("Switch Account", primary = false) {
            val saved = credStore.load()
            showLoginScreen(prefillUser = saved?.first.orEmpty())
        }.apply {
            layoutParams = LinearLayout.LayoutParams(0, dp(44), 1f)
        }
        footerContainer.addView(checkBtn)
        footerContainer.addView(switchBtn)
    }

    private fun showLoginScreen(prefillUser: String = "", errorMessage: String = "") {
        activeReqId++
        currentSession = null
        currentSemester = null
        scheduleCache.clear()
        lastTodayOutcome = null
        cardContainer.removeAllViews()
        footerContainer.removeAllViews()

        cardContainer.addView(TextView(this).apply {
            text = "Sign in with XMUM CAS"
            setTextColor(cText)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 18f)
            setTypeface(null, Typeface.BOLD)
        })
        cardContainer.addView(TextView(this).apply {
            text = "Encrypted locally in Android Keystore — preserved across updates."
            setTextColor(cMuted)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            setPadding(0, dp(4), 0, dp(14))
        })

        val userInput = EditText(this).apply {
            hint = "Student ID (e.g. CST2309001)"
            setText(prefillUser)
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_CAP_CHARACTERS
            background = roundedBg(cSurfaceAlt, 8, cBorder, 1)
            setPadding(dp(12), dp(12), dp(12), dp(12))
            setTextColor(cText)
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT
            ).apply { bottomMargin = dp(10) }
        }
        val passInput = EditText(this).apply {
            hint = "CAS Password"
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
            background = roundedBg(cSurfaceAlt, 8, cBorder, 1)
            setPadding(dp(12), dp(12), dp(12), dp(12))
            setTextColor(cText)
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT
            ).apply { bottomMargin = dp(8) }
        }
        val errView = TextView(this).apply {
            text = errorMessage
            setTextColor(cDangerFg)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            visibility = if (errorMessage.isNotEmpty()) View.VISIBLE else View.GONE
            setPadding(0, dp(2), 0, dp(8))
        }
        val saveBtn = makeButton("Save & Check In", primary = true) {
            val u = userInput.text.toString().trim().uppercase()
            val p = passInput.text.toString()
            if (u.isEmpty() || p.isEmpty()) {
                errView.text = "Both Student ID and password are required."
                errView.visibility = View.VISIBLE
                return@makeButton
            }
            credStore.save(u, p)
            runCheckinFlow()
        }.apply {
            layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(46))
        }

        cardContainer.addView(userInput)
        cardContainer.addView(passInput)
        cardContainer.addView(errView)
        cardContainer.addView(saveBtn)
    }

    private fun showLoading(headline: String, detail: String) {
        cardContainer.removeAllViews()
        val box = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER_HORIZONTAL
            setPadding(0, dp(36), 0, dp(36))
        }
        box.addView(ProgressBar(this).apply {
            layoutParams = LinearLayout.LayoutParams(dp(40), dp(40)).apply { bottomMargin = dp(14) }
        })
        box.addView(TextView(this).apply {
            text = headline
            setTextColor(cText)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 16f)
            setTypeface(null, Typeface.BOLD)
            gravity = Gravity.CENTER
        })
        box.addView(TextView(this).apply {
            text = detail
            setTextColor(cMuted)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            gravity = Gravity.CENTER
            setPadding(0, dp(4), 0, 0)
        })
        cardContainer.addView(box)
        renderFooter()
    }

    private fun runCheckinFlow(pinCode: String = "") {
        val creds = credStore.load()
        if (creds == null) {
            showLoginScreen()
            return
        }
        val (user, pass) = creds
        val reqId = ++activeReqId
        showLoading("Checking Attendance...", "Account · $user")

        executor.execute {
            val wifi = RoomApManager.readCurrentWifiInfo(this)
            try {
                val outcome = AttendanceClient.runAttendanceCheckin(
                    username = user,
                    password = pass,
                    code = pinCode,
                    statusOnly = false,
                    existingSession = currentSession,
                    existingSemester = currentSemester
                )
                if (reqId != activeReqId) return@execute
                currentSession = outcome.session
                currentSemester = outcome.semesterId
                scheduleCache[outcome.dateIso] = outcome.classes
                lastTodayOutcome = outcome

                var apMatch: ApMatchResult? = null
                val roomName = outcome.primaryClass?.roomName.orEmpty()
                if (outcome.status == "signed_in" || outcome.status == "already_signed_in") {
                    if (roomName.isNotEmpty()) {
                        RoomApManager.reportVerifiedRoomAp(roomName, wifi, apCacheFile)
                    }
                } else if (outcome.status == "failed" && !outcome.needsPin && roomName.isNotEmpty()) {
                    apMatch = RoomApManager.checkRoomApMatch(roomName, wifi, apCacheFile)
                }

                safeUi {
                    if (reqId == activeReqId) renderTodayOutcome(outcome, user, wifi, apMatch)
                }
            } catch (auth: AuthError) {
                if (reqId != activeReqId) return@execute
                currentSession = null
                safeUi { showLoginScreen(prefillUser = user, errorMessage = auth.message ?: "CAS login rejected.") }
            } catch (exc: Exception) {
                if (reqId != activeReqId) return@execute
                currentSession = null
                safeUi {
                    renderErrorCard("Connection Error", exc.message ?: "Could not reach XMUM portal.", showWifiButton = true)
                }
            }
        }
    }

    private fun loadScheduleTab(dayKey: String) {
        if (dayKey == "today" && lastTodayOutcome != null) {
            val user = credStore.load()?.first.orEmpty()
            renderTodayOutcome(lastTodayOutcome!!, user, RoomApManager.readCurrentWifiInfo(this), null)
            return
        }
        val creds = credStore.load() ?: run {
            showLoginScreen()
            return
        }
        val delta = when (dayKey) {
            "yesterday" -> -1L
            "tomorrow" -> 1L
            else -> 0L
        }
        val dateIso = AttendanceClient.getMytDateIso(delta)
        val cached = scheduleCache[dateIso]
        if (cached != null) {
            renderScheduleOnly(dayKey, dateIso, creds.first, cached)
            return
        }
        val reqId = ++activeReqId
        showLoading("Loading ${dayKey.replaceFirstChar { it.uppercase() }}'s classes...", dateIso)
        executor.execute {
            try {
                val res = AttendanceClient.runAttendanceCheckin(
                    username = creds.first,
                    password = creds.second,
                    statusOnly = true,
                    dateIso = dateIso,
                    existingSession = currentSession,
                    existingSemester = currentSemester
                )
                if (reqId != activeReqId) return@execute
                currentSession = res.session
                currentSemester = res.semesterId
                scheduleCache[dateIso] = res.classes
                safeUi {
                    if (reqId == activeReqId) renderScheduleOnly(dayKey, dateIso, creds.first, res.classes)
                }
            } catch (auth: AuthError) {
                safeUi { showLoginScreen(prefillUser = creds.first, errorMessage = auth.message ?: "CAS login failed.") }
            } catch (exc: Exception) {
                safeUi { renderErrorCard("Schedule Error", exc.message ?: "Could not load schedule.", showWifiButton = true) }
            }
        }
    }

    private fun renderScheduleOnly(dayKey: String, dateIso: String, user: String, classes: List<ClassSession>) {
        cardContainer.removeAllViews()
        renderDayTabs(dayKey)
        cardContainer.addView(TextView(this).apply {
            text = "${dayKey.replaceFirstChar { it.uppercase() }}'s Schedule"
            setTextColor(cText)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 16f)
            setTypeface(null, Typeface.BOLD)
        })
        cardContainer.addView(TextView(this).apply {
            text = "$dateIso · $user"
            setTextColor(cMuted)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            setPadding(0, dp(2), 0, dp(10))
        })
        renderClassesList(classes, dayKey)
        renderFooter()
    }

    private fun renderTodayOutcome(
        outcome: CheckinOutcome,
        user: String,
        wifi: WifiSnapshot,
        apMatch: ApMatchResult?
    ) {
        cardContainer.removeAllViews()
        renderDayTabs("today")

        when (outcome.status) {
            "signed_in", "already_signed_in" -> {
                val cls = outcome.primaryClass
                val banner = LinearLayout(this).apply {
                    orientation = LinearLayout.VERTICAL
                    background = roundedBg(cSuccessBg, 10, Color.parseColor("#BFE3CE"), 1)
                    setPadding(dp(12), dp(10), dp(12), dp(10))
                    layoutParams = LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.MATCH_PARENT,
                        ViewGroup.LayoutParams.WRAP_CONTENT
                    ).apply { bottomMargin = dp(12) }
                }
                banner.addView(TextView(this).apply {
                    text = if (outcome.status == "signed_in") "Attendance Confirmed!" else "Already Signed In"
                    setTextColor(cSuccessFg)
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
                    setTypeface(null, Typeface.BOLD)
                })
                if (cls != null) {
                    banner.addView(TextView(this).apply {
                        text = "${cls.title} · Room ${cls.roomName.ifBlank { "Campus" }}"
                        setTextColor(cMuted)
                        setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
                    })
                }
                cardContainer.addView(banner)
            }
            "failed" -> {
                val room = outcome.primaryClass?.roomName.orEmpty().ifBlank { "Classroom" }
                val detail = when {
                    outcome.needsPin -> outcome.message
                    apMatch?.status == "different_ap" ->
                        "${outcome.message}\n\nConnected to a different AP (${apMatch.bssid}) instead of $room — toggle Wi-Fi off/on once seated."
                    apMatch?.status == "off_campus" ->
                        "Not connected to Student / Student-5G Wi-Fi (currently on ${wifi.ssid})."
                    else -> outcome.message
                }
                val banner = LinearLayout(this).apply {
                    orientation = LinearLayout.VERTICAL
                    background = roundedBg(cDangerBg, 10, Color.parseColor("#F5B5B5"), 1)
                    setPadding(dp(12), dp(10), dp(12), dp(10))
                    layoutParams = LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.MATCH_PARENT,
                        ViewGroup.LayoutParams.WRAP_CONTENT
                    ).apply { bottomMargin = dp(12) }
                }
                banner.addView(TextView(this).apply {
                    text = if (outcome.needsPin) "Attendance PIN Required" else "Sign-In Failed"
                    setTextColor(cDangerFg)
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
                    setTypeface(null, Typeface.BOLD)
                })
                banner.addView(TextView(this).apply {
                    text = detail
                    setTextColor(cText)
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
                    setPadding(0, dp(4), 0, dp(8))
                })
                if (outcome.needsPin) {
                    banner.addView(makeButton("Enter PIN", primary = true) {
                        showPinDialog(outcome.primaryClass?.title ?: "Class")
                    })
                } else {
                    banner.addView(makeButton("Open Wi-Fi Settings", primary = false) {
                        openWifiSettings()
                    })
                }
                cardContainer.addView(banner)
            }
            else -> {
                cardContainer.addView(TextView(this).apply {
                    text = "No Open Attendance Right Now"
                    setTextColor(cText)
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 16f)
                    setTypeface(null, Typeface.BOLD)
                })
            }
        }

        cardContainer.addView(TextView(this).apply {
            text = "Today's schedule (${outcome.dateIso}) · $user"
            setTextColor(cMuted)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            setPadding(0, dp(2), 0, dp(8))
        })
        renderClassesList(outcome.classes, "today")
        renderFooter()
    }

    private fun renderErrorCard(headline: String, message: String, showWifiButton: Boolean) {
        cardContainer.removeAllViews()
        renderDayTabs("today")
        cardContainer.addView(TextView(this).apply {
            text = headline
            setTextColor(cDangerFg)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 16f)
            setTypeface(null, Typeface.BOLD)
        })
        cardContainer.addView(TextView(this).apply {
            text = message
            setTextColor(cMuted)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            setPadding(0, dp(6), 0, dp(12))
        })
        if (showWifiButton) {
            cardContainer.addView(makeButton("Open Wi-Fi Settings", primary = false) { openWifiSettings() })
        }
        renderFooter()
    }

    private fun renderClassesList(classes: List<ClassSession>, dayKey: String) {
        if (classes.isEmpty()) {
            cardContainer.addView(TextView(this).apply {
                text = "No classes scheduled for this day."
                setTextColor(cMuted)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
                setPadding(0, dp(12), 0, dp(12))
            })
            return
        }
        for (cls in classes) {
            val row = LinearLayout(this).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
                background = roundedBg(cSurfaceAlt, 9, cBorder, 1)
                setPadding(dp(12), dp(10), dp(12), dp(10))
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT
                ).apply { bottomMargin = dp(8) }
            }
            val left = LinearLayout(this).apply {
                orientation = LinearLayout.VERTICAL
                layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f).apply {
                    marginEnd = dp(8)
                }
            }
            left.addView(TextView(this).apply {
                text = cls.title
                setTextColor(cText)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
                setTypeface(null, Typeface.BOLD)
            })
            val room = cls.roomName.ifBlank { "Campus" }
            val timeRange = "${cls.startClassTime.ifBlank { "--:--" }}–${cls.endClassTime.ifBlank { "--:--" }}"
            left.addView(TextView(this).apply {
                text = "$timeRange · $room"
                setTextColor(cMuted)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
            })
            row.addView(left)

            if (dayKey == "today" && cls.isOpenForStudent) {
                row.addView(makeButton("Check In", primary = true) { runCheckinFlow() }.apply {
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
                    setPadding(dp(12), dp(6), dp(12), dp(6))
                    minHeight = dp(32)
                })
            } else {
                val (badgeTxt, bBg, bFg) = when {
                    cls.isSignedIn -> Triple("Signed In", cSuccessBg, cSuccessFg)
                    cls.isOpenForStudent -> Triple("OPEN", cWarnBg, cWarnFg)
                    cls.statusCode == "2" -> Triple("N/A", cNeutralBg, cNeutralFg)
                    dayKey == "tomorrow" -> Triple("Upcoming", cNeutralBg, cNeutralFg)
                    dayKey == "yesterday" -> Triple("Past", cNeutralBg, cNeutralFg)
                    else -> Triple("Not Open", cNeutralBg, cNeutralFg)
                }
                row.addView(makePill(badgeTxt, bBg, bFg))
            }
            cardContainer.addView(row)
        }
    }

    private fun showPinDialog(courseLabel: String) {
        val input = EditText(this).apply {
            hint = "Enter lecturer PIN"
            inputType = InputType.TYPE_CLASS_TEXT
        }
        val wrap = FrameLayout(this).apply {
            setPadding(dp(20), dp(10), dp(20), 0)
            addView(input)
        }
        AlertDialog.Builder(this)
            .setTitle("Attendance PIN")
            .setMessage("Enter attendance code for $courseLabel:")
            .setView(wrap)
            .setPositiveButton("Sign In") { _, _ ->
                val pin = input.text.toString().trim()
                if (pin.isNotEmpty()) runCheckinFlow(pinCode = pin)
            }
            .setNegativeButton("Cancel", null)
            .show()
    }

    private fun openWifiSettings() {
        val intent = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            Intent(Settings.Panel.ACTION_WIFI)
        } else {
            Intent(Settings.ACTION_WIFI_SETTINGS)
        }
        try {
            startActivity(intent)
        } catch (_: Exception) {
            startActivity(Intent(Settings.ACTION_WIFI_SETTINGS))
        }
    }
}
