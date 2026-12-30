package com.xmum.attendance

import android.Manifest
import android.animation.ObjectAnimator
import android.appwidget.AppWidgetManager
import android.content.ComponentName
import android.content.Intent
import android.content.pm.PackageManager
import android.content.res.ColorStateList
import android.graphics.Color
import android.graphics.Typeface
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import android.text.InputType
import android.text.TextUtils
import android.util.TypedValue
import android.view.Gravity
import android.view.HapticFeedbackConstants
import android.view.View
import android.view.ViewGroup
import android.view.inputmethod.EditorInfo
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.ScrollView
import android.widget.TextView
import androidx.activity.OnBackPressedCallback
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.core.app.ActivityCompat
import androidx.core.content.ContextCompat
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import java.io.File
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.Executors
import java.util.concurrent.RejectedExecutionException

class MainActivity : AppCompatActivity() {

    companion object {
        const val EXTRA_AUTO_CHECKIN = "com.xmum.attendance.AUTO_CHECKIN"
        private const val REQ_LOCATION = 401
        private const val STATE_DAY_KEY = "state_day_key"
        private const val STATE_DAY_OFFSET = "state_day_offset"
        private const val STATE_IS_LOGIN = "state_is_login"
        private const val STATE_LOGIN_CAN_BACK = "state_login_can_back"
    }

    private val executor = Executors.newCachedThreadPool()
    private lateinit var palette: ThemePalette
    private lateinit var ui: UiFactory
    private lateinit var updateBannerController: UpdateBannerController
    private lateinit var credStore: CredentialStore
    private lateinit var apCacheFile: File
    private lateinit var installStateFile: File

    private lateinit var headerMeta: TextView
    private lateinit var wifiChipWrap: LinearLayout
    private lateinit var wifiDotView: View
    private lateinit var wifiChipText: TextView
    private lateinit var updateBannerSlot: LinearLayout
    private lateinit var segContainer: FrameLayout
    private lateinit var segThumb: View
    private val segTabs = ArrayList<TextView>()
    private var segThumbAnimator: ObjectAnimator? = null
    private var wifiDotPulseAnimator: ObjectAnimator? = null
    private var lastNavTabIdx: Int = 1
    private var lastNavDayOffset: Long = 0L
    private var pendingNavDir: Int = 0
    private lateinit var mainScroll: ScrollView
    private lateinit var cardShell: LinearLayout
    private lateinit var cardContainer: LinearLayout
    private lateinit var footerContainer: LinearLayout
    private lateinit var widgetPromptSlot: LinearLayout

    @Volatile private var activeReqId = 0
    @Volatile private var sessionEpoch = 0
    private var currentSession: PortalSession? = null
    private var currentSemester: String? = null
    private var activeDayKey = "today"
    private var activeDayOffset = 0L
    private var lastKnownTodayIso: String = ""
    private val scheduleCache = ConcurrentHashMap<String, List<ClassSession>>()
    private var statsCache: AttendanceSummary? = null
    private var calendarCache: AcademicCalendar? = null
    private var prewarmRunning = false
    private var lastTodayOutcome: CheckinOutcome? = null
    private var lastTodayApMatch: ApMatchResult? = null
    @Volatile private var lastTodayFetchedMs: Long = 0L
    private var lastWifiSnapshot: WifiSnapshot = WifiSnapshot()
    private var activeDialog: AlertDialog? = null
    private var reducedMotion = false
    private var checkinInFlight = false
    private var tabRequestInFlight = false
    private var showingError = false
    private var isLoginScreen = false
    private var loginCanGoBack = false
    private var loginPrevUser: String = ""
    private var loginPrevDayKey: String = "today"
    private var loginPrevDayOffset: Long = 0L
    private lateinit var backCallback: OnBackPressedCallback

    private val scheduleActions = ScheduleCardRenderer.Actions(
        onStepOffset = { nextOffset -> loadScheduleOffset(nextOffset) },
        onCheckinClass = { settingId -> runCheckinFlow(targetSettingId = settingId) },
        onPromptPin = { courseLabel, settingId -> showPinDialog(courseLabel, settingId) },
        onOpenWifiSettings = { openWifiSettings() },
    )

    private fun performOutcomeHaptic(success: Boolean) {
        val code = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            if (success) HapticFeedbackConstants.CONFIRM else HapticFeedbackConstants.REJECT
        } else {
            if (success) HapticFeedbackConstants.KEYBOARD_TAP else HapticFeedbackConstants.LONG_PRESS
        }
        window.decorView.performHapticFeedback(code)
    }

    private fun currentVersionName(): String {
        return try {
            packageManager.getPackageInfo(packageName, 0).versionName ?: BuildConfig.VERSION_NAME
        } catch (_: Exception) {
            BuildConfig.VERSION_NAME
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        palette = ThemePalette.fromResources(resources)
        reducedMotion = UiFactory.readReducedMotion(this)
        ui = UiFactory(this, palette) { reducedMotion }
        window.statusBarColor = palette.bg
        window.navigationBarColor = if (!palette.isDarkMode && Build.VERSION.SDK_INT < Build.VERSION_CODES.O_MR1) {
            Color.BLACK
        } else {
            palette.bg
        }
        WindowInsetsControllerCompat(window, window.decorView).apply {
            isAppearanceLightStatusBars = !palette.isDarkMode
            isAppearanceLightNavigationBars = !palette.isDarkMode && Build.VERSION.SDK_INT >= Build.VERSION_CODES.O_MR1
        }

        credStore = CredentialStore(this)
        apCacheFile = File(filesDir, "room_aps.json")
        installStateFile = File(filesDir, "install.json")

        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setBackgroundColor(palette.bg)
            layoutParams = ViewGroup.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT
            )
        }
        ViewCompat.setOnApplyWindowInsetsListener(root) { v, insets ->
            val bars = insets.getInsets(
                WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.displayCutout()
            )
            val ime = insets.getInsets(WindowInsetsCompat.Type.ime())
            v.setPadding(bars.left, bars.top, bars.right, maxOf(bars.bottom, ime.bottom))
            insets
        }

        val header = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setBackgroundColor(palette.bg)
            setPadding(ui.dp(16), ui.dp(14), ui.dp(16), ui.dp(10))
        }
        val logoWrap = FrameLayout(this).apply {
            background = ui.roundedBg(palette.surface, 12, palette.border, 1)
            setPadding(ui.dp(4), ui.dp(4), ui.dp(4), ui.dp(4))
            layoutParams = LinearLayout.LayoutParams(ui.dp(42), ui.dp(42)).apply { marginEnd = ui.dp(10) }
        }
        val logo = ImageView(this).apply {
            setImageResource(R.drawable.ic_xmum_logo)
            layoutParams = FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT
            )
        }
        logoWrap.addView(logo)

        val titleStack = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f).apply {
                marginEnd = ui.dp(8)
            }
        }
        val titleView = TextView(this).apply {
            text = "XMUM Attendance"
            setTextColor(palette.text)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 17.5f)
            setTypeface(Typeface.DEFAULT_BOLD)
            letterSpacing = -0.025f
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
        }
        headerMeta = TextView(this).apply {
            text = "v${currentVersionName()}"
            fontFeatureSettings = "tnum"
            setTextColor(palette.subtle)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
        }
        titleStack.addView(titleView)
        titleStack.addView(headerMeta)

        wifiChipWrap = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            background = ui.roundedBg(palette.surface, 999, palette.border, 1)
            setPadding(ui.dp(10), ui.dp(6), ui.dp(11), ui.dp(6))
        }
        wifiDotView = View(this).apply {
            background = ui.roundedBg(palette.subtle, 999)
            layoutParams = LinearLayout.LayoutParams(ui.dp(7), ui.dp(7)).apply { marginEnd = ui.dp(6) }
        }
        wifiChipText = TextView(this).apply {
            text = "Wi-Fi"
            setTextColor(palette.muted)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            setTypeface(null, Typeface.BOLD)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
            maxWidth = ui.dp(132)
        }
        wifiChipWrap.addView(wifiDotView)
        wifiChipWrap.addView(wifiChipText)

        header.addView(logoWrap)
        header.addView(titleStack)
        header.addView(wifiChipWrap)
        root.addView(header)

        mainScroll = ScrollView(this).apply {
            isFillViewport = true
            overScrollMode = View.OVER_SCROLL_ALWAYS
            layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f)
        }
        val body = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(ui.dp(16), ui.dp(4), ui.dp(16), ui.dp(20))
        }

        updateBannerSlot = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            visibility = View.GONE
        }
        body.addView(updateBannerSlot)

        cardShell = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            background = ui.roundedBg(palette.surface, 24, palette.border, 1)
            elevation = if (palette.isDarkMode) 0f else ui.dp(2).toFloat()
            setPadding(ui.dp(14), ui.dp(14), ui.dp(14), ui.dp(16))
        }

        segContainer = buildAppleSegmentedControl()
        cardShell.addView(segContainer)

        cardContainer = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
        }
        cardShell.addView(cardContainer)
        body.addView(cardShell)

        footerContainer = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT
            ).apply { topMargin = ui.dp(14) }
        }
        body.addView(footerContainer)

        widgetPromptSlot = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            visibility = View.GONE
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT
            ).apply { topMargin = ui.dp(12) }
        }
        body.addView(widgetPromptSlot)

        mainScroll.addView(body)
        root.addView(mainScroll)
        setContentView(root)
        ViewCompat.requestApplyInsets(root)

        backCallback = object : OnBackPressedCallback(false) {
            override fun handleOnBackPressed() {
                if (isLoginScreen && loginCanGoBack) {
                    restoreFromLoginScreen()
                }
            }
        }
        onBackPressedDispatcher.addCallback(this, backCallback)

        updateBannerController = UpdateBannerController(
            activity = this,
            slot = updateBannerSlot,
            ui = ui,
            currentVersion = { currentVersionName() },
            isSafeToPromptInstall = { isSafeToPromptInstall() },
            runBg = { block -> runBg(block) },
            safeUi = { block -> safeUi(block) },
        )

        refreshWifiChipAsync()

        val ver = currentVersionName()
        runBg {
            RoomApManager.sendActiveHeartbeat(installStateFile, ver)
        }
        runBg {
            val upd = UpdateChecker.checkForUpdate(ver)
            if (upd != null) {
                val pref = getSharedPreferences("xmum_att_ui", MODE_PRIVATE)
                val failedVer = pref.getString("auto_upd_failed_ver", "")
                val failedAt = pref.getLong("auto_upd_failed_ts", 0L)
                val autoStart = upd.isDirectApk && UpdateChecker.shouldAutoDownload(failedVer, failedAt, upd.version)
                safeUi { updateBannerController.show(upd, autoStart = autoStart) }
            }
        }

        requestWifiLocationIfNeeded()
        val fromHistory = ((intent?.flags ?: 0) and Intent.FLAG_ACTIVITY_LAUNCHED_FROM_HISTORY) != 0
        val autoFromWidget = !fromHistory && intent?.getBooleanExtra(EXTRA_AUTO_CHECKIN, false) == true
        if (autoFromWidget) {
            intent?.removeExtra(EXTRA_AUTO_CHECKIN)
        }
        if (autoFromWidget && credStore.activeUsername().isNotEmpty()) {
            runCheckinFlow()
            refreshWidgetPrompt()
        } else if (savedInstanceState != null) {
            val savedKey = savedInstanceState.getString(STATE_DAY_KEY, "today") ?: "today"
            val savedOffset = savedInstanceState.getLong(STATE_DAY_OFFSET, 0L)
            val wasLogin = savedInstanceState.getBoolean(STATE_IS_LOGIN, false)
            val hadBack = savedInstanceState.getBoolean(STATE_LOGIN_CAN_BACK, false)
            if (wasLogin) {
                activeDayKey = savedKey
                activeDayOffset = savedOffset
                showLoginScreen(allowBack = hadBack, chooserMode = credStore.listAccounts().isNotEmpty())
            } else {
                val active = credStore.activeUsername()
                if (active.isNotEmpty()) {
                    headerMeta.text = "v${currentVersionName()} · $active"
                    when {
                        savedKey == "stats" -> loadStatsTab(forceRefresh = false)
                        savedOffset != 0L -> loadScheduleOffset(savedOffset)
                        else -> runCheckinFlow()
                    }
                    refreshWidgetPrompt()
                } else {
                    startInitialFlow(autoFromWidget = false)
                }
            }
        } else {
            startInitialFlow(autoFromWidget = autoFromWidget)
        }
    }

    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        outState.putString(STATE_DAY_KEY, if (isLoginScreen && loginCanGoBack) loginPrevDayKey else activeDayKey)
        outState.putLong(STATE_DAY_OFFSET, if (isLoginScreen && loginCanGoBack) loginPrevDayOffset else activeDayOffset)
        outState.putBoolean(STATE_IS_LOGIN, isLoginScreen)
        outState.putBoolean(STATE_LOGIN_CAN_BACK, loginCanGoBack)
    }

    private fun buildAppleSegmentedControl(): FrameLayout {
        val platter = FrameLayout(this).apply {
            background = ui.roundedBg(palette.platter, 24)
            setPadding(ui.dp(4), ui.dp(4), ui.dp(4), ui.dp(4))
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ui.dp(48)
            ).apply { bottomMargin = ui.dp(14) }
        }

        segThumb = View(this).apply {
            background = ui.roundedBg(palette.thumbBg, 20, palette.thumbBorder, 1)
            elevation = ui.dp(1).toFloat()
            layoutParams = FrameLayout.LayoutParams(0, ViewGroup.LayoutParams.MATCH_PARENT, Gravity.TOP or Gravity.START)
        }
        platter.addView(segThumb)

        val row = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            elevation = ui.dp(2).toFloat()
            outlineProvider = null
            layoutParams = FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT
            )
        }

        val items = listOf("yesterday" to "Yesterday", "today" to "Today", "tomorrow" to "Tomorrow", "stats" to "Stats")
        segTabs.clear()
        items.forEach { (key, label) ->
            val tab = TextView(this).apply {
                text = label
                contentDescription = "$label tab"
                isSelected = key == activeDayKey
                gravity = Gravity.CENTER
                maxLines = 1
                ellipsize = TextUtils.TruncateAt.END
                includeFontPadding = false
                setPadding(ui.dp(2), 0, ui.dp(2), 0)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f)
                setTextColor(if (key == activeDayKey) palette.text else palette.muted)
                setTypeface(null, if (key == activeDayKey) Typeface.BOLD else Typeface.NORMAL)
                layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.MATCH_PARENT, 1f)
                ui.attachApplePressScale(this)
                setOnClickListener {
                    if (key == "stats") {
                        loadStatsTab(forceRefresh = false)
                    } else {
                        val off = when (key) {
                            "yesterday" -> -1L
                            "tomorrow" -> 1L
                            else -> 0L
                        }
                        loadScheduleOffset(off)
                    }
                }
            }
            segTabs.add(tab)
            row.addView(tab)
        }
        platter.addView(row)
        platter.addOnLayoutChangeListener { _, left, _, right, _, oldLeft, _, oldRight, _ ->
            val w = right - left
            if (w > 0 && w != (oldRight - oldLeft)) {
                platter.post { updateSegmentedSelection(activeDayKey, animate = false) }
            }
        }
        platter.post { updateSegmentedSelection(activeDayKey, animate = false) }
        return platter
    }

    private fun syncBackHandler() {
        if (::backCallback.isInitialized) {
            backCallback.isEnabled = isLoginScreen && loginCanGoBack
        }
    }

    private fun updateSegmentedSelection(key: String, animate: Boolean) {
        activeDayKey = key
        val keys = listOf("yesterday", "today", "tomorrow", "stats")
        val targetIdx = keys.indexOf(key)
        segTabs.forEachIndexed { i, tv ->
            val selected = targetIdx >= 0 && i == targetIdx
            tv.isSelected = selected
            tv.setTextColor(if (selected) palette.text else palette.muted)
            tv.setTypeface(null, if (selected) Typeface.BOLD else Typeface.NORMAL)
        }
        val innerW = (segContainer.width - segContainer.paddingLeft - segContainer.paddingRight).coerceAtLeast(0)
        if (innerW <= 0) {
            segContainer.post {
                val postW = (segContainer.width - segContainer.paddingLeft - segContainer.paddingRight).coerceAtLeast(0)
                if (postW > 0) updateSegmentedSelection(activeDayKey, animate = false)
            }
            return
        }
        val tabW = innerW / 4
        val lp = segThumb.layoutParams
        if (lp.width != tabW || segThumb.width != tabW) {
            lp.width = tabW
            segThumb.layoutParams = lp
        }
        segThumbAnimator?.cancel()
        segThumbAnimator = null
        segThumb.animate().cancel()
        if (targetIdx < 0) {
            if (!animate || reducedMotion) {
                segThumb.alpha = 0f
            } else {
                segThumb.animate().alpha(0f).setDuration(160L).setInterpolator(ui.appleEaseOut).start()
            }
            return
        }
        val prevIdx = lastNavTabIdx
        if (targetIdx >= 0) {
            if (targetIdx != prevIdx) pendingNavDir = if (targetIdx > prevIdx) 1 else -1
            lastNavTabIdx = targetIdx
        }
        val isRtl = segContainer.layoutDirection == View.LAYOUT_DIRECTION_RTL
        val targetX = if (isRtl) -(tabW * targetIdx).toFloat() else (tabW * targetIdx).toFloat()
        if (!animate || reducedMotion) {
            segThumb.alpha = 1f
            segThumb.translationX = targetX
        } else {
            segThumb.animate().alpha(1f).setDuration(160L).setInterpolator(ui.appleEaseOut).start()
            segThumbAnimator = ObjectAnimator.ofFloat(segThumb, View.TRANSLATION_X, segThumb.translationX, targetX).apply {
                duration = 280L
                interpolator = ui.appleExpoOut
                start()
            }
        }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        dismissActiveDialog()
        val fromHistory = (intent.flags and Intent.FLAG_ACTIVITY_LAUNCHED_FROM_HISTORY) != 0
        val autoCheckin = !fromHistory && intent.getBooleanExtra(EXTRA_AUTO_CHECKIN, false)
        if (autoCheckin) {
            intent.removeExtra(EXTRA_AUTO_CHECKIN)
            if (credStore.activeUsername().isNotEmpty()) {
                runCheckinFlow()
            }
        }
    }

    override fun onResume() {
        super.onResume()
        reducedMotion = UiFactory.readReducedMotion(this)
        refreshWifiChipAsync()
        updateBannerController.onResume()
        refreshWidgetPrompt()
    }

    override fun onRequestPermissionsResult(
        requestCode: Int,
        permissions: Array<out String>,
        grantResults: IntArray
    ) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        if (requestCode == REQ_LOCATION) {
            refreshWifiChipAsync()
        }
    }

    override fun onPause() {
        super.onPause()
        wifiDotPulseAnimator?.cancel()
        wifiDotPulseAnimator = null
    }

    override fun onDestroy() {
        wifiDotPulseAnimator?.cancel()
        wifiDotPulseAnimator = null
        dismissActiveDialog()
        if (::updateBannerController.isInitialized) {
            updateBannerController.clearPendingRefs()
        }
        super.onDestroy()
        executor.shutdownNow()
    }

    private fun runBg(block: () -> Unit) {
        if (executor.isShutdown || isFinishing || isDestroyed) return
        try {
            executor.execute(block)
        } catch (_: RejectedExecutionException) {
        }
    }

    private fun dismissActiveDialog() {
        try {
            activeDialog?.dismiss()
        } catch (_: Exception) {
        }
        activeDialog = null
    }

    private fun showTrackedDialog(dialog: AlertDialog) {
        dismissActiveDialog()
        activeDialog = dialog
        dialog.setOnDismissListener {
            if (activeDialog === dialog) activeDialog = null
        }
        if (!isFinishing && !isDestroyed) {
            dialog.show()
        }
    }

    private fun applyWifiChip(wifi: WifiSnapshot) {
        lastWifiSnapshot = wifi
        val ssid = wifi.ssid.trim()
        val onCampus = RoomApManager.isCampusSsid(ssid)
        when {
            onCampus -> {
                wifiDotView.background = ui.roundedBg(palette.dotOnline, 999)
                wifiChipText.text = ssid
                wifiChipText.setTextColor(palette.accentText)
                wifiChipWrap.background = ui.roundedBg(palette.surface, 999, palette.successBorder, 1)
                if (!reducedMotion && wifiDotPulseAnimator == null) {
                    wifiDotPulseAnimator = ObjectAnimator.ofFloat(wifiDotView, View.ALPHA, 1f, 0.42f, 1f).apply {
                        duration = 2400L
                        repeatCount = ObjectAnimator.INFINITE
                        interpolator = ui.appleEaseOut
                        start()
                    }
                }
            }
            ssid.isNotEmpty() -> {
                wifiDotPulseAnimator?.cancel()
                wifiDotPulseAnimator = null
                wifiDotView.alpha = 1f
                wifiDotView.background = ui.roundedBg(palette.warnFg, 999)
                wifiChipText.text = if (ssid.length > 14) "${ssid.take(13)}…" else ssid
                wifiChipText.setTextColor(palette.muted)
                wifiChipWrap.background = ui.roundedBg(palette.surface, 999, palette.border, 1)
            }
            wifi.redacted || wifi.signalPct != null || wifi.band.isNotEmpty() -> {
                wifiDotPulseAnimator?.cancel()
                wifiDotPulseAnimator = null
                wifiDotView.alpha = 1f
                wifiDotView.background = ui.roundedBg(palette.infoFg, 999)
                wifiChipText.text = "Wi-Fi"
                wifiChipText.setTextColor(palette.muted)
                wifiChipWrap.background = ui.roundedBg(palette.surface, 999, palette.border, 1)
            }
            else -> {
                wifiDotPulseAnimator?.cancel()
                wifiDotPulseAnimator = null
                wifiDotView.alpha = 1f
                wifiDotView.background = ui.roundedBg(palette.subtle, 999)
                wifiChipText.text = "No Wi-Fi"
                wifiChipText.setTextColor(palette.muted)
                wifiChipWrap.background = ui.roundedBg(palette.surface, 999, palette.border, 1)
            }
        }
    }

    private fun refreshWifiChipAsync() {
        runBg {
            val wifi = RoomApManager.readCurrentWifiInfo(this)
            safeUi { applyWifiChip(wifi) }
        }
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
            if (!pref.getBoolean("asked_loc_v2", false)) {
                pref.edit().putBoolean("asked_loc_v2", true).apply()
                ActivityCompat.requestPermissions(
                    this,
                    arrayOf(
                        Manifest.permission.ACCESS_FINE_LOCATION,
                        Manifest.permission.ACCESS_COARSE_LOCATION
                    ),
                    REQ_LOCATION
                )
            }
        }
    }

    private fun isSafeToPromptInstall(): Boolean {
        if (checkinInFlight || isLoginScreen || isFinishing || isDestroyed) return false
        if (lastTodayOutcome?.needsPin == true) return false
        return true
    }

    private fun maybePromptStagedApk() {
        if (::updateBannerController.isInitialized) {
            updateBannerController.maybePromptStagedApk()
        }
    }

    private fun evictCacheIfDayChanged(todayIso: String) {
        if (lastKnownTodayIso.isNotEmpty() && lastKnownTodayIso != todayIso) {
            scheduleCache.clear()
            if (lastTodayOutcome?.dateIso != todayIso) {
                lastTodayOutcome = null
                lastTodayApMatch = null
                lastTodayFetchedMs = 0L
            }
        }
        lastKnownTodayIso = todayIso
    }

    private fun resetSessionCaches() {
        sessionEpoch++
        currentSession = null
        currentSemester = null
        scheduleCache.clear()
        statsCache = null
        calendarCache = null
        prewarmRunning = false
        lastTodayOutcome = null
        lastTodayApMatch = null
        lastTodayFetchedMs = 0L
    }

    private fun startInitialFlow(autoFromWidget: Boolean) {
        val accounts = credStore.listAccounts()
        if (accounts.size > 1 && !autoFromWidget) {
            showLoginScreen(allowBack = false, chooserMode = true)
            return
        }
        val active = credStore.activeUsername()
        if (active.isNotEmpty()) {
            headerMeta.text = "v${currentVersionName()} · $active"
            runCheckinFlow()
            refreshWidgetPrompt()
        } else {
            showLoginScreen(allowBack = false, chooserMode = false)
        }
    }

    private fun openPortalInBrowser() {
        try {
            startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(AttendanceClient.PORTAL_ATTENDANCE_URL)))
        } catch (_: Exception) {
        }
    }

    private fun renderFooter() {
        footerContainer.removeAllViews()
        val checkBtn = ui.makeButton("Check in", primary = true) { runCheckinFlow() }.apply {
            isEnabled = !checkinInFlight
            alpha = if (checkinInFlight) 0.55f else 1f
            setPadding(ui.dp(10), 0, ui.dp(10), 0)
            layoutParams = LinearLayout.LayoutParams(0, ui.dp(48), 1.2f).apply { marginEnd = ui.dp(8) }
        }
        val portalBtn = ui.makeButton("Portal", primary = false) { openPortalInBrowser() }.apply {
            setPadding(ui.dp(10), 0, ui.dp(10), 0)
            layoutParams = LinearLayout.LayoutParams(0, ui.dp(48), 0.9f).apply { marginEnd = ui.dp(8) }
        }
        val switchBtn = ui.makeButton("Account", primary = false) {
            showLoginScreen(allowBack = true, chooserMode = true)
        }.apply {
            setPadding(ui.dp(10), 0, ui.dp(10), 0)
            layoutParams = LinearLayout.LayoutParams(0, ui.dp(48), 0.95f)
        }
        footerContainer.addView(checkBtn)
        footerContainer.addView(portalBtn)
        footerContainer.addView(switchBtn)
    }

    private fun refreshWidgetPrompt() {
        if (!::widgetPromptSlot.isInitialized) return
        if (isLoginScreen || credStore.activeUsername().isEmpty()) {
            widgetPromptSlot.removeAllViews()
            widgetPromptSlot.visibility = View.GONE
            return
        }
        val pref = getSharedPreferences("xmum_att_ui", MODE_PRIVATE)
        if (pref.getBoolean("hide_widget_prompt", false)) {
            widgetPromptSlot.removeAllViews()
            widgetPromptSlot.visibility = View.GONE
            return
        }
        val awm = AppWidgetManager.getInstance(this)
        val provider = ComponentName(this, AttendanceWidgetProvider::class.java)
        val alreadyPinned = try {
            awm.getAppWidgetIds(provider).isNotEmpty()
        } catch (_: Exception) {
            false
        }
        val canPin = try {
            awm.isRequestPinAppWidgetSupported
        } catch (_: Exception) {
            false
        }
        if (alreadyPinned || !canPin) {
            widgetPromptSlot.removeAllViews()
            widgetPromptSlot.visibility = View.GONE
            return
        }
        if (widgetPromptSlot.visibility == View.VISIBLE && widgetPromptSlot.childCount > 0) {
            return
        }

        widgetPromptSlot.removeAllViews()
        val row = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            background = ui.roundedBg(palette.infoBg, 16, palette.infoBorder, 1)
            setPadding(ui.dp(14), ui.dp(10), ui.dp(12), ui.dp(10))
        }
        val copy = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f).apply {
                marginEnd = ui.dp(8)
            }
        }
        copy.addView(TextView(this).apply {
            text = "1-tap Home Screen check-in"
            setTextColor(palette.infoFg)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            setTypeface(null, Typeface.BOLD)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
        })
        copy.addView(TextView(this).apply {
            text = "Add the XMUM Attendance widget"
            setTextColor(palette.muted)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11.5f)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
        })
        val hideTv = TextView(this).apply {
            text = "Hide"
            gravity = Gravity.CENTER
            minHeight = ui.dp(44)
            setTextColor(palette.muted)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            setPadding(ui.dp(10), ui.dp(8), ui.dp(10), ui.dp(8))
            ui.attachApplePressScale(this)
            setOnClickListener {
                pref.edit().putBoolean("hide_widget_prompt", true).apply()
                widgetPromptSlot.removeAllViews()
                widgetPromptSlot.visibility = View.GONE
            }
        }
        val pinBtn = ui.makeButton("Add Widget", primary = true) {
            try {
                awm.requestPinAppWidget(provider, null, null)
            } catch (_: Exception) {
            }
        }.apply {
            setPadding(ui.dp(12), 0, ui.dp(12), 0)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f)
            layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ui.dp(40))
        }
        row.addView(copy)
        row.addView(hideTv)
        row.addView(pinBtn)
        widgetPromptSlot.addView(row)
        widgetPromptSlot.visibility = View.VISIBLE
    }

    private fun restoreFromLoginScreen() {
        val active = credStore.activeUsername()
        if (active.isEmpty() || (loginPrevUser.isNotEmpty() && active != loginPrevUser)) {
            if (active.isNotEmpty()) {
                runCheckinFlow()
                refreshWidgetPrompt()
            } else {
                showLoginScreen(allowBack = false, chooserMode = false)
            }
            return
        }
        isLoginScreen = false
        loginCanGoBack = false
        syncBackHandler()
        headerMeta.text = "v${currentVersionName()} · $active"
        segContainer.visibility = View.VISIBLE
        val todayIso = AttendanceClient.getMytDateIso(0L)
        evictCacheIfDayChanged(todayIso)
        when {
            loginPrevDayKey == "stats" -> {
                val cachedStats = statsCache
                if (cachedStats != null) {
                    updateSegmentedSelection("stats", animate = false)
                    renderStatsScreen(cachedStats)
                } else {
                    loadStatsTab(forceRefresh = false)
                }
            }
            loginPrevDayOffset == 0L -> {
                if (lastTodayOutcome?.dateIso == todayIso) {
                    activeDayOffset = 0L
                    updateSegmentedSelection("today", animate = false)
                    renderTodayOutcome(lastTodayOutcome!!, active, lastWifiSnapshot, lastTodayApMatch)
                    refreshWifiChipAsync()
                } else {
                    runCheckinFlow()
                }
            }
            else -> {
                val iso = AttendanceClient.getMytDateIso(loginPrevDayOffset)
                val cached = scheduleCache[iso]
                if (cached != null) {
                    activeDayOffset = loginPrevDayOffset
                    updateSegmentedSelection(dayKeyForOffset(loginPrevDayOffset), animate = false)
                    renderScheduleOnly(loginPrevDayOffset, iso, cached)
                } else {
                    loadScheduleOffset(loginPrevDayOffset)
                }
            }
        }
        refreshWidgetPrompt()
    }

    private fun showLoginScreen(
        prefillUser: String = "",
        errorMessage: String = "",
        allowBack: Boolean = false,
        chooserMode: Boolean = false
    ) {
        val cleanPrefill = prefillUser.trim().uppercase()
        val accounts = credStore.listAccounts()
        val activeAcct = credStore.activeUsername()
        if (allowBack && !isLoginScreen) {
            loginPrevUser = activeAcct
            loginPrevDayKey = activeDayKey
            loginPrevDayOffset = activeDayOffset
        }
        activeReqId++
        checkinInFlight = false
        tabRequestInFlight = false
        showingError = false
        isLoginScreen = true
        if (!allowBack) {
            loginCanGoBack = false
            loginPrevUser = ""
            activeDayOffset = 0L
            resetSessionCaches()
        } else {
            loginCanGoBack = activeAcct.isNotEmpty() && (loginPrevUser.isEmpty() || accounts.contains(loginPrevUser))
        }
        syncBackHandler()

        segContainer.visibility = View.GONE
        headerMeta.text = "v${currentVersionName()}"
        cardContainer.removeAllViews()
        footerContainer.removeAllViews()
        refreshWidgetPrompt()

        val useChooser = chooserMode && accounts.isNotEmpty() && cleanPrefill.isEmpty() && errorMessage.isEmpty()
        if (useChooser) {
            // Overlap acad.xmu.edu.my TLS handshake while user selects an account
            AttendanceClient.prewarmAcadAsync()
        }
        val loginReqId = activeReqId

        LoginAccountView.render(
            context = this,
            cardContainer = cardContainer,
            cardShell = cardShell,
            mainScroll = mainScroll,
            ui = ui,
            state = LoginAccountView.State(
                cleanPrefill = cleanPrefill,
                errorMessage = errorMessage,
                accounts = accounts,
                activeAcct = activeAcct,
                canGoBack = loginCanGoBack,
                useChooser = useChooser,
            ),
            callbacks = LoginAccountView.Callbacks(
                onBack = { restoreFromLoginScreen() },
                onSwitchAccount = { acct, onFailed ->
                    runBg {
                        val switched = credStore.switchTo(acct)
                        safeUi {
                            if (activeReqId != loginReqId) return@safeUi
                            if (switched != null) {
                                loginCanGoBack = false
                                loginPrevUser = ""
                                syncBackHandler()
                                resetSessionCaches()
                                headerMeta.text = "v${currentVersionName()} · ${switched.first}"
                                runCheckinFlow(preloadedCreds = switched)
                                refreshWidgetPrompt()
                            } else {
                                onFailed()
                            }
                        }
                    }
                },
                onDeleteAccount = { acct ->
                    val hadBack = loginCanGoBack
                    val prevU = loginPrevUser
                    credStore.removeAccount(acct)
                    val remaining = credStore.listAccounts()
                    if (remaining.isEmpty()) {
                        showLoginScreen(allowBack = false, chooserMode = false)
                    } else {
                        val keepBack = hadBack && prevU.isNotEmpty() && prevU != acct && remaining.contains(prevU)
                        showLoginScreen(allowBack = keepBack, chooserMode = true)
                    }
                },
                onSaveCredentials = { u, pass, onFailed ->
                    runBg {
                        val ok = credStore.save(u, pass)
                        safeUi {
                            if (activeReqId != loginReqId) return@safeUi
                            if (ok) {
                                loginCanGoBack = false
                                loginPrevUser = ""
                                syncBackHandler()
                                resetSessionCaches()
                                headerMeta.text = "v${currentVersionName()} · $u"
                                runCheckinFlow(preloadedCreds = Pair(u, pass))
                                refreshWidgetPrompt()
                            } else {
                                onFailed()
                            }
                        }
                    }
                },
                showTrackedDialog = { dialog -> showTrackedDialog(dialog) },
            ),
        )
    }

    private fun showLoading(headline: String, detail: String) {
        showingError = false
        segContainer.visibility = View.VISIBLE
        cardContainer.removeAllViews()
        val box = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER_HORIZONTAL
            setPadding(0, ui.dp(40), 0, ui.dp(40))
        }
        box.addView(ProgressBar(this).apply {
            indeterminateTintList = ColorStateList.valueOf(palette.accentText)
            layoutParams = LinearLayout.LayoutParams(ui.dp(36), ui.dp(36)).apply { bottomMargin = ui.dp(14) }
        })
        box.addView(TextView(this).apply {
            text = headline
            setTextColor(palette.text)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 16f)
            setTypeface(null, Typeface.BOLD)
            gravity = Gravity.CENTER
        })
        if (detail.isNotBlank()) {
            box.addView(TextView(this).apply {
                text = detail
                setTextColor(palette.muted)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
                gravity = Gravity.CENTER
                setPadding(0, ui.dp(4), 0, 0)
            })
        }
        cardContainer.addView(box)
        renderFooter()
    }

    private fun runCheckinFlow(
        pinCode: String = "",
        targetSettingId: String? = null,
        preloadedCreds: Pair<String, String>? = null,
    ) {
        val activeUser = preloadedCreds?.first ?: credStore.activeUsername()
        if (activeUser.isEmpty()) {
            showLoginScreen()
            return
        }
        headerMeta.text = "v${currentVersionName()} · $activeUser"
        val reqId = ++activeReqId
        val epoch = sessionEpoch
        checkinInFlight = true
        tabRequestInFlight = false
        showingError = false
        isLoginScreen = false
        loginCanGoBack = false
        syncBackHandler()
        activeDayOffset = 0L
        segContainer.visibility = View.VISIBLE
        updateSegmentedSelection("today", animate = true)
        showLoading(if (targetSettingId != null || pinCode.isNotEmpty()) "Checking in…" else "Checking attendance…", "")

        val sessSnapshot = currentSession
        val semSnapshot = currentSemester
        val todayIsoNow = AttendanceClient.getMytDateIso(0L)
        val freshPrefetched = if (
            (targetSettingId != null || pinCode.isNotEmpty()) &&
            sessSnapshot != null &&
            !semSnapshot.isNullOrBlank() &&
            lastTodayOutcome?.dateIso == todayIsoNow &&
            lastTodayFetchedMs > 0L &&
            (System.currentTimeMillis() - lastTodayFetchedMs) <= 5L * 60L * 1000L
        ) {
            lastTodayOutcome?.classes?.takeIf { list ->
                list.any { it.isOpenForStudent && (targetSettingId == null || it.settingId == targetSettingId) }
            }
        } else {
            null
        }
        runBg {
            val creds = preloadedCreds ?: credStore.load()
            if (creds == null) {
                safeUi {
                    if (reqId == activeReqId && epoch == sessionEpoch) {
                        checkinInFlight = false
                        showLoginScreen(prefillUser = activeUser, errorMessage = "Saved credentials could not be unlocked — re-enter password.")
                    }
                }
                return@runBg
            }
            val (user, pass) = creds
            var useSess = sessSnapshot
            var useSem = semSnapshot
            var diskOpenClass: ClassSession? = null
            if (useSess == null || useSem.isNullOrBlank()) {
                val cached = credStore.loadSessionCache(user, todayIso = todayIsoNow)
                if (cached != null) {
                    if (useSess == null && cached.session != null) useSess = cached.session
                    if (useSem.isNullOrBlank() && cached.semesterId.isNotBlank()) useSem = cached.semesterId
                    if (sessSnapshot == null && cached.openClass != null) diskOpenClass = cached.openClass
                }
            }
            val speculativeClasses = if (
                freshPrefetched == null &&
                targetSettingId == null &&
                pinCode.isEmpty() &&
                useSess != null &&
                diskOpenClass != null
            ) {
                listOf(diskOpenClass)
            } else {
                null
            }
            val wifi = RoomApManager.readCurrentWifiInfo(this)
            try {
                val outcome = AttendanceClient.runAttendanceCheckin(
                    username = user,
                    password = pass,
                    code = pinCode,
                    statusOnly = false,
                    existingSession = useSess,
                    existingSemester = useSem,
                    targetSettingId = targetSettingId,
                    prefetchedClasses = freshPrefetched ?: speculativeClasses,
                    verify = false,
                    speculativePrefetch = (freshPrefetched == null && speculativeClasses != null)
                )
                if (reqId != activeReqId || epoch != sessionEpoch) return@runBg

                var apMatch: ApMatchResult? = null
                val roomName = outcome.primaryClass?.roomName.orEmpty()
                val isClosedFail = outcome.status == "failed" && AttendanceClient.isClosedOrEndedError(outcome.message)
                if (outcome.status == "failed" && !outcome.needsPin && !isClosedFail && roomName.isNotEmpty()) {
                    apMatch = RoomApManager.checkRoomApMatch(roomName, wifi, apCacheFile)
                }
                if (reqId != activeReqId || epoch != sessionEpoch) return@runBg

                // Persist encrypted session + 3-min openClass cache + report verified AP off the critical UI path
                val cacheOpenCls = if (
                    outcome.status == "failed" &&
                    !isClosedFail &&
                    outcome.primaryClass?.isOpenForStudent == true &&
                    !outcome.primaryClass.settingId.isNullOrBlank()
                ) {
                    outcome.primaryClass
                } else {
                    null
                }
                val clearOpen = outcome.status == "signed_in" || outcome.status == "already_signed_in" || outcome.status == "none_open" || isClosedFail
                runBg {
                    credStore.saveSessionCache(
                        username = user,
                        session = outcome.session,
                        semesterId = outcome.semesterId,
                        openClass = cacheOpenCls,
                        clearOpenClass = clearOpen
                    )
                    if ((outcome.status == "signed_in" || outcome.status == "already_signed_in") && roomName.isNotEmpty()) {
                        RoomApManager.reportVerifiedRoomAp(roomName, wifi, apCacheFile)
                    }
                }

                safeUi {
                    if (reqId == activeReqId && epoch == sessionEpoch) {
                        evictCacheIfDayChanged(outcome.dateIso)
                        scheduleCache.remove(outcome.dateIso)
                        currentSession = outcome.session
                        currentSemester = outcome.semesterId
                        statsCache = null
                        lastTodayOutcome = outcome
                        lastTodayApMatch = apMatch
                        lastTodayFetchedMs = System.currentTimeMillis()
                        checkinInFlight = false
                        if (outcome.status == "signed_in" || outcome.status == "already_signed_in") {
                            performOutcomeHaptic(true)
                        } else if (outcome.status == "failed") {
                            performOutcomeHaptic(false)
                        }
                        renderTodayOutcome(outcome, user, wifi, apMatch)
                        if (outcome.needsVerify) {
                            verifySignedInAsync(user, outcome, wifi, reqId, epoch)
                        }
                        ensureCalendarLoadedAsync(outcome.session, outcome.semesterId, epoch)
                        maybePromptStagedApk()
                    }
                }
            } catch (auth: AuthError) {
                runBg { credStore.clearSessionCache(user) }
                safeUi {
                    if (reqId == activeReqId && epoch == sessionEpoch) {
                        currentSession = null
                        checkinInFlight = false
                        showLoginScreen(prefillUser = user, errorMessage = auth.message ?: "Login rejected.")
                    }
                }
            } catch (exc: Exception) {
                safeUi {
                    if (reqId == activeReqId && epoch == sessionEpoch) {
                        currentSession = null
                        checkinInFlight = false
                        renderErrorCard("Connection Error", exc.message ?: "Could not reach XMUM portal.", showWifiButton = true)
                        maybePromptStagedApk()
                    }
                }
            }
        }
    }

    private fun verifySignedInAsync(
        user: String,
        outcome: CheckinOutcome,
        wifi: WifiSnapshot,
        reqId: Int,
        epoch: Int
    ) {
        val sess = outcome.session ?: return
        val sem = outcome.semesterId
        val targetSid = outcome.primaryClass?.settingId
        if (sem.isBlank()) return
        runBg {
            val refreshed = try {
                AttendanceClient.fetchDailyClasses(sess, outcome.dateIso, sem)
            } catch (_: Exception) {
                return@runBg
            }
            if (refreshed.isEmpty() || reqId != activeReqId || epoch != sessionEpoch) return@runBg
            val stillUnsigned = targetSid != null && refreshed.any { it.settingId == targetSid && !it.isSignedIn }
            safeUi {
                if (reqId != activeReqId || epoch != sessionEpoch) return@safeUi
                lastTodayFetchedMs = System.currentTimeMillis()
                val reconciled = if (stillUnsigned) {
                    outcome.copy(status = "none_open", classes = refreshed, primaryClass = null, needsVerify = false)
                } else {
                    outcome.copy(classes = refreshed, needsVerify = false)
                }
                lastTodayOutcome = reconciled
                if (!isLoginScreen && !checkinInFlight && !tabRequestInFlight && !showingError && activeDayOffset == 0L) {
                    renderTodayOutcome(reconciled, user, wifi, lastTodayApMatch, animate = false)
                }
            }
        }
    }

    private fun dayKeyForOffset(offset: Long): String = when (offset) {
        -1L -> "yesterday"
        0L -> "today"
        1L -> "tomorrow"
        else -> "custom"
    }

    private fun indexSemesterClasses(semClasses: List<ClassSession>, cal: AcademicCalendar?) {
        if (semClasses.isEmpty()) return
        val todayIso = AttendanceClient.getMytDateIso(0L)
        evictCacheIfDayChanged(todayIso)
        val grouped = HashMap<String, MutableList<ClassSession>>()
        for (cls in semClasses) {
            val d = cls.arrangeDate.trim().take(10)
            if (d.length == 10 && d != todayIso) {
                grouped.getOrPut(d) { ArrayList() }.add(cls)
            }
        }
        for ((d, rows) in grouped) {
            rows.sortBy { it.startClassTime }
            scheduleCache[d] = rows
        }
        if (cal != null) {
            for (d in cal.weeksByDate.keys) {
                if (d != todayIso) scheduleCache.putIfAbsent(d, emptyList())
            }
        }
    }

    private fun ensureCalendarLoadedAsync(session: PortalSession?, semesterId: String?, epoch: Int = sessionEpoch) {
        if (session == null || semesterId.isNullOrBlank() || prewarmRunning || epoch != sessionEpoch || executor.isShutdown) return
        val needCal = calendarCache == null
        val needStats = statsCache == null
        if (!needCal && !needStats) return
        prewarmRunning = true
        runBg {
            val creds = if (needStats) credStore.load() else null
            val calFut = if (needCal && !executor.isShutdown) {
                try {
                    executor.submit<AcademicCalendar?> {
                        try {
                            AttendanceClient.fetchAcademicCalendar(session, semesterId)
                        } catch (_: Exception) {
                            null
                        }
                    }
                } catch (_: RejectedExecutionException) {
                    null
                }
            } else {
                null
            }
            val statsFut = if (needStats && creds != null && !executor.isShutdown) {
                try {
                    executor.submit<AttendanceSummary?> {
                        try {
                            AttendanceClient.fetchAttendanceSummary(
                                username = creds.first,
                                password = creds.second,
                                existingSession = session,
                                existingSemester = semesterId
                            )
                        } catch (_: Exception) {
                            null
                        }
                    }
                } catch (_: RejectedExecutionException) {
                    null
                }
            } else {
                null
            }
            val cal = try { calFut?.get() } catch (_: Exception) { null }
            val stats = try { statsFut?.get() } catch (_: Exception) { null }
            val wifiNow = if (cal != null && cal.weeksByDate.isNotEmpty()) RoomApManager.readCurrentWifiInfo(this) else null
            safeUi {
                if (epoch != sessionEpoch) return@safeUi
                prewarmRunning = false
                if (cal != null && cal.weeksByDate.isNotEmpty()) calendarCache = cal
                if (stats != null) {
                    statsCache = stats
                    indexSemesterClasses(stats.semesterClasses, cal ?: calendarCache)
                }
                if (cal != null && cal.weeksByDate.isNotEmpty()) {
                    if (isLoginScreen || checkinInFlight || tabRequestInFlight || showingError) return@safeUi
                    val todayIso = AttendanceClient.getMytDateIso(0L)
                    when {
                        activeDayKey == "stats" -> statsCache?.let { renderStatsScreen(it, animate = false) }
                        activeDayOffset == 0L && lastTodayOutcome?.dateIso == todayIso -> {
                            val u = credStore.activeUsername()
                            renderTodayOutcome(lastTodayOutcome!!, u, wifiNow ?: lastWifiSnapshot, lastTodayApMatch, animate = false)
                        }
                        activeDayOffset != 0L -> {
                            val iso = AttendanceClient.getMytDateIso(activeDayOffset)
                            val cached = scheduleCache[iso]
                            if (cached != null) renderScheduleOnly(activeDayOffset, iso, cached, animate = false)
                        }
                    }
                }
            }
        }
    }

    private fun loadScheduleOffset(rawOffset: Long) {
        val offset = rawOffset.coerceIn(-14L, 14L)
        val activeUser = credStore.activeUsername()
        if (activeUser.isEmpty()) {
            showLoginScreen()
            return
        }
        val reqId = ++activeReqId
        val epoch = sessionEpoch
        checkinInFlight = false
        tabRequestInFlight = false
        showingError = false
        if (offset != lastNavDayOffset) {
            pendingNavDir = if (offset > lastNavDayOffset) 1 else -1
            lastNavDayOffset = offset
        }
        activeDayOffset = offset
        val dayKey = dayKeyForOffset(offset)
        updateSegmentedSelection(dayKey, animate = true)

        val todayIso = AttendanceClient.getMytDateIso(0L)
        evictCacheIfDayChanged(todayIso)
        if (offset == 0L && lastTodayOutcome?.dateIso == todayIso) {
            renderTodayOutcome(lastTodayOutcome!!, activeUser, lastWifiSnapshot, lastTodayApMatch)
            refreshWifiChipAsync()
            return
        }
        val dateIso = AttendanceClient.getMytDateIso(offset)
        if (offset != 0L) {
            val cached = scheduleCache[dateIso]
            if (cached != null) {
                renderScheduleOnly(offset, dateIso, cached)
                return
            }
        }
        tabRequestInFlight = true
        showLoading("Loading…", AttendanceClient.formatCompactDate(dateIso))
        val sessSnapshot = currentSession
        val semSnapshot = currentSemester
        runBg {
            val creds = credStore.load()
            if (creds == null) {
                safeUi {
                    if (reqId == activeReqId && epoch == sessionEpoch) {
                        tabRequestInFlight = false
                        showLoginScreen(prefillUser = activeUser, errorMessage = "Saved credentials could not be unlocked — re-enter password.")
                    }
                }
                return@runBg
            }
            var useSess = sessSnapshot
            var useSem = semSnapshot
            if (useSess == null || useSem.isNullOrBlank()) {
                val cached = credStore.loadSessionCache(creds.first)
                if (cached != null) {
                    if (useSess == null && cached.session != null) useSess = cached.session
                    if (useSem.isNullOrBlank() && cached.semesterId.isNotBlank()) useSem = cached.semesterId
                }
            }
            try {
                val res = AttendanceClient.runAttendanceCheckin(
                    username = creds.first,
                    password = creds.second,
                    statusOnly = true,
                    dateIso = dateIso,
                    existingSession = useSess,
                    existingSemester = useSem
                )
                runBg { credStore.saveSessionCache(creds.first, res.session, res.semesterId) }
                safeUi {
                    if (reqId == activeReqId && epoch == sessionEpoch) {
                        tabRequestInFlight = false
                        currentSession = res.session
                        currentSemester = res.semesterId
                        if (offset != 0L) {
                            scheduleCache[dateIso] = res.classes
                        }
                        renderScheduleOnly(offset, dateIso, res.classes)
                        if (calendarCache == null) {
                            ensureCalendarLoadedAsync(res.session, res.semesterId, epoch)
                        }
                    }
                }
            } catch (auth: AuthError) {
                runBg { credStore.clearSessionCache(creds.first) }
                safeUi {
                    if (reqId == activeReqId && epoch == sessionEpoch) {
                        tabRequestInFlight = false
                        showLoginScreen(prefillUser = creds.first, errorMessage = auth.message ?: "Login failed.")
                    }
                }
            } catch (exc: Exception) {
                safeUi {
                    if (reqId == activeReqId && epoch == sessionEpoch) {
                        tabRequestInFlight = false
                        renderErrorCard("Schedule error", exc.message ?: "Could not load schedule.", showWifiButton = true)
                    }
                }
            }
        }
    }

    private fun renderScheduleOnly(
        dayOffset: Long,
        dateIso: String,
        classes: List<ClassSession>,
        animate: Boolean = true
    ) {
        showingError = false
        segContainer.visibility = View.VISIBLE
        val dir = pendingNavDir
        pendingNavDir = 0
        ScheduleCardRenderer.renderScheduleOnly(
            context = this,
            container = cardContainer,
            ui = ui,
            dayOffset = dayOffset,
            dateIso = dateIso,
            classes = classes,
            calendar = calendarCache,
            actions = scheduleActions,
            animate = animate,
        )
        renderFooter()
        if (animate) ui.animateContentReveal(cardContainer, dir)
    }

    private fun loadStatsTab(forceRefresh: Boolean) {
        val activeUser = credStore.activeUsername()
        if (activeUser.isEmpty()) {
            showLoginScreen()
            return
        }
        val reqId = ++activeReqId
        val epoch = sessionEpoch
        checkinInFlight = false
        tabRequestInFlight = false
        showingError = false
        updateSegmentedSelection("stats", animate = true)
        if (!forceRefresh && statsCache != null) {
            renderStatsScreen(statsCache!!)
            return
        }
        tabRequestInFlight = true
        showLoading("Loading rates…", currentSemester.orEmpty())
        val sessSnapshot = currentSession
        val semSnapshot = currentSemester
        runBg {
            val creds = credStore.load()
            if (creds == null) {
                safeUi {
                    if (reqId == activeReqId && epoch == sessionEpoch) {
                        tabRequestInFlight = false
                        showLoginScreen(prefillUser = activeUser, errorMessage = "Saved credentials could not be unlocked — re-enter password.")
                    }
                }
                return@runBg
            }
            var useSess = sessSnapshot
            var useSem = semSnapshot
            if (useSess == null || useSem.isNullOrBlank()) {
                val cached = credStore.loadSessionCache(creds.first)
                if (cached != null) {
                    if (useSess == null && cached.session != null) useSess = cached.session
                    if (useSem.isNullOrBlank() && cached.semesterId.isNotBlank()) useSem = cached.semesterId
                }
            }
            try {
                val res = AttendanceClient.fetchAttendanceSummary(
                    username = creds.first,
                    password = creds.second,
                    existingSession = useSess,
                    existingSemester = useSem
                )
                runBg { credStore.saveSessionCache(creds.first, res.session, res.semesterId) }
                safeUi {
                    if (reqId == activeReqId && epoch == sessionEpoch) {
                        tabRequestInFlight = false
                        currentSession = res.session
                        if (res.semesterId.isNotBlank()) currentSemester = res.semesterId
                        statsCache = res
                        indexSemesterClasses(res.semesterClasses, calendarCache)
                        renderStatsScreen(res)
                        if (calendarCache == null) {
                            ensureCalendarLoadedAsync(res.session, currentSemester, epoch)
                        }
                    }
                }
            } catch (auth: AuthError) {
                runBg { credStore.clearSessionCache(creds.first) }
                safeUi {
                    if (reqId == activeReqId && epoch == sessionEpoch) {
                        tabRequestInFlight = false
                        showLoginScreen(prefillUser = creds.first, errorMessage = auth.message ?: "Login failed.")
                    }
                }
            } catch (exc: Exception) {
                safeUi {
                    if (reqId == activeReqId && epoch == sessionEpoch) {
                        tabRequestInFlight = false
                        renderErrorCard("Stats error", exc.message ?: "Could not load attendance rates.", showWifiButton = false)
                    }
                }
            }
        }
    }

    private fun renderStatsScreen(summary: AttendanceSummary, animate: Boolean = true) {
        showingError = false
        segContainer.visibility = View.VISIBLE
        val dir = pendingNavDir
        pendingNavDir = 0
        cardContainer.removeAllViews()
        StatsRenderer.render(
            context = this,
            container = cardContainer,
            summary = summary,
            currentWeek = calendarCache?.currentWeek,
            ui = ui,
            onRefresh = { loadStatsTab(forceRefresh = true) },
            animate = animate,
        )
        renderFooter()
        if (animate) ui.animateContentReveal(cardContainer, dir)
    }

    private fun renderTodayOutcome(
        outcome: CheckinOutcome,
        user: String,
        wifi: WifiSnapshot,
        apMatch: ApMatchResult?,
        animate: Boolean = true
    ) {
        showingError = false
        activeDayOffset = 0L
        lastNavDayOffset = 0L
        val dir = pendingNavDir
        pendingNavDir = 0
        segContainer.visibility = View.VISIBLE
        headerMeta.text = "v${currentVersionName()} · $user"
        applyWifiChip(wifi)
        ScheduleCardRenderer.renderTodayOutcome(
            context = this,
            container = cardContainer,
            ui = ui,
            outcome = outcome,
            apMatch = apMatch,
            calendar = calendarCache,
            actions = scheduleActions,
            animate = animate,
        )
        renderFooter()
        if (animate) ui.animateContentReveal(cardContainer, dir)
    }

    private fun renderErrorCard(headline: String, message: String, showWifiButton: Boolean) {
        showingError = true
        segContainer.visibility = View.VISIBLE
        ScheduleCardRenderer.renderErrorCard(
            context = this,
            container = cardContainer,
            ui = ui,
            headline = headline,
            message = message,
            showWifiButton = showWifiButton,
            onOpenWifiSettings = { openWifiSettings() },
        )
        renderFooter()
        ui.animateContentReveal(cardContainer)
    }

    private fun showPinDialog(courseLabel: String, targetSettingId: String? = null) {
        val input = EditText(this).apply {
            hint = "Attendance PIN"
            setHintTextColor(palette.subtle)
            setTextColor(palette.text)
            isSingleLine = true
            typeface = Typeface.DEFAULT
            imeOptions = EditorInfo.IME_ACTION_DONE
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS
            background = ui.roundedBg(palette.surface, 12, palette.inputBorder, 1)
            setPadding(ui.dp(12), ui.dp(10), ui.dp(12), ui.dp(10))
            setOnFocusChangeListener { v, hasFocus ->
                v.background = ui.roundedBg(
                    palette.surface,
                    12,
                    if (hasFocus) palette.accentText else palette.inputBorder,
                    if (hasFocus) 2 else 1
                )
            }
        }
        val errTv = TextView(this).apply {
            setTextColor(palette.dangerFg)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            visibility = View.GONE
            setPadding(0, ui.dp(6), 0, 0)
        }
        val wrap = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(ui.dp(20), ui.dp(12), ui.dp(20), 0)
            addView(input)
            addView(errTv)
        }
        val dialog = AlertDialog.Builder(this)
            .setTitle("Attendance PIN")
            .setMessage(courseLabel)
            .setView(wrap)
            .setPositiveButton("Sign In", null)
            .setNegativeButton("Cancel", null)
            .create()
        val submitPin = {
            val pin = input.text.toString().trim()
            if (pin.isEmpty()) {
                errTv.text = "Enter the attendance PIN."
                errTv.visibility = View.VISIBLE
            } else {
                dialog.dismiss()
                runCheckinFlow(pinCode = pin, targetSettingId = targetSettingId)
            }
        }
        input.setOnEditorActionListener { _, actionId, _ ->
            if (actionId == EditorInfo.IME_ACTION_DONE || actionId == EditorInfo.IME_ACTION_GO) {
                submitPin()
                true
            } else {
                false
            }
        }
        showTrackedDialog(dialog)
        dialog.getButton(AlertDialog.BUTTON_POSITIVE)?.setOnClickListener { submitPin() }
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
            try {
                startActivity(Intent(Settings.ACTION_WIFI_SETTINGS))
            } catch (_: Exception) {
            }
        }
    }
}
