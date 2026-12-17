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
import android.graphics.drawable.GradientDrawable
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import android.text.InputType
import android.text.SpannableStringBuilder
import android.text.Spanned
import android.text.TextUtils
import android.text.style.ForegroundColorSpan
import android.text.style.StyleSpan
import android.util.TypedValue
import android.view.Gravity
import android.view.HapticFeedbackConstants
import android.view.View
import android.view.ViewGroup
import android.view.inputmethod.EditorInfo
import android.widget.Button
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
    private val scheduleCache = ConcurrentHashMap<String, List<ClassSession>>()
    private var statsCache: AttendanceSummary? = null
    private var calendarCache: AcademicCalendar? = null
    private var prewarmRunning = false
    private var lastTodayOutcome: CheckinOutcome? = null
    private var lastTodayApMatch: ApMatchResult? = null
    private var lastWifiSnapshot: WifiSnapshot = WifiSnapshot()
    private var activeDialog: AlertDialog? = null
    private var reducedMotion = false
    private var checkinInFlight = false
    private var isLoginScreen = false
    private var loginCanGoBack = false
    private var loginPrevUser: String = ""
    private var loginPrevDayKey: String = "today"
    private var loginPrevDayOffset: Long = 0L
    private lateinit var backCallback: OnBackPressedCallback

    private val isDarkMode get() = palette.isDarkMode
    private val cBg get() = palette.bg
    private val cSurface get() = palette.surface
    private val cPlatter get() = palette.platter
    private val cThumbBg get() = palette.thumbBg
    private val cThumbBorder get() = palette.thumbBorder
    private val cBorder get() = palette.border
    private val cInputBorder get() = palette.inputBorder
    private val cDivider get() = palette.divider
    private val cPrimary get() = palette.primary
    private val cAccentText get() = palette.accentText
    private val cText get() = palette.text
    private val cMuted get() = palette.muted
    private val cSubtle get() = palette.subtle
    private val cSuccessBg get() = palette.successBg
    private val cSuccessBorder get() = palette.successBorder
    private val cSuccessFg get() = palette.successFg
    private val cDotOnline get() = palette.dotOnline
    private val cWarnBg get() = palette.warnBg
    private val cWarnFg get() = palette.warnFg
    private val cDangerBg get() = palette.dangerBg
    private val cDangerBorder get() = palette.dangerBorder
    private val cDangerFg get() = palette.dangerFg
    private val cInfoBg get() = palette.infoBg
    private val cInfoBorder get() = palette.infoBorder
    private val cInfoFg get() = palette.infoFg
    private val cNeutralBg get() = palette.neutralBg
    private val cNeutralFg get() = palette.neutralFg

    private fun performOutcomeHaptic(success: Boolean) {
        val code = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            if (success) HapticFeedbackConstants.CONFIRM else HapticFeedbackConstants.REJECT
        } else {
            if (success) HapticFeedbackConstants.KEYBOARD_TAP else HapticFeedbackConstants.LONG_PRESS
        }
        window.decorView.performHapticFeedback(code)
    }

    private fun dp(v: Int): Int = ui.dp(v)
    private fun roundedBg(fill: Int, radiusDp: Int, strokeColor: Int? = null, strokeDp: Int = 1): GradientDrawable =
        ui.roundedBg(fill, radiusDp, strokeColor, strokeDp)
    private fun attachApplePressScale(view: View) = ui.attachApplePressScale(view)
    private fun animateContentReveal(view: View) = ui.animateContentReveal(view)
    private fun makeIconButton(iconRes: Int, description: String, onClick: () -> Unit): FrameLayout =
        ui.makeIconButton(iconRes, description, onClick)
    private fun makeButton(label: String, primary: Boolean, onClick: () -> Unit): Button =
        ui.makeButton(label, primary, onClick)
    private fun makePill(label: String, bg: Int, fg: Int): TextView = ui.makePill(label, bg, fg)

    private fun currentVersionName(): String {
        return try {
            packageManager.getPackageInfo(packageName, 0).versionName ?: "1.9.19"
        } catch (_: Exception) {
            "1.9.19"
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        palette = ThemePalette.fromResources(resources)
        reducedMotion = UiFactory.readReducedMotion(this)
        ui = UiFactory(this, palette) { reducedMotion }
        window.statusBarColor = cBg
        window.navigationBarColor = if (!isDarkMode && Build.VERSION.SDK_INT < Build.VERSION_CODES.O_MR1) {
            Color.BLACK
        } else {
            cBg
        }
        WindowInsetsControllerCompat(window, window.decorView).apply {
            isAppearanceLightStatusBars = !isDarkMode
            isAppearanceLightNavigationBars = !isDarkMode && Build.VERSION.SDK_INT >= Build.VERSION_CODES.O_MR1
        }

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
        ViewCompat.setOnApplyWindowInsetsListener(root) { v, insets ->
            val bars = insets.getInsets(
                WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.displayCutout()
            )
            val ime = insets.getInsets(WindowInsetsCompat.Type.ime())
            v.setPadding(bars.left, bars.top, bars.right, maxOf(bars.bottom, ime.bottom))
            insets
        }

        // Seamless Apple Craft Light Top Bar (matches xmum-att.vercel.app & macOS app)
        val header = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setBackgroundColor(cBg)
            setPadding(dp(16), dp(14), dp(16), dp(10))
        }
        val logoWrap = FrameLayout(this).apply {
            background = roundedBg(cSurface, 12, cBorder, 1)
            setPadding(dp(4), dp(4), dp(4), dp(4))
            layoutParams = LinearLayout.LayoutParams(dp(42), dp(42)).apply { marginEnd = dp(10) }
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
                marginEnd = dp(8)
            }
        }
        val titleView = TextView(this).apply {
            text = "XMUM Attendance"
            setTextColor(cText)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 17.5f)
            setTypeface(Typeface.DEFAULT_BOLD)
            letterSpacing = -0.025f
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
        }
        headerMeta = TextView(this).apply {
            text = "v${currentVersionName()}"
            fontFeatureSettings = "tnum"
            setTextColor(cSubtle)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
        }
        titleStack.addView(titleView)
        titleStack.addView(headerMeta)

        wifiChipWrap = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            background = roundedBg(cSurface, 999, cBorder, 1)
            setPadding(dp(10), dp(6), dp(11), dp(6))
        }
        wifiDotView = View(this).apply {
            background = roundedBg(cSubtle, 999)
            layoutParams = LinearLayout.LayoutParams(dp(7), dp(7)).apply { marginEnd = dp(6) }
        }
        wifiChipText = TextView(this).apply {
            text = "Wi-Fi"
            setTextColor(cMuted)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            setTypeface(null, Typeface.BOLD)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
            maxWidth = dp(132)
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
            setPadding(dp(16), dp(4), dp(16), dp(20))
        }

        updateBannerSlot = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            visibility = View.GONE
        }
        body.addView(updateBannerSlot)

        // Elevated Apple Sheet with concentric 24dp shell wrapping 12dp inner cards
        cardShell = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            background = roundedBg(cSurface, 24, cBorder, 1)
            elevation = if (isDarkMode) 0f else dp(2).toFloat()
            setPadding(dp(14), dp(14), dp(14), dp(16))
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
            ).apply { topMargin = dp(14) }
        }
        body.addView(footerContainer)

        widgetPromptSlot = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            visibility = View.GONE
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT
            ).apply { topMargin = dp(12) }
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
        if (savedInstanceState != null) {
            val savedKey = savedInstanceState.getString(STATE_DAY_KEY, "today") ?: "today"
            val savedOffset = savedInstanceState.getLong(STATE_DAY_OFFSET, 0L)
            val wasLogin = savedInstanceState.getBoolean(STATE_IS_LOGIN, false)
            val hadBack = savedInstanceState.getBoolean(STATE_LOGIN_CAN_BACK, false)
            if (wasLogin) {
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
                } else {
                    startInitialFlow()
                }
            }
        } else {
            startInitialFlow()
        }
    }

    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        outState.putString(STATE_DAY_KEY, activeDayKey)
        outState.putLong(STATE_DAY_OFFSET, activeDayOffset)
        outState.putBoolean(STATE_IS_LOGIN, isLoginScreen)
        outState.putBoolean(STATE_LOGIN_CAN_BACK, loginCanGoBack)
    }

    private fun buildAppleSegmentedControl(): FrameLayout {
        val platter = FrameLayout(this).apply {
            background = roundedBg(cPlatter, 24)
            setPadding(dp(4), dp(4), dp(4), dp(4))
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                dp(48)
            ).apply { bottomMargin = dp(14) }
        }

        segThumb = View(this).apply {
            background = roundedBg(cThumbBg, 20, cThumbBorder, 1)
            elevation = dp(1).toFloat()
            layoutParams = FrameLayout.LayoutParams(0, ViewGroup.LayoutParams.MATCH_PARENT, Gravity.TOP or Gravity.START)
        }
        platter.addView(segThumb)

        val row = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            // Must sit above segThumb (elevation 1dp) so Android Z-order never draws the pill over the selected tab text.
            elevation = dp(2).toFloat()
            outlineProvider = null
            layoutParams = FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT
            )
        }

        val items = listOf("yesterday" to "Yesterday", "today" to "Today", "tomorrow" to "Tomorrow", "stats" to "Stats")
        segTabs.clear()
        items.forEachIndexed { _, (key, label) ->
            val tab = TextView(this).apply {
                text = label
                contentDescription = "$label tab"
                isSelected = key == activeDayKey
                gravity = Gravity.CENTER
                maxLines = 1
                ellipsize = TextUtils.TruncateAt.END
                includeFontPadding = false
                setPadding(dp(2), 0, dp(2), 0)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f)
                setTextColor(if (key == activeDayKey) cText else cMuted)
                setTypeface(null, if (key == activeDayKey) Typeface.BOLD else Typeface.NORMAL)
                layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.MATCH_PARENT, 1f)
                attachApplePressScale(this)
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
            tv.setTextColor(if (selected) cText else cMuted)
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
        val isRtl = segContainer.layoutDirection == View.LAYOUT_DIRECTION_RTL
        val targetX = if (isRtl) -(tabW * targetIdx).toFloat() else (tabW * targetIdx).toFloat()
        if (!animate || reducedMotion) {
            segThumb.alpha = 1f
            segThumb.translationX = targetX
        } else {
            segThumb.animate().alpha(1f).setDuration(160L).setInterpolator(ui.appleEaseOut).start()
            segThumbAnimator = ObjectAnimator.ofFloat(segThumb, View.TRANSLATION_X, segThumb.translationX, targetX).apply {
                duration = 280L
                interpolator = ui.appleEaseOut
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

    override fun onDestroy() {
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
                wifiDotView.background = roundedBg(cDotOnline, 999)
                wifiChipText.text = ssid
                wifiChipText.setTextColor(cAccentText)
                wifiChipWrap.background = roundedBg(cSurface, 999, cSuccessBorder, 1)
            }
            ssid.isNotEmpty() -> {
                wifiDotView.background = roundedBg(cWarnFg, 999)
                wifiChipText.text = if (ssid.length > 14) "${ssid.take(13)}…" else ssid
                wifiChipText.setTextColor(cMuted)
                wifiChipWrap.background = roundedBg(cSurface, 999, cBorder, 1)
            }
            wifi.redacted || wifi.signalPct != null || wifi.band.isNotEmpty() -> {
                wifiDotView.background = roundedBg(cInfoFg, 999)
                wifiChipText.text = "Wi-Fi"
                wifiChipText.setTextColor(cMuted)
                wifiChipWrap.background = roundedBg(cSurface, 999, cBorder, 1)
            }
            else -> {
                wifiDotView.background = roundedBg(cSubtle, 999)
                wifiChipText.text = "No Wi-Fi"
                wifiChipText.setTextColor(cMuted)
                wifiChipWrap.background = roundedBg(cSurface, 999, cBorder, 1)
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
                // Android 12+ (API 31-35) silently ignores FINE-only requests unless COARSE is included.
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
    }

    private fun startInitialFlow() {
        val accounts = credStore.listAccounts()
        val fromHistory = ((intent?.flags ?: 0) and Intent.FLAG_ACTIVITY_LAUNCHED_FROM_HISTORY) != 0
        val autoFromWidget = !fromHistory && intent?.getBooleanExtra(EXTRA_AUTO_CHECKIN, false) == true
        if (autoFromWidget) {
            intent?.removeExtra(EXTRA_AUTO_CHECKIN)
        }
        if (accounts.size > 1 && !autoFromWidget) {
            showLoginScreen(allowBack = false, chooserMode = true)
            return
        }
        val saved = credStore.load()
        if (saved != null) {
            headerMeta.text = "v${currentVersionName()} · ${saved.first}"
            runCheckinFlow()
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
        val checkBtn = makeButton("Check in", primary = true) { runCheckinFlow() }.apply {
            isEnabled = !checkinInFlight
            alpha = if (checkinInFlight) 0.55f else 1f
            setPadding(dp(10), 0, dp(10), 0)
            layoutParams = LinearLayout.LayoutParams(0, dp(48), 1.2f).apply { marginEnd = dp(8) }
        }
        val portalBtn = makeButton("Portal", primary = false) { openPortalInBrowser() }.apply {
            setPadding(dp(10), 0, dp(10), 0)
            layoutParams = LinearLayout.LayoutParams(0, dp(48), 0.9f).apply { marginEnd = dp(8) }
        }
        val switchBtn = makeButton("Account", primary = false) {
            showLoginScreen(allowBack = true, chooserMode = true)
        }.apply {
            setPadding(dp(10), 0, dp(10), 0)
            layoutParams = LinearLayout.LayoutParams(0, dp(48), 0.95f)
        }
        footerContainer.addView(checkBtn)
        footerContainer.addView(portalBtn)
        footerContainer.addView(switchBtn)
        refreshWidgetPrompt()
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

        widgetPromptSlot.removeAllViews()
        val row = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            background = roundedBg(cInfoBg, 16, cInfoBorder, 1)
            setPadding(dp(14), dp(10), dp(12), dp(10))
        }
        val copy = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f).apply {
                marginEnd = dp(8)
            }
        }
        copy.addView(TextView(this).apply {
            text = "1-tap Home Screen check-in"
            setTextColor(cInfoFg)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            setTypeface(null, Typeface.BOLD)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
        })
        copy.addView(TextView(this).apply {
            text = "Add the XMUM Attendance widget"
            setTextColor(cMuted)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11.5f)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
        })
        val hideTv = TextView(this).apply {
            text = "Hide"
            gravity = Gravity.CENTER
            minHeight = dp(44)
            setTextColor(cMuted)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            setPadding(dp(10), dp(8), dp(10), dp(8))
            attachApplePressScale(this)
            setOnClickListener {
                pref.edit().putBoolean("hide_widget_prompt", true).apply()
                widgetPromptSlot.removeAllViews()
                widgetPromptSlot.visibility = View.GONE
            }
        }
        val pinBtn = makeButton("Add Widget", primary = true) {
            try {
                awm.requestPinAppWidget(provider, null, null)
            } catch (_: Exception) {
            }
        }.apply {
            setPadding(dp(12), 0, dp(12), 0)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f)
            layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, dp(40))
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
        when {
            loginPrevDayKey == "stats" && statsCache != null -> {
                updateSegmentedSelection("stats", animate = false)
                renderStatsScreen(statsCache!!)
            }
            loginPrevDayOffset == 0L && lastTodayOutcome?.dateIso == todayIso -> {
                activeDayOffset = 0L
                updateSegmentedSelection("today", animate = false)
                renderTodayOutcome(lastTodayOutcome!!, active, lastWifiSnapshot, lastTodayApMatch)
                refreshWifiChipAsync()
            }
            else -> {
                val iso = AttendanceClient.getMytDateIso(loginPrevDayOffset)
                val cached = scheduleCache[iso]
                if (cached != null) {
                    activeDayOffset = loginPrevDayOffset
                    updateSegmentedSelection(dayKeyForOffset(loginPrevDayOffset), animate = false)
                    renderScheduleOnly(loginPrevDayOffset, iso, cached)
                } else {
                    runCheckinFlow()
                }
            }
        }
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
                onSwitchAccount = { acct ->
                    if (credStore.switchTo(acct) != null) {
                        loginCanGoBack = false
                        loginPrevUser = ""
                        syncBackHandler()
                        resetSessionCaches()
                        headerMeta.text = "v${currentVersionName()} · $acct"
                        runCheckinFlow()
                        true
                    } else {
                        false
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
                onSaveCredentials = { u, pass ->
                    if (!credStore.save(u, pass)) {
                        false
                    } else {
                        loginCanGoBack = false
                        loginPrevUser = ""
                        syncBackHandler()
                        resetSessionCaches()
                        headerMeta.text = "v${currentVersionName()} · $u"
                        runCheckinFlow()
                        true
                    }
                },
                showTrackedDialog = { dialog -> showTrackedDialog(dialog) },
            ),
        )
    }

    private fun showLoading(headline: String, detail: String) {
        segContainer.visibility = View.VISIBLE
        cardContainer.removeAllViews()
        val box = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER_HORIZONTAL
            setPadding(0, dp(40), 0, dp(40))
        }
        box.addView(ProgressBar(this).apply {
            indeterminateTintList = ColorStateList.valueOf(cAccentText)
            layoutParams = LinearLayout.LayoutParams(dp(36), dp(36)).apply { bottomMargin = dp(14) }
        })
        box.addView(TextView(this).apply {
            text = headline
            setTextColor(cText)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 16f)
            setTypeface(null, Typeface.BOLD)
            gravity = Gravity.CENTER
        })
        if (detail.isNotBlank()) {
            box.addView(TextView(this).apply {
                text = detail
                setTextColor(cMuted)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
                gravity = Gravity.CENTER
                setPadding(0, dp(4), 0, 0)
            })
        }
        cardContainer.addView(box)
        renderFooter()
    }

    private fun runCheckinFlow(pinCode: String = "", targetSettingId: String? = null) {
        val creds = credStore.load()
        if (creds == null) {
            showLoginScreen()
            return
        }
        val (user, pass) = creds
        headerMeta.text = "v${currentVersionName()} · $user"
        val reqId = ++activeReqId
        val epoch = sessionEpoch
        checkinInFlight = true
        isLoginScreen = false
        loginCanGoBack = false
        syncBackHandler()
        activeDayOffset = 0L
        segContainer.visibility = View.VISIBLE
        updateSegmentedSelection("today", animate = true)
        showLoading("Checking in…", "")

        val sessSnapshot = currentSession
        val semSnapshot = currentSemester
        runBg {
            val wifi = RoomApManager.readCurrentWifiInfo(this)
            try {
                val outcome = AttendanceClient.runAttendanceCheckin(
                    username = user,
                    password = pass,
                    code = pinCode,
                    statusOnly = false,
                    existingSession = sessSnapshot,
                    existingSemester = semSnapshot,
                    targetSettingId = targetSettingId
                )
                if (reqId != activeReqId || epoch != sessionEpoch) return@runBg

                var apMatch: ApMatchResult? = null
                val roomName = outcome.primaryClass?.roomName.orEmpty()
                if (outcome.status == "signed_in" || outcome.status == "already_signed_in") {
                    if (roomName.isNotEmpty()) {
                        RoomApManager.reportVerifiedRoomAp(roomName, wifi, apCacheFile)
                    }
                } else if (outcome.status == "failed" && !outcome.needsPin && roomName.isNotEmpty()) {
                    apMatch = RoomApManager.checkRoomApMatch(roomName, wifi, apCacheFile)
                }
                if (reqId != activeReqId || epoch != sessionEpoch) return@runBg

                safeUi {
                    if (reqId == activeReqId && epoch == sessionEpoch) {
                        currentSession = outcome.session
                        currentSemester = outcome.semesterId
                        statsCache = null
                        lastTodayOutcome = outcome
                        lastTodayApMatch = apMatch
                        checkinInFlight = false
                        if (outcome.status == "signed_in" || outcome.status == "already_signed_in") {
                            performOutcomeHaptic(true)
                        } else if (outcome.status == "failed") {
                            performOutcomeHaptic(false)
                        }
                        renderTodayOutcome(outcome, user, wifi, apMatch)
                        ensureCalendarLoadedAsync(outcome.session, outcome.semesterId, epoch)
                        maybePromptStagedApk()
                    }
                }
            } catch (auth: AuthError) {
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

    private fun dayKeyForOffset(offset: Long): String = when (offset) {
        -1L -> "yesterday"
        0L -> "today"
        1L -> "tomorrow"
        else -> "custom"
    }

    private fun indexSemesterClasses(semClasses: List<ClassSession>, cal: AcademicCalendar?) {
        if (semClasses.isEmpty()) return
        val todayIso = AttendanceClient.getMytDateIso(0L)
        val grouped = HashMap<String, MutableList<ClassSession>>()
        for (cls in semClasses) {
            val d = cls.arrangeDate.trim().take(10)
            if (d.length == 10 && d != todayIso) {
                grouped.getOrPut(d) { ArrayList() }.add(cls)
            }
        }
        for ((d, rows) in grouped) {
            rows.sortBy { it.startClassTime }
            scheduleCache.putIfAbsent(d, rows)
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
        val startedReqId = activeReqId
        prewarmRunning = true
        runBg {
            val creds = credStore.load()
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
                    if (isLoginScreen || checkinInFlight || activeReqId != startedReqId) return@safeUi
                    val todayIso = AttendanceClient.getMytDateIso(0L)
                    when {
                        activeDayKey == "stats" -> statsCache?.let { renderStatsScreen(it, animate = false) }
                        activeDayOffset == 0L && lastTodayOutcome?.dateIso == todayIso -> {
                            val u = credStore.activeUsername()
                            renderTodayOutcome(lastTodayOutcome!!, u, wifiNow ?: WifiSnapshot(), lastTodayApMatch, animate = false)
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

    private fun buildDateStepper(
        dateIso: String,
        statusText: String,
        statusSuccess: Boolean = false,
        classes: List<ClassSession>? = null
    ): LinearLayout {
        val calInfo = AttendanceClient.getDateCalendarInfo(dateIso, calendarCache, classes)
        val hasTodayJump = kotlin.math.abs(activeDayOffset) >= 2L
        val hasHoliday = calInfo.holiday.isNotBlank()
        val stackSecondRow = hasHoliday || (hasTodayJump && statusText.isNotBlank()) ||
            (calInfo.weekLabel.isNotBlank() && statusText.length > 14)

        val wrap = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT
            ).apply { bottomMargin = dp(10) }
        }
        val bar = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT
            )
        }
        val prevBtn = makeIconButton(R.drawable.ic_chevron_left, "Previous day") {
            loadScheduleOffset(activeDayOffset - 1L)
        }
        val dateTv = TextView(this).apply {
            text = AttendanceClient.formatCompactDate(dateIso)
            fontFeatureSettings = "tnum"
            setTextColor(cText)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
            setTypeface(null, Typeface.BOLD)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
            setPadding(dp(4), 0, dp(4), 0)
        }
        val nextBtn = makeIconButton(R.drawable.ic_chevron_right, "Next day") {
            loadScheduleOffset(activeDayOffset + 1L)
        }
        bar.addView(prevBtn)
        bar.addView(dateTv)
        bar.addView(nextBtn)
        if (calInfo.weekLabel.isNotBlank()) {
            bar.addView(makePill(calInfo.weekLabel, cNeutralBg, cNeutralFg).apply {
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
                setPadding(dp(7), dp(3), dp(7), dp(3))
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.WRAP_CONTENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT
                ).apply { marginStart = dp(6) }
            })
        }
        if (hasTodayJump) {
            bar.addView(makePill("Today", cSuccessBg, cSuccessFg).apply {
                contentDescription = "Jump to today"
                minHeight = dp(34)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 11.5f)
                setPadding(dp(10), dp(4), dp(10), dp(4))
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.WRAP_CONTENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT
                ).apply { marginStart = dp(4) }
                attachApplePressScale(this)
                setOnClickListener { loadScheduleOffset(0L) }
            })
        }
        if (!stackSecondRow && statusText.isNotBlank()) {
            val rightSlot = FrameLayout(this).apply {
                layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f).apply {
                    marginStart = dp(6)
                }
            }
            rightSlot.addView(TextView(this).apply {
                text = statusText
                setTextColor(if (statusSuccess) cSuccessFg else cSubtle)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
                setTypeface(null, if (statusSuccess) Typeface.BOLD else Typeface.NORMAL)
                maxLines = 1
                ellipsize = TextUtils.TruncateAt.END
                layoutParams = FrameLayout.LayoutParams(
                    ViewGroup.LayoutParams.WRAP_CONTENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT,
                    Gravity.END or Gravity.CENTER_VERTICAL
                )
            })
            bar.addView(rightSlot)
        }
        wrap.addView(bar)
        if (stackSecondRow && (hasHoliday || statusText.isNotBlank())) {
            val subRow = LinearLayout(this).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT
                ).apply { topMargin = dp(6) }
            }
            if (hasHoliday) {
                subRow.addView(makePill(calInfo.holiday, cWarnBg, cWarnFg).apply {
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
                    setPadding(dp(8), dp(3), dp(8), dp(3))
                    maxLines = 1
                    ellipsize = TextUtils.TruncateAt.END
                })
            }
            if (statusText.isNotBlank()) {
                subRow.addView(TextView(this).apply {
                    text = statusText
                    setTextColor(if (statusSuccess) cSuccessFg else cSubtle)
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
                    setTypeface(null, if (statusSuccess) Typeface.BOLD else Typeface.NORMAL)
                    maxLines = 1
                    ellipsize = TextUtils.TruncateAt.END
                    layoutParams = LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.WRAP_CONTENT,
                        ViewGroup.LayoutParams.WRAP_CONTENT
                    ).apply { if (hasHoliday) marginStart = dp(8) }
                })
            }
            wrap.addView(subRow)
        }
        return wrap
    }

    private fun loadScheduleOffset(rawOffset: Long) {
        val offset = rawOffset.coerceIn(-14L, 14L)
        val reqId = ++activeReqId
        val epoch = sessionEpoch
        checkinInFlight = false
        activeDayOffset = offset
        val dayKey = dayKeyForOffset(offset)
        updateSegmentedSelection(dayKey, animate = true)

        val todayIso = AttendanceClient.getMytDateIso(0L)
        if (offset == 0L && lastTodayOutcome?.dateIso == todayIso) {
            val user = credStore.activeUsername()
            renderTodayOutcome(lastTodayOutcome!!, user, lastWifiSnapshot, lastTodayApMatch)
            refreshWifiChipAsync()
            return
        }
        val creds = credStore.load() ?: run {
            showLoginScreen()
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
        showLoading("Loading…", AttendanceClient.formatCompactDate(dateIso))
        val sessSnapshot = currentSession
        val semSnapshot = currentSemester
        runBg {
            try {
                val res = AttendanceClient.runAttendanceCheckin(
                    username = creds.first,
                    password = creds.second,
                    statusOnly = true,
                    dateIso = dateIso,
                    existingSession = sessSnapshot,
                    existingSemester = semSnapshot
                )
                safeUi {
                    if (reqId == activeReqId && epoch == sessionEpoch) {
                        currentSession = res.session
                        currentSemester = res.semesterId
                        if (offset != 0L) {
                            scheduleCache[dateIso] = res.classes
                        }
                        renderScheduleOnly(offset, dateIso, res.classes)
                    }
                }
            } catch (auth: AuthError) {
                safeUi {
                    if (reqId == activeReqId && epoch == sessionEpoch) {
                        showLoginScreen(prefillUser = creds.first, errorMessage = auth.message ?: "Login failed.")
                    }
                }
            } catch (exc: Exception) {
                safeUi {
                    if (reqId == activeReqId && epoch == sessionEpoch) {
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
        segContainer.visibility = View.VISIBLE
        cardContainer.removeAllViews()
        val countText = if (classes.isNotEmpty()) "${classes.size} ${if (classes.size == 1) "class" else "classes"}" else ""
        cardContainer.addView(buildDateStepper(dateIso, countText, classes = classes))
        renderClassesList(classes, dayOffset)
        renderFooter()
        if (animate) animateContentReveal(cardContainer)
    }

    private fun loadStatsTab(forceRefresh: Boolean) {
        val reqId = ++activeReqId
        val epoch = sessionEpoch
        checkinInFlight = false
        updateSegmentedSelection("stats", animate = true)
        if (!forceRefresh && statsCache != null) {
            renderStatsScreen(statsCache!!)
            return
        }
        val creds = credStore.load() ?: run {
            showLoginScreen()
            return
        }
        showLoading("Loading rates…", currentSemester.orEmpty())
        val sessSnapshot = currentSession
        val semSnapshot = currentSemester
        runBg {
            try {
                val res = AttendanceClient.fetchAttendanceSummary(
                    username = creds.first,
                    password = creds.second,
                    existingSession = sessSnapshot,
                    existingSemester = semSnapshot
                )
                safeUi {
                    if (reqId == activeReqId && epoch == sessionEpoch) {
                        currentSession = res.session
                        if (res.semesterId.isNotBlank()) currentSemester = res.semesterId
                        statsCache = res
                        indexSemesterClasses(res.semesterClasses, calendarCache)
                        renderStatsScreen(res)
                    }
                }
            } catch (auth: AuthError) {
                safeUi {
                    if (reqId == activeReqId && epoch == sessionEpoch) {
                        showLoginScreen(prefillUser = creds.first, errorMessage = auth.message ?: "Login failed.")
                    }
                }
            } catch (exc: Exception) {
                safeUi {
                    if (reqId == activeReqId && epoch == sessionEpoch) {
                        renderErrorCard("Stats error", exc.message ?: "Could not load attendance rates.", showWifiButton = false)
                    }
                }
            }
        }
    }

    private fun renderStatsScreen(summary: AttendanceSummary, animate: Boolean = true) {
        segContainer.visibility = View.VISIBLE
        cardContainer.removeAllViews()
        StatsRenderer.render(
            context = this,
            container = cardContainer,
            summary = summary,
            currentWeek = calendarCache?.currentWeek,
            ui = ui,
            onRefresh = { loadStatsTab(forceRefresh = true) },
        )
        renderFooter()
        if (animate) animateContentReveal(cardContainer)
    }

    private fun renderTodayOutcome(
        outcome: CheckinOutcome,
        user: String,
        wifi: WifiSnapshot,
        apMatch: ApMatchResult?,
        animate: Boolean = true
    ) {
        activeDayOffset = 0L
        segContainer.visibility = View.VISIBLE
        headerMeta.text = "v${currentVersionName()} · $user"
        applyWifiChip(wifi)
        cardContainer.removeAllViews()

        val idleStatus = if (outcome.status != "signed_in" && outcome.status != "already_signed_in" && outcome.status != "failed") {
            val relevant = outcome.classes.filter { it.statusCode != "2" }
            if (relevant.isNotEmpty() && relevant.all { it.isSignedIn }) "All signed in" else "No open attendance"
        } else {
            ""
        }
        cardContainer.addView(
            buildDateStepper(
                outcome.dateIso,
                idleStatus,
                statusSuccess = idleStatus == "All signed in",
                classes = outcome.classes
            )
        )

        when (outcome.status) {
            "signed_in", "already_signed_in" -> {
                val cls = outcome.primaryClass
                val banner = LinearLayout(this).apply {
                    orientation = LinearLayout.HORIZONTAL
                    gravity = Gravity.CENTER_VERTICAL
                    background = roundedBg(cSuccessBg, 12, cSuccessBorder, 1)
                    setPadding(dp(12), dp(10), dp(12), dp(10))
                    layoutParams = LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.MATCH_PARENT,
                        ViewGroup.LayoutParams.WRAP_CONTENT
                    ).apply { bottomMargin = dp(10) }
                }
                val checkDisc = FrameLayout(this).apply {
                    background = roundedBg(cSurface, 999)
                    layoutParams = LinearLayout.LayoutParams(dp(34), dp(34)).apply { marginEnd = dp(10) }
                    addView(ImageView(this@MainActivity).apply {
                        setImageResource(R.drawable.ic_check)
                        setColorFilter(cSuccessFg)
                        layoutParams = FrameLayout.LayoutParams(dp(18), dp(18), Gravity.CENTER)
                    })
                }
                val bText = LinearLayout(this).apply {
                    orientation = LinearLayout.VERTICAL
                    layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)
                }
                bText.addView(TextView(this).apply {
                    text = if (outcome.status == "signed_in") "Signed in" else "Already signed in"
                    setTextColor(cSuccessFg)
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 14.5f)
                    setTypeface(null, Typeface.BOLD)
                })
                if (cls != null) {
                    bText.addView(TextView(this).apply {
                        text = "${cls.title} · ${cls.roomName.ifBlank { "Campus" }}"
                        setTextColor(cMuted)
                        setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
                        setPadding(0, dp(2), 0, 0)
                    })
                }
                banner.addView(checkDisc)
                banner.addView(bText)
                cardContainer.addView(banner)
            }
            "failed" -> {
                val room = outcome.primaryClass?.roomName.orEmpty().ifBlank { "Classroom" }
                val detail = when {
                    outcome.needsPin -> outcome.message
                    apMatch?.status == "different_ap" ->
                        "Connected to ${apMatch.bssid} instead of $room. Toggle Wi-Fi once seated."
                    apMatch?.status == "off_campus" ->
                        "Switch to Student or Student-5G Wi-Fi."
                    else -> outcome.message
                }
                val banner = LinearLayout(this).apply {
                    orientation = LinearLayout.VERTICAL
                    background = roundedBg(cDangerBg, 12, cDangerBorder, 1)
                    setPadding(dp(14), dp(12), dp(14), dp(12))
                    layoutParams = LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.MATCH_PARENT,
                        ViewGroup.LayoutParams.WRAP_CONTENT
                    ).apply { bottomMargin = dp(12) }
                }
                banner.addView(TextView(this).apply {
                    text = if (outcome.needsPin) "PIN required" else "Sign-in failed"
                    setTextColor(cDangerFg)
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 15.5f)
                    setTypeface(null, Typeface.BOLD)
                })
                banner.addView(TextView(this).apply {
                    text = detail
                    setTextColor(cText)
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
                    setPadding(0, dp(4), 0, dp(10))
                })
                if (outcome.needsPin) {
                    banner.addView(makeButton("Enter PIN", primary = true) {
                        showPinDialog(outcome.primaryClass?.title ?: "Class", outcome.primaryClass?.settingId)
                    })
                } else {
                    banner.addView(makeButton("Wi-Fi Settings", primary = false) {
                        openWifiSettings()
                    })
                }
                cardContainer.addView(banner)
            }
            else -> Unit
        }

        renderClassesList(outcome.classes, 0L)
        renderFooter()
        if (animate) animateContentReveal(cardContainer)
    }

    private fun renderErrorCard(headline: String, message: String, showWifiButton: Boolean) {
        segContainer.visibility = View.VISIBLE
        cardContainer.removeAllViews()
        cardContainer.addView(TextView(this).apply {
            text = headline
            setTextColor(cDangerFg)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 17f)
            setTypeface(null, Typeface.BOLD)
        })
        cardContainer.addView(TextView(this).apply {
            text = message
            setTextColor(cMuted)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            setPadding(0, dp(6), 0, dp(14))
        })
        if (showWifiButton) {
            cardContainer.addView(makeButton("Wi-Fi Settings", primary = false) { openWifiSettings() })
        }
        renderFooter()
        animateContentReveal(cardContainer)
    }

    private fun renderClassesList(classes: List<ClassSession>, dayOffset: Long) {
        if (classes.isEmpty()) {
            cardContainer.addView(TextView(this).apply {
                text = "No classes"
                gravity = Gravity.CENTER
                setTextColor(cMuted)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT
                )
                setPadding(0, dp(56), 0, dp(64))
            })
            return
        }
        val nowHHmm = if (dayOffset == 0L) AttendanceClient.getMytHHmm() else ""
        classes.forEachIndexed { idx, cls ->
            if (idx > 0) {
                cardContainer.addView(View(this).apply {
                    setBackgroundColor(cDivider)
                    layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(1))
                })
            }
            val row = LinearLayout(this).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
                setPadding(0, dp(12), 0, dp(12))
            }
            val left = LinearLayout(this).apply {
                orientation = LinearLayout.VERTICAL
                layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f).apply {
                    marginEnd = dp(10)
                }
            }
            left.addView(TextView(this).apply {
                text = cls.title
                setTextColor(cText)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
                setTypeface(null, Typeface.BOLD)
                maxLines = 1
                ellipsize = TextUtils.TruncateAt.END
            })
            val roomRaw = cls.roomName.ifBlank { "Campus" }
            val room = if (roomRaw.length > 20) "${roomRaw.take(19)}…" else roomRaw
            val timeRange = "${cls.startClassTime.ifBlank { "--:--" }} – ${cls.endClassTime.ifBlank { "--:--" }}"
            val cd = if (dayOffset == 0L) AttendanceClient.formatCountdown(cls, nowHHmm) else null
            val metaText = SpannableStringBuilder("$timeRange · $room")
            if (cd != null) {
                val (cdLabel, cdKind) = cd
                val startIdx = metaText.length
                metaText.append(" · ").append(cdLabel)
                val cdColor = when (cdKind) {
                    "live" -> cSuccessFg
                    "soon" -> cWarnFg
                    else -> cInfoFg
                }
                metaText.setSpan(ForegroundColorSpan(cdColor), startIdx + 3, metaText.length, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
                if (cdKind != "later") {
                    metaText.setSpan(StyleSpan(Typeface.BOLD), startIdx + 3, metaText.length, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
                }
            }
            left.addView(TextView(this).apply {
                text = metaText
                fontFeatureSettings = "tnum"
                setTextColor(cMuted)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
                maxLines = 1
                ellipsize = TextUtils.TruncateAt.END
                setPadding(0, dp(2), 0, 0)
            })
            row.addView(left)

            if (dayOffset == 0L && cls.isOpenForStudent) {
                row.addView(makeButton("Check in", primary = true) { runCheckinFlow(targetSettingId = cls.settingId) }.apply {
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
                    setPadding(dp(13), 0, dp(13), 0)
                    layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, dp(40))
                })
            } else {
                val (badgeTxt, bBg, bFg) = when {
                    cls.isSignedIn -> Triple("Signed In", cSuccessBg, cSuccessFg)
                    cls.teacherMarkedAbsentLocked -> Triple("Absent", cDangerBg, cDangerFg)
                    cls.statusCode == "2" -> Triple("N/A", cNeutralBg, cNeutralFg)
                    dayOffset > 0L -> Triple("Upcoming", cInfoBg, cInfoFg)
                    dayOffset < 0L -> if (!cls.settingId.isNullOrBlank()) Triple("Absent", cDangerBg, cDangerFg) else Triple("Past", cNeutralBg, cNeutralFg)
                    cls.isEnded() -> if (!cls.settingId.isNullOrBlank()) Triple("Absent", cDangerBg, cDangerFg) else Triple("Ended", cNeutralBg, cNeutralFg)
                    else -> Triple("Not Open", cNeutralBg, cNeutralFg)
                }
                row.addView(makePill(badgeTxt, bBg, bFg))
            }
            cardContainer.addView(row)
        }
    }

    private fun showPinDialog(courseLabel: String, targetSettingId: String? = null) {
        val input = EditText(this).apply {
            hint = "Attendance PIN"
            setHintTextColor(cSubtle)
            setTextColor(cText)
            isSingleLine = true
            typeface = Typeface.DEFAULT
            imeOptions = EditorInfo.IME_ACTION_DONE
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS
            background = roundedBg(cSurface, 12, cInputBorder, 1)
            setPadding(dp(12), dp(10), dp(12), dp(10))
            setOnFocusChangeListener { v, hasFocus ->
                v.background = roundedBg(cSurface, 12, if (hasFocus) cAccentText else cInputBorder, if (hasFocus) 2 else 1)
            }
        }
        val errTv = TextView(this).apply {
            setTextColor(cDangerFg)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            visibility = View.GONE
            setPadding(0, dp(6), 0, 0)
        }
        val wrap = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(20), dp(12), dp(20), 0)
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
