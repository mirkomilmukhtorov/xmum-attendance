package com.xmum.attendance

import android.animation.ObjectAnimator
import android.content.Context
import android.content.Intent
import android.content.res.ColorStateList
import android.graphics.Typeface
import android.net.Uri
import android.provider.Settings
import android.text.TextUtils
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.widget.Button
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.TextView
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.core.content.FileProvider
import java.io.File

/** Manages the in-app APK updater banner, smooth download progress, and FileProvider install handoff. */
internal class UpdateBannerController(
    private val activity: AppCompatActivity,
    private val slot: LinearLayout,
    private val ui: UiFactory,
    private val currentVersion: () -> String,
    private val isSafeToPromptInstall: () -> Boolean,
    private val runBg: (() -> Unit) -> Unit,
    private val safeUi: (() -> Unit) -> Unit,
) {
    private var pendingInstallApk: File? = null
    private var pendingInstallBtn: Button? = null
    private var pendingInstallTitle: TextView? = null
    private var pendingInstallNote: TextView? = null
    private var readyStagedApk: File? = null
    private var readyStagedVersion: String = ""
    private var autoPromptedVersion: String = ""
    private var updateInProgress = false
    private var updateBannerDismissed = false

    fun clearPendingRefs() {
        pendingInstallApk = null
        pendingInstallBtn = null
        pendingInstallTitle = null
        pendingInstallNote = null
    }

    fun onResume() {
        val apk = pendingInstallApk
        if (!updateBannerDismissed && apk != null && apk.isFile && activity.packageManager.canRequestPackageInstalls()) {
            val btnRef = pendingInstallBtn
            val titleRef = pendingInstallTitle
            val noteRef = pendingInstallNote
            clearPendingRefs()
            val verLabel = readyStagedVersion.ifBlank { "Update" }
            titleRef?.text = if (readyStagedVersion.isNotBlank()) "v$verLabel ready to install" else "Update ready to install"
            btnRef?.apply {
                text = "Install"
                setOnClickListener {
                    if (apk.isFile) {
                        if (launchApkInstaller(apk)) {
                            autoPromptedVersion = readyStagedVersion
                            noteRef?.text = "Confirm update in Android installer"
                        } else {
                            noteRef?.text = "Could not open installer — tap Install to retry"
                        }
                    }
                }
            }
            if (launchApkInstaller(apk)) {
                autoPromptedVersion = readyStagedVersion
                noteRef?.text = "Confirm update in Android installer"
            } else {
                noteRef?.text = "Could not open installer — tap Install to retry"
            }
        }
    }

    fun maybePromptStagedApk() {
        val apk = readyStagedApk ?: return
        val ver = readyStagedVersion
        if (ver.isBlank() || updateBannerDismissed || !apk.isFile) return
        if (!isSafeToPromptInstall()) return
        if (autoPromptedVersion == ver) return
        if (activity.packageManager.canRequestPackageInstalls()) {
            if (launchApkInstaller(apk)) {
                autoPromptedVersion = ver
            }
        }
    }

    private fun openReleaseBrowser(url: String) {
        if (!UpdateChecker.isAllowedDownloadUrl(url)) return
        try {
            activity.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(url)))
        } catch (_: Exception) {
        }
    }

    private fun launchApkInstaller(apkFile: File): Boolean {
        if (!apkFile.isFile) return false
        return try {
            val uri = FileProvider.getUriForFile(activity, "${activity.packageName}.fileprovider", apkFile)
            val intent = Intent(Intent.ACTION_VIEW).apply {
                setDataAndType(uri, "application/vnd.android.package-archive")
                addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
                addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            }
            activity.startActivity(intent)
            true
        } catch (_: Exception) {
            false
        }
    }

    fun show(upd: ReleaseUpdate, autoStart: Boolean = false) {
        val p = ui.palette
        updateBannerDismissed = false
        slot.removeAllViews()
        val bar = LinearLayout(activity).apply {
            orientation = LinearLayout.VERTICAL
            background = ui.roundedBg(p.successBg, 16, p.successBorder, 1)
            setPadding(ui.dp(14), ui.dp(10), ui.dp(12), ui.dp(10))
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT
            ).apply { bottomMargin = ui.dp(12) }
        }

        val topRow = LinearLayout(activity).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT
            )
        }

        val copyCol = LinearLayout(activity).apply {
            orientation = LinearLayout.VERTICAL
            layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f).apply {
                marginEnd = ui.dp(8)
            }
        }
        val titleTv = TextView(activity).apply {
            text = "v${upd.version} available"
            setTextColor(p.successFg)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
            setTypeface(null, Typeface.BOLD)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
        }
        val noteTv = TextView(activity).apply {
            text = "Login stays saved"
            setTextColor(p.muted)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11.5f)
            maxLines = 2
            ellipsize = TextUtils.TruncateAt.END
        }
        copyCol.addView(titleTv)
        copyCol.addView(noteTv)

        val pctPill = ui.makePill("0%", p.surface, p.successFg).apply {
            visibility = View.GONE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            setPadding(ui.dp(10), ui.dp(4), ui.dp(10), ui.dp(4))
        }

        val laterTv = TextView(activity).apply {
            text = "Later"
            gravity = Gravity.CENTER
            minHeight = ui.dp(44)
            setTextColor(p.muted)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f)
            setPadding(ui.dp(10), ui.dp(8), ui.dp(10), ui.dp(8))
            ui.attachApplePressScale(this)
            setOnClickListener {
                if (updateInProgress) return@setOnClickListener
                updateBannerDismissed = true
                clearPendingRefs()
                if (ui.isReducedMotion()) {
                    slot.removeAllViews()
                    slot.visibility = View.GONE
                } else {
                    bar.animate().alpha(0f).translationY(-ui.dp(6).toFloat()).setDuration(170)
                        .setInterpolator(ui.appleEaseOut)
                        .withEndAction {
                            if (updateBannerDismissed && !activity.isFinishing && !activity.isDestroyed) {
                                slot.removeAllViews()
                                slot.visibility = View.GONE
                            }
                        }.start()
                }
            }
        }

        val progTrack = ProgressBar(activity, null, android.R.attr.progressBarStyleHorizontal).apply {
            max = 1000
            progress = 0
            isIndeterminate = false
            visibility = View.GONE
            progressDrawable = ContextCompat.getDrawable(activity, R.drawable.update_progress_pill)
            progressTintList = ColorStateList.valueOf(p.accentText)
            progressBackgroundTintList = ColorStateList.valueOf(p.trackBg)
            indeterminateTintList = ColorStateList.valueOf(p.accentText)
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ui.dp(6)
            ).apply { topMargin = ui.dp(9) }
        }

        var progAnim: ObjectAnimator? = null
        fun setSmoothProgress(target: Int) {
            val clamped = target.coerceIn(0, 1000)
            if (ui.isReducedMotion()) {
                progTrack.progress = clamped
                return
            }
            progAnim?.cancel()
            progAnim = ObjectAnimator.ofInt(progTrack, "progress", progTrack.progress, clamped).apply {
                duration = 140L
                interpolator = ui.appleEaseOut
                start()
            }
        }

        lateinit var btn: Button
        fun startInAppUpdate(autoMode: Boolean = false) {
            if (updateInProgress) return
            if (!upd.isDirectApk) {
                if (!autoMode) {
                    openReleaseBrowser(upd.downloadUrl)
                }
                return
            }
            updateInProgress = true
            bar.background = ui.roundedBg(p.successBg, 16, p.successBorder, 1)
            titleTv.setTextColor(p.successFg)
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

            val ver = currentVersion()
            runBg {
                try {
                    val updatesDir = File(activity.cacheDir, "updates").apply { mkdirs() }
                    val destApk = File(updatesDir, "XMUM-Attendance-${upd.version}.apk")
                    val downloaded = if (UpdateChecker.verifyApkFile(destApk, upd.expectedSha256)) {
                        destApk
                    } else {
                        UpdateChecker.downloadApk(
                            url = upd.downloadUrl,
                            destFile = destApk,
                            currentVersion = ver,
                            expectedSha256 = upd.expectedSha256
                        ) { prog ->
                            safeUi {
                                titleTv.text = "Downloading v${upd.version}"
                                noteTv.text = UpdateChecker.formatDownloadDetail(prog)
                                if (prog.progress != null) {
                                    progTrack.isIndeterminate = false
                                    val pctInt = kotlin.math.round(prog.progress * 100f).toInt().coerceIn(0, 100)
                                    pctPill.text = "$pctInt%"
                                    setSmoothProgress((prog.progress * 1000f).toInt())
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
                    activity.getSharedPreferences("xmum_att_ui", Context.MODE_PRIVATE).edit()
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
                        if (activity.packageManager.canRequestPackageInstalls()) {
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
                                    if (launchApkInstaller(downloaded)) {
                                        autoPromptedVersion = upd.version
                                        noteTv.text = "Confirm update in Android installer"
                                    } else {
                                        noteTv.text = "Could not open installer — opening browser"
                                        openReleaseBrowser(upd.downloadUrl)
                                    }
                                } else {
                                    startInAppUpdate(autoMode = false)
                                }
                            }
                            if (!autoMode) {
                                if (launchApkInstaller(downloaded)) {
                                    autoPromptedVersion = upd.version
                                } else {
                                    noteTv.text = "Could not open installer — tap Install or use browser"
                                }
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
                                    activity.startActivity(
                                        Intent(
                                            Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                                            Uri.parse("package:${activity.packageName}")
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
                    val interrupted = Thread.currentThread().isInterrupted || activity.isFinishing || activity.isDestroyed
                    if (autoMode && !interrupted && !UpdateChecker.isTransientNetworkError(exc)) {
                        activity.getSharedPreferences("xmum_att_ui", Context.MODE_PRIVATE).edit()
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
                            bar.background = ui.roundedBg(p.successBg, 16, p.successBorder, 1)
                            titleTv.setTextColor(p.successFg)
                            titleTv.text = "v${upd.version} available"
                            noteTv.text = "Login stays saved"
                            btn.text = "Update"
                            btn.setOnClickListener { startInAppUpdate(autoMode = false) }
                        } else {
                            bar.background = ui.roundedBg(p.dangerBg, 16, p.dangerBorder, 1)
                            titleTv.setTextColor(p.dangerFg)
                            titleTv.text = "Update failed"
                            noteTv.text = friendlyErr
                            btn.text = "Retry"
                            btn.setOnClickListener { startInAppUpdate(autoMode = false) }
                        }
                    }
                }
            }
        }

        btn = ui.makeButton("Update", primary = true) {
            startInAppUpdate(autoMode = false)
        }.apply {
            setPadding(ui.dp(14), 0, ui.dp(14), 0)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f)
            layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ui.dp(40))
        }

        topRow.addView(copyCol)
        topRow.addView(laterTv)
        topRow.addView(btn)
        topRow.addView(pctPill)
        bar.addView(topRow)
        bar.addView(progTrack)

        slot.addView(bar)
        slot.visibility = View.VISIBLE
        if (!ui.isReducedMotion()) {
            bar.alpha = 0f
            bar.translationY = -ui.dp(6).toFloat()
            bar.animate().alpha(1f).translationY(0f).setDuration(240)
                .setInterpolator(ui.appleEaseOut).start()
        }
        if (autoStart && upd.isDirectApk) {
            startInAppUpdate(autoMode = true)
        }
    }
}
