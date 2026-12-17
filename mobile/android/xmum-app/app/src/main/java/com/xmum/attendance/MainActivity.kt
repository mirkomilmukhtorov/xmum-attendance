package com.xmum.attendance

import android.Manifest
import android.animation.ObjectAnimator
import android.annotation.SuppressLint
import android.appwidget.AppWidgetManager
import android.content.ComponentName
import android.content.Intent
import android.content.pm.PackageManager
import android.content.res.ColorStateList
import android.content.res.Configuration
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
import android.view.MotionEvent
import android.view.View
import android.view.ViewGroup
import android.view.animation.PathInterpolator
import android.view.inputmethod.EditorInfo
import android.view.inputmethod.InputMethodManager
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
import androidx.core.content.FileProvider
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
    }

    private val executor = Executors.newCachedThreadPool()
    private val appleEaseOut = PathInterpolator(0.33f, 1f, 0.68f, 1f)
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
    private var activeDialog: AlertDialog? = null
    private var reducedMotion = false
    private var pendingInstallApk: File? = null
    private var pendingInstallBtn: Button? = null
    private var pendingInstallTitle: TextView? = null
    private var pendingInstallNote: TextView? = null
    private var readyStagedApk: File? = null
    private var readyStagedVersion: String = ""
    private var autoPromptedVersion: String = ""
    private var updateInProgress = false
    private var updateBannerDismissed = false
    private var checkinInFlight = false
    private var isLoginScreen = false
    private var loginCanGoBack = false
    private var loginPrevUser: String = ""
    private var loginPrevDayKey: String = "today"
    private var loginPrevDayOffset: Long = 0L
    private lateinit var backCallback: OnBackPressedCallback

    private var isDarkMode = false
    private var cBg = Color.parseColor("#F5F5F7")
    private var cSurface = Color.parseColor("#FFFFFF")
    private var cPlatter = Color.parseColor("#ECECF0")
    private var cThumbBg = Color.parseColor("#FFFFFF")
    private var cThumbBorder = Color.parseColor("#DFDFE5")
    private var cBorder = Color.parseColor("#E5E5EA")
    private var cInputBorder = Color.parseColor("#8E8E93")
    private var cDivider = Color.parseColor("#EBEBF0")
    private var cPrimary = Color.parseColor("#0F5C3A")
    private var cAccentText = Color.parseColor("#0F5C3A")
    private var cSecBg = Color.parseColor("#ECECF0")
    private var cText = Color.parseColor("#1D1D1F")
    private var cMuted = Color.parseColor("#5A5A5F")
    private var cSubtle = Color.parseColor("#6E6E73")
    private var cSuccessBg = Color.parseColor("#E8F5EE")
    private var cSuccessBorder = Color.parseColor("#C3E4D1")
    private var cSuccessFg = Color.parseColor("#0F5C3A")
    private var cDotOnline = Color.parseColor("#16A34A")
    private var cWarnBg = Color.parseColor("#FEF4E5")
    private var cWarnFg = Color.parseColor("#945200")
    private var cWarnFill = Color.parseColor("#D97706")
    private var cDangerBg = Color.parseColor("#FDECEC")
    private var cDangerBorder = Color.parseColor("#F5BFBF")
    private var cDangerFg = Color.parseColor("#B91C1C")
    private var cInfoBg = Color.parseColor("#EAF3FF")
    private var cInfoBorder = Color.parseColor("#C6DDFB")
    private var cInfoFg = Color.parseColor("#0057B8")
    private var cNeutralBg = Color.parseColor("#F2F2F5")
    private var cNeutralFg = Color.parseColor("#5A5A5F")
    private var cTrackBg = Color.parseColor("#CFE6D8")
    private var cTickColor = Color.parseColor("#551D1D1F")

    private fun applyThemePalette() {
        isDarkMode = (resources.configuration.uiMode and Configuration.UI_MODE_NIGHT_MASK) == Configuration.UI_MODE_NIGHT_YES
        if (isDarkMode) {
            cBg = Color.parseColor("#000000")
            cSurface = Color.parseColor("#1C1C1E")
            cPlatter = Color.parseColor("#2C2C2E")
            cThumbBg = Color.parseColor("#3A3A3C")
            cThumbBorder = Color.parseColor("#48484A")
            cBorder = Color.parseColor("#38383A")
            cInputBorder = Color.parseColor("#636366")
            cDivider = Color.parseColor("#2C2C2E")
            cPrimary = Color.parseColor("#15803D")
            cAccentText = Color.parseColor("#34D399")
            cSecBg = Color.parseColor("#2C2C2E")
            cText = Color.parseColor("#F5F5F7")
            cMuted = Color.parseColor("#A1A1A6")
            cSubtle = Color.parseColor("#98989D")
            cSuccessBg = Color.parseColor("#0F291C")
            cSuccessBorder = Color.parseColor("#1E5638")
            cSuccessFg = Color.parseColor("#34D399")
            cDotOnline = Color.parseColor("#34D399")
            cWarnBg = Color.parseColor("#2B1E08")
            cWarnFg = Color.parseColor("#FBBF24")
            cWarnFill = Color.parseColor("#F59E0B")
            cDangerBg = Color.parseColor("#2D1215")
            cDangerBorder = Color.parseColor("#6E242A")
            cDangerFg = Color.parseColor("#F87171")
            cInfoBg = Color.parseColor("#0D223D")
            cInfoBorder = Color.parseColor("#1D4A80")
            cInfoFg = Color.parseColor("#60A5FA")
            cNeutralBg = Color.parseColor("#2C2C2E")
            cNeutralFg = Color.parseColor("#B4B4BA")
            cTrackBg = Color.parseColor("#24382C")
            cTickColor = Color.parseColor("#77F5F5F7")
        } else {
            cBg = Color.parseColor("#F5F5F7")
            cSurface = Color.parseColor("#FFFFFF")
            cPlatter = Color.parseColor("#ECECF0")
            cThumbBg = Color.parseColor("#FFFFFF")
            cThumbBorder = Color.parseColor("#DFDFE5")
            cBorder = Color.parseColor("#E5E5EA")
            cInputBorder = Color.parseColor("#8E8E93")
            cDivider = Color.parseColor("#EBEBF0")
            cPrimary = Color.parseColor("#0F5C3A")
            cAccentText = Color.parseColor("#0F5C3A")
            cSecBg = Color.parseColor("#ECECF0")
            cText = Color.parseColor("#1D1D1F")
            cMuted = Color.parseColor("#5A5A5F")
            cSubtle = Color.parseColor("#6E6E73")
            cSuccessBg = Color.parseColor("#E8F5EE")
            cSuccessBorder = Color.parseColor("#C3E4D1")
            cSuccessFg = Color.parseColor("#0F5C3A")
            cDotOnline = Color.parseColor("#16A34A")
            cWarnBg = Color.parseColor("#FEF4E5")
            cWarnFg = Color.parseColor("#945200")
            cWarnFill = Color.parseColor("#D97706")
            cDangerBg = Color.parseColor("#FDECEC")
            cDangerBorder = Color.parseColor("#F5BFBF")
            cDangerFg = Color.parseColor("#B91C1C")
            cInfoBg = Color.parseColor("#EAF3FF")
            cInfoBorder = Color.parseColor("#C6DDFB")
            cInfoFg = Color.parseColor("#0057B8")
            cNeutralBg = Color.parseColor("#F2F2F5")
            cNeutralFg = Color.parseColor("#5A5A5F")
            cTrackBg = Color.parseColor("#CFE6D8")
            cTickColor = Color.parseColor("#551D1D1F")
        }
    }

    private fun performOutcomeHaptic(success: Boolean) {
        val code = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            if (success) HapticFeedbackConstants.CONFIRM else HapticFeedbackConstants.REJECT
        } else {
            if (success) HapticFeedbackConstants.KEYBOARD_TAP else HapticFeedbackConstants.LONG_PRESS
        }
        window.decorView.performHapticFeedback(code)
    }

    private fun makeIconButton(iconRes: Int, description: String, onClick: () -> Unit): FrameLayout {
        return FrameLayout(this).apply {
            contentDescription = description
            isClickable = true
            isFocusable = true
            layoutParams = LinearLayout.LayoutParams(dp(44), dp(44))
            val disc = FrameLayout(this@MainActivity).apply {
                background = roundedBg(cPlatter, 999)
                layoutParams = FrameLayout.LayoutParams(dp(34), dp(34), Gravity.CENTER)
                addView(ImageView(this@MainActivity).apply {
                    setImageResource(iconRes)
                    setColorFilter(cMuted)
                    layoutParams = FrameLayout.LayoutParams(dp(16), dp(16), Gravity.CENTER)
                })
            }
            addView(disc)
            attachApplePressScale(this)
            setOnClickListener { onClick() }
        }
    }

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

    private fun readReducedMotion(): Boolean {
        return try {
            Settings.Global.getFloat(contentResolver, Settings.Global.ANIMATOR_DURATION_SCALE, 1f) == 0f
        } catch (_: Exception) {
            false
        }
    }

    @SuppressLint("ClickableViewAccessibility")
    private fun attachApplePressScale(view: View) {
        view.setOnTouchListener { v, event ->
            if (!v.isEnabled) return@setOnTouchListener false
            when (event.actionMasked) {
                MotionEvent.ACTION_DOWN -> {
                    v.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP)
                    if (!reducedMotion) {
                        v.animate().scaleX(0.97f).scaleY(0.97f).setDuration(80L).setInterpolator(appleEaseOut).start()
                    }
                }
                MotionEvent.ACTION_UP, MotionEvent.ACTION_CANCEL -> {
                    if (!reducedMotion) {
                        v.animate().scaleX(1f).scaleY(1f).setDuration(160L).setInterpolator(appleEaseOut).start()
                    }
                }
            }
            false
        }
    }

    private fun animateContentReveal(view: View) {
        if (reducedMotion) return
        view.alpha = 0.2f
        view.translationY = dp(6).toFloat()
        view.animate()
            .alpha(1f)
            .translationY(0f)
            .setDuration(200L)
            .setInterpolator(appleEaseOut)
            .start()
    }

    private fun currentVersionName(): String {
        return try {
            packageManager.getPackageInfo(packageName, 0).versionName ?: "1.9.18"
        } catch (_: Exception) {
            "1.9.18"
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        applyThemePalette()
        reducedMotion = readReducedMotion()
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
                safeUi { showUpdateBanner(upd, autoStart = autoStart) }
            }
        }

        requestWifiLocationIfNeeded()
        startInitialFlow()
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
            layoutParams = FrameLayout.LayoutParams(0, ViewGroup.LayoutParams.MATCH_PARENT)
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
                segThumb.animate().alpha(0f).setDuration(160L).setInterpolator(appleEaseOut).start()
            }
            return
        }
        val targetX = (tabW * targetIdx).toFloat()
        if (!animate || reducedMotion) {
            segThumb.alpha = 1f
            segThumb.translationX = targetX
        } else {
            segThumb.animate().alpha(1f).setDuration(160L).setInterpolator(appleEaseOut).start()
            segThumbAnimator = ObjectAnimator.ofFloat(segThumb, View.TRANSLATION_X, segThumb.translationX, targetX).apply {
                duration = 280L
                interpolator = appleEaseOut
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
            if (credStore.load() != null) {
                runCheckinFlow()
            }
        }
    }

    override fun onResume() {
        super.onResume()
        reducedMotion = readReducedMotion()
        refreshWifiChipAsync()
        val apk = pendingInstallApk
        if (!updateBannerDismissed && apk != null && apk.isFile && packageManager.canRequestPackageInstalls()) {
            val btnRef = pendingInstallBtn
            val titleRef = pendingInstallTitle
            val noteRef = pendingInstallNote
            clearPendingInstallRefs()
            autoPromptedVersion = readyStagedVersion
            val verLabel = readyStagedVersion.ifBlank { "Update" }
            titleRef?.text = if (readyStagedVersion.isNotBlank()) "v$verLabel ready to install" else "Update ready to install"
            noteRef?.text = "Confirm update in Android installer"
            btnRef?.apply {
                text = "Install"
                setOnClickListener {
                    if (apk.isFile) {
                        autoPromptedVersion = readyStagedVersion
                        launchApkInstaller(apk)
                    }
                }
            }
            launchApkInstaller(apk)
        }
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
        clearPendingInstallRefs()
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

    private fun clearPendingInstallRefs() {
        pendingInstallApk = null
        pendingInstallBtn = null
        pendingInstallTitle = null
        pendingInstallNote = null
    }

    private fun applyWifiChip(wifi: WifiSnapshot) {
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

    private fun launchApkInstaller(apkFile: File): Boolean {
        if (!apkFile.isFile) return false
        return try {
            val uri = FileProvider.getUriForFile(this, "${packageName}.fileprovider", apkFile)
            val intent = Intent(Intent.ACTION_VIEW).apply {
                setDataAndType(uri, "application/vnd.android.package-archive")
                addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
                addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            }
            startActivity(intent)
            true
        } catch (_: Exception) {
            false
        }
    }

    private fun isSafeToPromptInstall(): Boolean {
        if (checkinInFlight || isLoginScreen || isFinishing || isDestroyed) return false
        if (lastTodayOutcome?.needsPin == true) return false
        return true
    }

    private fun maybePromptStagedApk() {
        val apk = readyStagedApk ?: return
        val ver = readyStagedVersion
        if (ver.isBlank() || updateBannerDismissed || !apk.isFile) return
        if (!isSafeToPromptInstall()) return
        if (autoPromptedVersion == ver) return
        if (packageManager.canRequestPackageInstalls()) {
            autoPromptedVersion = ver
            launchApkInstaller(apk)
        }
    }

    private fun showUpdateBanner(upd: ReleaseUpdate, autoStart: Boolean = false) {
        updateBannerDismissed = false
        updateBannerSlot.removeAllViews()
        val bar = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            background = roundedBg(cSuccessBg, 16, cSuccessBorder, 1)
            setPadding(dp(14), dp(10), dp(12), dp(10))
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT
            ).apply { bottomMargin = dp(12) }
        }

        val topRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT
            )
        }

        val copyCol = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f).apply {
                marginEnd = dp(8)
            }
        }
        val titleTv = TextView(this).apply {
            text = "v${upd.version} available"
            setTextColor(cSuccessFg)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
            setTypeface(null, Typeface.BOLD)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
        }
        val noteTv = TextView(this).apply {
            text = "Login stays saved"
            setTextColor(cMuted)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11.5f)
            maxLines = 2
            ellipsize = TextUtils.TruncateAt.END
        }
        copyCol.addView(titleTv)
        copyCol.addView(noteTv)

        val pctPill = makePill("0%", cSurface, cSuccessFg).apply {
            visibility = View.GONE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            setPadding(dp(10), dp(4), dp(10), dp(4))
        }

        val laterTv = TextView(this).apply {
            text = "Later"
            gravity = Gravity.CENTER
            minHeight = dp(44)
            setTextColor(cMuted)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f)
            setPadding(dp(10), dp(8), dp(10), dp(8))
            attachApplePressScale(this)
            setOnClickListener {
                if (updateInProgress) return@setOnClickListener
                updateBannerDismissed = true
                clearPendingInstallRefs()
                if (reducedMotion) {
                    updateBannerSlot.removeAllViews()
                    updateBannerSlot.visibility = View.GONE
                } else {
                    bar.animate().alpha(0f).translationY(-dp(6).toFloat()).setDuration(170)
                        .setInterpolator(appleEaseOut)
                        .withEndAction {
                            if (updateBannerDismissed && !isFinishing && !isDestroyed) {
                                updateBannerSlot.removeAllViews()
                                updateBannerSlot.visibility = View.GONE
                            }
                        }.start()
                }
            }
        }

        val progTrack = ProgressBar(this, null, android.R.attr.progressBarStyleHorizontal).apply {
            max = 1000
            progress = 0
            isIndeterminate = false
            visibility = View.GONE
            progressDrawable = ContextCompat.getDrawable(this@MainActivity, R.drawable.update_progress_pill)
            progressTintList = ColorStateList.valueOf(cAccentText)
            progressBackgroundTintList = ColorStateList.valueOf(cTrackBg)
            indeterminateTintList = ColorStateList.valueOf(cAccentText)
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                dp(6)
            ).apply { topMargin = dp(9) }
        }

        var progAnim: ObjectAnimator? = null
        fun setSmoothProgress(target: Int) {
            val clamped = target.coerceIn(0, 1000)
            if (reducedMotion) {
                progTrack.progress = clamped
                return
            }
            progAnim?.cancel()
            progAnim = ObjectAnimator.ofInt(progTrack, "progress", progTrack.progress, clamped).apply {
                duration = 140L
                interpolator = appleEaseOut
                start()
            }
        }

        lateinit var btn: Button
        fun startInAppUpdate(autoMode: Boolean = false) {
            if (updateInProgress) return
            if (!upd.isDirectApk) {
                if (!autoMode) {
                    try {
                        startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(upd.downloadUrl)))
                    } catch (_: Exception) {
                    }
                }
                return
            }
            updateInProgress = true
            bar.background = roundedBg(cSuccessBg, 16, cSuccessBorder, 1)
            titleTv.setTextColor(cSuccessFg)
            titleTv.text = "Preparing v${upd.version}…"
            noteTv.text = if (autoMode) "Downloading automatically…" else "Connecting to GitHub…"
            btn.visibility = View.GONE
            laterTv.visibility = View.GONE
            pctPill.visibility = View.VISIBLE
            pctPill.text = "…"
            progAnim?.cancel()
            progAnim = null
            progTrack.visibility = View.VISIBLE
            progTrack.isIndeterminate = false
            progTrack.progress = 0
            progTrack.isIndeterminate = true

            val ver = currentVersionName()
            runBg {
                try {
                    val updatesDir = File(cacheDir, "updates").apply { mkdirs() }
                    val destApk = File(updatesDir, "XMUM-Attendance-${upd.version}.apk")
                    val downloaded = if (UpdateChecker.verifyApkFile(destApk, upd.expectedSha256)) {
                        destApk
                    } else {
                        UpdateChecker.downloadApk(
                            url = upd.downloadUrl,
                            destFile = destApk,
                            currentVersion = ver,
                            expectedSha256 = upd.expectedSha256
                        ) { p ->
                            safeUi {
                                titleTv.text = "Downloading v${upd.version}"
                                noteTv.text = UpdateChecker.formatDownloadDetail(p)
                                if (p.progress != null) {
                                    progTrack.isIndeterminate = false
                                    val pctInt = kotlin.math.round(p.progress * 100f).toInt().coerceIn(0, 100)
                                    pctPill.text = "$pctInt%"
                                    setSmoothProgress((p.progress * 1000f).toInt())
                                } else {
                                    progAnim?.cancel()
                                    progAnim = null
                                    progTrack.isIndeterminate = true
                                    pctPill.text = "…"
                                }
                            }
                        }.also {
                            updatesDir.listFiles()?.forEach { f ->
                                if (f.name.endsWith(".apk") && f.name != destApk.name) {
                                    f.delete()
                                }
                            }
                        }
                    }
                    getSharedPreferences("xmum_att_ui", MODE_PRIVATE).edit()
                        .remove("auto_upd_failed_ver")
                        .remove("auto_upd_failed_ts")
                        .apply()
                    safeUi {
                        updateInProgress = false
                        readyStagedApk = downloaded
                        readyStagedVersion = upd.version
                        progAnim?.cancel()
                        progAnim = null
                        progTrack.isIndeterminate = false
                        progTrack.progress = 1000
                        progTrack.visibility = View.GONE
                        pctPill.visibility = View.GONE
                        laterTv.visibility = View.VISIBLE
                        if (packageManager.canRequestPackageInstalls()) {
                            titleTv.text = "v${upd.version} ready to install"
                            noteTv.text = if (isSafeToPromptInstall()) {
                                "Confirm update in Android installer"
                            } else {
                                "Will open installer after check-in"
                            }
                            btn.text = "Install"
                            btn.visibility = View.VISIBLE
                            btn.setOnClickListener {
                                if (downloaded.isFile) {
                                    autoPromptedVersion = upd.version
                                    launchApkInstaller(downloaded)
                                } else {
                                    startInAppUpdate(autoMode = false)
                                }
                            }
                            if (!autoMode) {
                                autoPromptedVersion = upd.version
                                launchApkInstaller(downloaded)
                            } else {
                                maybePromptStagedApk()
                            }
                        } else {
                            pendingInstallApk = downloaded
                            pendingInstallBtn = btn
                            pendingInstallTitle = titleTv
                            pendingInstallNote = noteTv
                            titleTv.text = "v${upd.version} downloaded"
                            noteTv.text = "Allow XMUM Attendance to install updates"
                            btn.text = "Allow"
                            btn.visibility = View.VISIBLE
                            val openSettings = {
                                try {
                                    startActivity(
                                        Intent(
                                            Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                                            Uri.parse("package:$packageName")
                                        )
                                    )
                                } catch (_: Exception) {
                                }
                            }
                            btn.setOnClickListener { openSettings() }
                            if (!autoMode) {
                                openSettings()
                            }
                        }
                    }
                } catch (exc: Exception) {
                    val interrupted = Thread.currentThread().isInterrupted || isFinishing || isDestroyed
                    if (autoMode && !interrupted && !UpdateChecker.isTransientNetworkError(exc)) {
                        getSharedPreferences("xmum_att_ui", MODE_PRIVATE).edit()
                            .putString("auto_upd_failed_ver", upd.version)
                            .putLong("auto_upd_failed_ts", System.currentTimeMillis())
                            .apply()
                    }
                    val friendlyErr = UpdateChecker.formatUpdateError(exc)
                    safeUi {
                        updateInProgress = false
                        progAnim?.cancel()
                        progAnim = null
                        progTrack.visibility = View.GONE
                        pctPill.visibility = View.GONE
                        laterTv.visibility = View.VISIBLE
                        btn.visibility = View.VISIBLE
                        if (autoMode) {
                            bar.background = roundedBg(cSuccessBg, 16, cSuccessBorder, 1)
                            titleTv.setTextColor(cSuccessFg)
                            titleTv.text = "v${upd.version} available"
                            noteTv.text = "Login stays saved"
                            btn.text = "Update"
                            btn.setOnClickListener { startInAppUpdate(autoMode = false) }
                        } else {
                            bar.background = roundedBg(cDangerBg, 16, cDangerBorder, 1)
                            titleTv.setTextColor(cDangerFg)
                            titleTv.text = "Update failed"
                            noteTv.text = friendlyErr
                            btn.text = "Retry"
                            btn.setOnClickListener { startInAppUpdate(autoMode = false) }
                        }
                    }
                }
            }
        }

        btn = makeButton("Update", primary = true) {
            startInAppUpdate(autoMode = false)
        }.apply {
            setPadding(dp(14), 0, dp(14), 0)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f)
            layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, dp(40))
        }

        topRow.addView(copyCol)
        topRow.addView(laterTv)
        topRow.addView(btn)
        topRow.addView(pctPill)
        bar.addView(topRow)
        bar.addView(progTrack)

        updateBannerSlot.addView(bar)
        updateBannerSlot.visibility = View.VISIBLE
        if (!reducedMotion) {
            bar.alpha = 0f
            bar.translationY = -dp(6).toFloat()
            bar.animate().alpha(1f).translationY(0f).setDuration(240)
                .setInterpolator(appleEaseOut).start()
        }
        if (autoStart && upd.isDirectApk) {
            startInAppUpdate(autoMode = true)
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

    private fun makeButton(label: String, primary: Boolean, onClick: () -> Unit): Button {
        return Button(this).apply {
            text = label
            isAllCaps = false
            stateListAnimator = null
            minWidth = 0
            minimumWidth = 0
            minHeight = 0
            minimumHeight = 0
            gravity = Gravity.CENTER
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
            includeFontPadding = false
            setTextColor(if (primary) Color.WHITE else cText)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
            setTypeface(null, Typeface.BOLD)
            background = roundedBg(if (primary) cPrimary else cSecBg, 22)
            setPadding(dp(14), dp(8), dp(14), dp(8))
            attachApplePressScale(this)
            setOnClickListener { onClick() }
        }
    }

    private fun makePill(label: String, bg: Int, fg: Int): TextView {
        return TextView(this).apply {
            text = label
            gravity = Gravity.CENTER
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
            includeFontPadding = false
            setTextColor(fg)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            setTypeface(null, Typeface.BOLD)
            background = roundedBg(bg, 999)
            setPadding(dp(10), dp(5), dp(10), dp(5))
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
        if (isLoginScreen || credStore.load() == null || Build.VERSION.SDK_INT < Build.VERSION_CODES.O) {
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
                renderTodayOutcome(lastTodayOutcome!!, active, RoomApManager.readCurrentWifiInfo(this), lastTodayApMatch)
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

        if (loginCanGoBack) {
            val topBar = LinearLayout(this).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT
                ).apply { bottomMargin = dp(6) }
            }
            val backBtn = TextView(this).apply {
                text = "‹ Back"
                gravity = Gravity.CENTER
                minHeight = dp(40)
                setTextColor(cAccentText)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
                setTypeface(null, Typeface.BOLD)
                setPadding(dp(12), dp(6), dp(14), dp(6))
                background = roundedBg(cSuccessBg, 999)
                attachApplePressScale(this)
                setOnClickListener { restoreFromLoginScreen() }
            }
            topBar.addView(backBtn)
            cardContainer.addView(topBar)
        }

        val defaultHeading = when {
            cleanPrefill.isNotEmpty() -> "Update password"
            useChooser && loginCanGoBack -> "Accounts"
            useChooser -> "Choose account"
            else -> "Sign in"
        }
        val defaultSubtitle = when {
            cleanPrefill.isNotEmpty() -> cleanPrefill
            useChooser && loginCanGoBack -> "Switch, add, or remove saved accounts"
            useChooser -> "Select an account to sign in"
            else -> "Login credentials · Saved locally"
        }

        val headView = TextView(this).apply {
            text = defaultHeading
            setTextColor(cText)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 20f)
            setTypeface(Typeface.DEFAULT_BOLD)
            letterSpacing = -0.025f
        }
        val subView = TextView(this).apply {
            text = defaultSubtitle
            setTextColor(cMuted)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            setPadding(0, dp(4), 0, dp(14))
        }
        cardContainer.addView(headView)
        cardContainer.addView(subView)

        val formWrap = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            visibility = if (useChooser) View.GONE else View.VISIBLE
        }
        var addAccountBtn: Button? = null

        lateinit var saveBtn: Button
        val userInput = EditText(this).apply {
            hint = "CST2309001"
            setHintTextColor(cSubtle)
            setText(cleanPrefill)
            isSingleLine = true
            typeface = Typeface.DEFAULT
            imeOptions = EditorInfo.IME_ACTION_NEXT
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_CAP_CHARACTERS or InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS
            background = roundedBg(cSurface, 12, cInputBorder, 1)
            setPadding(dp(14), dp(12), dp(14), dp(12))
            setTextColor(cText)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT
            ).apply { bottomMargin = dp(12) }
            setOnFocusChangeListener { v, hasFocus ->
                v.background = roundedBg(cSurface, 12, if (hasFocus) cAccentText else cInputBorder, if (hasFocus) 2 else 1)
            }
        }
        val passWrap = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            background = roundedBg(cSurface, 12, cInputBorder, 1)
            setPadding(dp(14), dp(2), dp(8), dp(2))
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT
            ).apply { bottomMargin = dp(8) }
        }
        var passVisible = false
        val passInput = EditText(this).apply {
            hint = "Enter password"
            setHintTextColor(cSubtle)
            isSingleLine = true
            typeface = Typeface.DEFAULT
            imeOptions = EditorInfo.IME_ACTION_DONE
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
            background = null
            setPadding(0, dp(10), dp(8), dp(10))
            setTextColor(cText)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
            layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)
            setOnFocusChangeListener { _, hasFocus ->
                passWrap.background = roundedBg(cSurface, 12, if (hasFocus) cAccentText else cInputBorder, if (hasFocus) 2 else 1)
            }
            setOnEditorActionListener { _, actionId, _ ->
                if (actionId == EditorInfo.IME_ACTION_DONE || actionId == EditorInfo.IME_ACTION_GO) {
                    saveBtn.performClick()
                    true
                } else {
                    false
                }
            }
        }
        userInput.setOnEditorActionListener { _, actionId, _ ->
            if (actionId == EditorInfo.IME_ACTION_NEXT) {
                passInput.requestFocus()
                true
            } else {
                false
            }
        }
        val togglePass = TextView(this).apply {
            text = "Show"
            contentDescription = "Show password"
            gravity = Gravity.CENTER
            minHeight = dp(44)
            setTextColor(cAccentText)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            setTypeface(null, Typeface.BOLD)
            setPadding(dp(10), dp(8), dp(6), dp(8))
            attachApplePressScale(this)
            setOnClickListener {
                passVisible = !passVisible
                passInput.inputType = if (passVisible) {
                    InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_VISIBLE_PASSWORD
                } else {
                    InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
                }
                passInput.typeface = Typeface.DEFAULT
                passInput.setSelection(passInput.text?.length ?: 0)
                text = if (passVisible) "Hide" else "Show"
                contentDescription = if (passVisible) "Hide password" else "Show password"
            }
        }
        passWrap.addView(passInput)
        passWrap.addView(togglePass)

        val errView = TextView(this).apply {
            text = errorMessage
            setTextColor(cDangerFg)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            visibility = if (errorMessage.isNotEmpty()) View.VISIBLE else View.GONE
            setPadding(0, dp(2), 0, dp(10))
        }

        fun revealForm(prefill: String, focusPassword: Boolean) {
            formWrap.visibility = View.VISIBLE
            addAccountBtn?.visibility = View.GONE
            userInput.setText(prefill)
            passInput.setText("")
            errView.text = ""
            errView.visibility = View.GONE
            if (prefill.isNotEmpty()) {
                headView.text = "Update password"
                subView.text = "Enter the updated password for $prefill"
            } else if (useChooser) {
                headView.text = "Add account"
                subView.text = "Login credentials · Saved locally"
            }
            val targetField = if (focusPassword) passInput else userInput
            targetField.requestFocus()
            formWrap.post {
                val targetY = cardShell.top + cardContainer.top + formWrap.top
                if (reducedMotion) mainScroll.scrollTo(0, targetY) else mainScroll.smoothScrollTo(0, targetY)
                try {
                    val imm = getSystemService(INPUT_METHOD_SERVICE) as? InputMethodManager
                    imm?.showSoftInput(targetField, InputMethodManager.SHOW_IMPLICIT)
                } catch (_: Exception) {
                }
            }
        }

        val savedSection = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            if (!useChooser) {
                setPadding(0, dp(14), 0, 0)
            }
        }
        if (accounts.isNotEmpty()) {
            if (!useChooser) {
                savedSection.addView(View(this).apply {
                    setBackgroundColor(cDivider)
                    layoutParams = LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.MATCH_PARENT,
                        dp(1)
                    ).apply { bottomMargin = dp(12) }
                })
                savedSection.addView(TextView(this).apply {
                    text = "Saved accounts"
                    setTextColor(cSubtle)
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
                    setTypeface(null, Typeface.BOLD)
                    setPadding(0, 0, 0, dp(8))
                })
            }
            for (acct in accounts) {
                val isActive = acct == activeAcct
                val row = LinearLayout(this).apply {
                    orientation = LinearLayout.HORIZONTAL
                    gravity = Gravity.CENTER_VERTICAL
                    background = roundedBg(
                        if (isActive) cSuccessBg else cBg,
                        14,
                        if (isActive) cSuccessBorder else cBorder,
                        1
                    )
                    setPadding(dp(12), dp(8), dp(8), dp(8))
                    layoutParams = LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.MATCH_PARENT,
                        ViewGroup.LayoutParams.WRAP_CONTENT
                    ).apply { bottomMargin = dp(8) }
                }
                val leftTap = LinearLayout(this).apply {
                    orientation = LinearLayout.HORIZONTAL
                    gravity = Gravity.CENTER_VERTICAL
                    layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f).apply {
                        marginEnd = dp(6)
                    }
                    setPadding(0, dp(4), 0, dp(4))
                    attachApplePressScale(this)
                    setOnClickListener {
                        if (credStore.switchTo(acct) != null) {
                            loginCanGoBack = false
                            loginPrevUser = ""
                            syncBackHandler()
                            resetSessionCaches()
                            headerMeta.text = "v${currentVersionName()} · $acct"
                            runCheckinFlow()
                        } else {
                            revealForm(acct, focusPassword = true)
                            errView.text = "Saved credentials could not be unlocked — re-enter password."
                            errView.visibility = View.VISIBLE
                        }
                    }
                }
                leftTap.addView(TextView(this).apply {
                    text = acct
                    fontFeatureSettings = "tnum"
                    setTextColor(cText)
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
                    setTypeface(null, Typeface.BOLD)
                    maxLines = 1
                    ellipsize = TextUtils.TruncateAt.END
                    layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)
                })
                if (isActive) {
                    leftTap.addView(makePill("Active", cSurface, cSuccessFg).apply {
                        setTextSize(TypedValue.COMPLEX_UNIT_SP, 10.5f)
                        setPadding(dp(7), dp(3), dp(7), dp(3))
                        layoutParams = LinearLayout.LayoutParams(
                            ViewGroup.LayoutParams.WRAP_CONTENT,
                            ViewGroup.LayoutParams.WRAP_CONTENT
                        ).apply { marginStart = dp(6) }
                    })
                }
                val editBtn = makeButton("Edit", primary = false) {
                    revealForm(acct, focusPassword = true)
                }.apply {
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
                    setPadding(dp(11), 0, dp(11), 0)
                    background = roundedBg(cSurface, 999, cBorder, 1)
                    layoutParams = LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.WRAP_CONTENT,
                        dp(38)
                    ).apply { marginEnd = dp(6) }
                }
                val delBtn = makeButton("Delete", primary = false) {
                    showTrackedDialog(
                        AlertDialog.Builder(this)
                            .setTitle("Delete account")
                            .setMessage("Remove $acct and its saved credentials from this device?")
                            .setPositiveButton("Delete") { _, _ ->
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
                            }
                            .setNegativeButton("Cancel", null)
                            .create()
                    )
                }.apply {
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
                    setTextColor(cDangerFg)
                    setPadding(dp(11), 0, dp(11), 0)
                    background = roundedBg(cDangerBg, 999, cDangerBorder, 1)
                    layoutParams = LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.WRAP_CONTENT,
                        dp(38)
                    )
                }
                row.addView(leftTap)
                row.addView(editBtn)
                row.addView(delBtn)
                savedSection.addView(row)
            }
            if (useChooser) {
                addAccountBtn = makeButton("+ Add another account", primary = false) {
                    revealForm("", focusPassword = false)
                }.apply {
                    setPadding(dp(14), 0, dp(14), 0)
                    layoutParams = LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.MATCH_PARENT,
                        dp(44)
                    ).apply { topMargin = dp(4) }
                }
                savedSection.addView(addAccountBtn)
            }
        }

        if (useChooser) {
            formWrap.addView(View(this).apply {
                setBackgroundColor(cDivider)
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    dp(1)
                ).apply {
                    topMargin = dp(12)
                    bottomMargin = dp(12)
                }
            })
        }
        formWrap.addView(TextView(this).apply {
            text = "Student ID"
            setTextColor(cText)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            setTypeface(null, Typeface.BOLD)
            setPadding(0, 0, 0, dp(6))
        })
        formWrap.addView(userInput)
        formWrap.addView(TextView(this).apply {
            text = "Password"
            setTextColor(cText)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            setTypeface(null, Typeface.BOLD)
            setPadding(0, 0, 0, dp(6))
        })
        formWrap.addView(passWrap)
        formWrap.addView(errView)

        val btnRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT
            ).apply { topMargin = dp(4) }
        }
        if (useChooser) {
            btnRow.addView(makeButton("Cancel", primary = false) {
                formWrap.visibility = View.GONE
                addAccountBtn?.visibility = View.VISIBLE
                userInput.setText("")
                passInput.setText("")
                errView.text = ""
                errView.visibility = View.GONE
                headView.text = defaultHeading
                subView.text = defaultSubtitle
            }.apply {
                setPadding(dp(16), 0, dp(16), 0)
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.WRAP_CONTENT,
                    dp(46)
                ).apply { marginEnd = dp(8) }
            })
        }
        saveBtn = makeButton("Save & Check In", primary = true) {
            val u = userInput.text.toString().trim().uppercase()
            val p = passInput.text.toString()
            if (u.isEmpty() || p.isEmpty()) {
                errView.text = "Enter Student ID and password."
                errView.visibility = View.VISIBLE
                return@makeButton
            }
            if (!credStore.save(u, p)) {
                errView.text = "Could not securely save credentials. Please try again."
                errView.visibility = View.VISIBLE
                return@makeButton
            }
            loginCanGoBack = false
            loginPrevUser = ""
            syncBackHandler()
            resetSessionCaches()
            headerMeta.text = "v${currentVersionName()} · $u"
            runCheckinFlow()
        }.apply {
            setPadding(dp(14), 0, dp(14), 0)
            layoutParams = LinearLayout.LayoutParams(0, dp(46), 1f)
        }
        btnRow.addView(saveBtn)
        formWrap.addView(btnRow)

        if (useChooser) {
            cardContainer.addView(savedSection)
            cardContainer.addView(formWrap)
        } else {
            cardContainer.addView(formWrap)
            if (accounts.isNotEmpty()) cardContainer.addView(savedSection)
        }
        animateContentReveal(cardContainer)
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
                    if (isLoginScreen || checkinInFlight) return@safeUi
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
            renderTodayOutcome(lastTodayOutcome!!, user, RoomApManager.readCurrentWifiInfo(this), lastTodayApMatch)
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

    private fun toneColors(tone: String): Pair<Int, Int> = when (tone) {
        "success" -> Pair(cSuccessBg, cSuccessFg)
        "warn" -> Pair(cWarnBg, cWarnFg)
        "danger" -> Pair(cDangerBg, cDangerFg)
        "info" -> Pair(cInfoBg, cInfoFg)
        else -> Pair(cNeutralBg, cNeutralFg)
    }

    private fun renderStatsScreen(summary: AttendanceSummary, animate: Boolean = true) {
        segContainer.visibility = View.VISIBLE
        cardContainer.removeAllViews()

        val head = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT
            ).apply { bottomMargin = dp(10) }
        }
        val wkTag = calendarCache?.currentWeek?.let { " · W$it" }.orEmpty()
        val semText = TextView(this).apply {
            text = "${summary.semesterId.ifBlank { "Semester" }}$wkTag · ${summary.thresholdPercent}% min"
            fontFeatureSettings = "tnum"
            setTextColor(cText)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            setTypeface(null, Typeface.BOLD)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
            layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f).apply {
                marginEnd = dp(8)
            }
        }
        head.addView(semText)
        val avg = summary.overallRatePercent
        if (avg != null) {
            val tone = when {
                avg < summary.thresholdPercent -> "danger"
                avg < 85 -> "warn"
                else -> "success"
            }
            val (bg, fg) = toneColors(tone)
            head.addView(makePill("$avg% avg", bg, fg).apply {
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.WRAP_CONTENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT
                ).apply { marginEnd = dp(2) }
            })
        }
        val refreshBtn = makeIconButton(R.drawable.ic_refresh, "Refresh attendance stats") {
            loadStatsTab(forceRefresh = true)
        }
        head.addView(refreshBtn)
        cardContainer.addView(head)

        if (summary.courses.isEmpty()) {
            cardContainer.addView(TextView(this).apply {
                text = "No attendance records yet"
                gravity = Gravity.CENTER
                setTextColor(cMuted)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT
                )
                setPadding(0, dp(56), 0, dp(64))
            })
        } else {
            summary.courses.forEachIndexed { idx, c ->
                if (idx > 0) {
                    cardContainer.addView(View(this).apply {
                        setBackgroundColor(cDivider)
                        layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(1))
                    })
                }
                val item = LinearLayout(this).apply {
                    orientation = LinearLayout.VERTICAL
                    setPadding(0, dp(10), 0, dp(10))
                }
                val top = LinearLayout(this).apply {
                    orientation = LinearLayout.HORIZONTAL
                    gravity = Gravity.CENTER_VERTICAL
                }
                top.addView(TextView(this).apply {
                    text = c.title
                    setTextColor(cText)
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
                    setTypeface(null, Typeface.BOLD)
                    maxLines = 1
                    ellipsize = TextUtils.TruncateAt.END
                    layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f).apply {
                        marginEnd = dp(8)
                    }
                })
                val (_, rateFg) = toneColors(c.rateTone)
                top.addView(TextView(this).apply {
                    text = c.rateLabel
                    fontFeatureSettings = "tnum"
                    setTextColor(rateFg)
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
                    setTypeface(null, Typeface.BOLD)
                    layoutParams = LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.WRAP_CONTENT,
                        ViewGroup.LayoutParams.WRAP_CONTENT
                    ).apply { marginEnd = dp(8) }
                })
                val (skipBg, skipFg) = toneColors(c.skipTone)
                top.addView(makePill(c.skipLabel, skipBg, skipFg))
                item.addView(top)

                // Progress bar with 80% threshold marker
                val barWrap = FrameLayout(this).apply {
                    layoutParams = LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.MATCH_PARENT,
                        dp(9)
                    ).apply {
                        topMargin = dp(6)
                        bottomMargin = dp(4)
                    }
                }
                val track = View(this).apply {
                    background = roundedBg(cPlatter, 999)
                    layoutParams = FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(5)).apply {
                        gravity = Gravity.CENTER_VERTICAL
                    }
                }
                val pct = (c.ratePercent ?: 0).coerceIn(0, 100)
                val fillColor = when (c.rateTone) {
                    "danger" -> cDangerFg
                    "warn" -> cWarnFill
                    "success" -> cAccentText
                    else -> cSubtle
                }
                val fill = View(this).apply {
                    background = roundedBg(fillColor, 999)
                    layoutParams = FrameLayout.LayoutParams(0, dp(5)).apply {
                        gravity = Gravity.CENTER_VERTICAL
                    }
                }
                val tick = View(this).apply {
                    background = roundedBg(cTickColor, 2)
                    layoutParams = FrameLayout.LayoutParams(dp(2), dp(9))
                }
                barWrap.addView(track)
                barWrap.addView(fill)
                barWrap.addView(tick)
                fun updateBarMetrics(w: Int) {
                    if (w <= 0) return
                    val lp = fill.layoutParams as FrameLayout.LayoutParams
                    val targetW = (w * pct) / 100
                    if (lp.width != targetW || fill.width != targetW) {
                        lp.width = targetW
                        fill.layoutParams = lp
                    }
                    tick.translationX = (w * summary.thresholdPercent / 100f) - dp(1)
                }
                barWrap.addOnLayoutChangeListener { _, left, _, right, _, oldLeft, _, oldRight, _ ->
                    val w = right - left
                    if (w > 0 && w != (oldRight - oldLeft)) {
                        barWrap.post { updateBarMetrics(barWrap.width) }
                    }
                }
                barWrap.post { updateBarMetrics(barWrap.width) }
                item.addView(barWrap)

                item.addView(TextView(this).apply {
                    text = c.meta
                    fontFeatureSettings = "tnum"
                    setTextColor(cMuted)
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 11.5f)
                })
                cardContainer.addView(item)
            }
        }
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
                    dayOffset == 0L && cls.isOpenForStudent -> Triple("Open", cWarnBg, cWarnFg)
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
