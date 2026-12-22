package com.xmum.attendance

import android.content.Context
import android.graphics.Typeface
import android.text.SpannableStringBuilder
import android.text.Spanned
import android.text.TextUtils
import android.text.style.ForegroundColorSpan
import android.text.style.StyleSpan
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.widget.FrameLayout
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.TextView

/** Stateless renderer for Today outcome banners, date steppers, class lists, and error cards. */
internal object ScheduleCardRenderer {

    data class Actions(
        val onStepOffset: (Long) -> Unit,
        val onCheckinClass: (settingId: String?) -> Unit,
        val onPromptPin: (courseLabel: String, settingId: String?) -> Unit,
        val onOpenWifiSettings: () -> Unit,
    )

    fun renderScheduleOnly(
        context: Context,
        container: LinearLayout,
        ui: UiFactory,
        dayOffset: Long,
        dateIso: String,
        classes: List<ClassSession>,
        calendar: AcademicCalendar?,
        actions: Actions,
        animate: Boolean = true,
    ) {
        container.removeAllViews()
        val countText = if (classes.isNotEmpty()) "${classes.size} ${if (classes.size == 1) "class" else "classes"}" else ""
        container.addView(
            buildDateStepper(
                context = context,
                ui = ui,
                dayOffset = dayOffset,
                dateIso = dateIso,
                statusText = countText,
                statusSuccess = false,
                calendar = calendar,
                classes = classes,
                onStepOffset = actions.onStepOffset,
            )
        )
        renderClassesList(context, container, ui, classes, dayOffset, actions.onCheckinClass, animate = animate)
    }

    fun renderTodayOutcome(
        context: Context,
        container: LinearLayout,
        ui: UiFactory,
        outcome: CheckinOutcome,
        apMatch: ApMatchResult?,
        calendar: AcademicCalendar?,
        actions: Actions,
        animate: Boolean = true,
    ) {
        val p = ui.palette
        container.removeAllViews()

        val idleStatus = if (outcome.status != "signed_in" && outcome.status != "already_signed_in" && outcome.status != "failed") {
            val relevant = outcome.classes.filter { it.statusCode != "2" }
            if (relevant.isNotEmpty() && relevant.all { it.isSignedIn }) "All signed in" else "No open attendance"
        } else {
            ""
        }
        container.addView(
            buildDateStepper(
                context = context,
                ui = ui,
                dayOffset = 0L,
                dateIso = outcome.dateIso,
                statusText = idleStatus,
                statusSuccess = idleStatus == "All signed in",
                calendar = calendar,
                classes = outcome.classes,
                onStepOffset = actions.onStepOffset,
            )
        )

        when (outcome.status) {
            "signed_in", "already_signed_in" -> {
                val cls = outcome.primaryClass
                val banner = LinearLayout(context).apply {
                    orientation = LinearLayout.HORIZONTAL
                    gravity = Gravity.CENTER_VERTICAL
                    background = ui.roundedBg(p.successBg, 12, p.successBorder, 1)
                    setPadding(ui.dp(12), ui.dp(10), ui.dp(12), ui.dp(10))
                    layoutParams = LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.MATCH_PARENT,
                        ViewGroup.LayoutParams.WRAP_CONTENT
                    ).apply { bottomMargin = ui.dp(10) }
                }
                val badgeWrap = FrameLayout(context).apply {
                    clipChildren = false
                    clipToPadding = false
                    layoutParams = LinearLayout.LayoutParams(ui.dp(38), ui.dp(38)).apply { marginEnd = ui.dp(10) }
                }
                val rippleRing = View(context).apply {
                    background = ui.roundedBg(0x00000000, 999, p.accentText, 2)
                    alpha = 0f
                    layoutParams = FrameLayout.LayoutParams(ui.dp(34), ui.dp(34), Gravity.CENTER)
                }
                val checkDisc = FrameLayout(context).apply {
                    background = ui.roundedBg(p.surface, 999, p.successBorder, 1)
                    layoutParams = FrameLayout.LayoutParams(ui.dp(34), ui.dp(34), Gravity.CENTER)
                    addView(ImageView(context).apply {
                        setImageResource(R.drawable.ic_check)
                        setColorFilter(p.successFg)
                        layoutParams = FrameLayout.LayoutParams(ui.dp(18), ui.dp(18), Gravity.CENTER)
                    })
                }
                badgeWrap.addView(rippleRing)
                badgeWrap.addView(checkDisc)
                val bText = LinearLayout(context).apply {
                    orientation = LinearLayout.VERTICAL
                    layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)
                }
                bText.addView(TextView(context).apply {
                    text = if (outcome.status == "signed_in") "Signed in" else "Already signed in"
                    setTextColor(p.successFg)
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 14.5f)
                    setTypeface(null, Typeface.BOLD)
                })
                if (cls != null) {
                    bText.addView(TextView(context).apply {
                        text = "${cls.title} · ${cls.roomName.ifBlank { "Campus" }}"
                        setTextColor(p.muted)
                        setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
                        setPadding(0, ui.dp(2), 0, 0)
                    })
                }
                banner.clipChildren = false
                banner.clipToPadding = false
                banner.addView(badgeWrap)
                banner.addView(bText)
                container.addView(banner)
                if (animate) {
                    ui.animateCheckinConfirmation(banner, checkDisc, rippleRing)
                }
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
                val banner = LinearLayout(context).apply {
                    orientation = LinearLayout.VERTICAL
                    background = ui.roundedBg(p.dangerBg, 12, p.dangerBorder, 1)
                    setPadding(ui.dp(14), ui.dp(12), ui.dp(14), ui.dp(12))
                    layoutParams = LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.MATCH_PARENT,
                        ViewGroup.LayoutParams.WRAP_CONTENT
                    ).apply { bottomMargin = ui.dp(12) }
                }
                banner.addView(TextView(context).apply {
                    text = if (outcome.needsPin) "PIN required" else "Sign-in failed"
                    setTextColor(p.dangerFg)
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 15.5f)
                    setTypeface(null, Typeface.BOLD)
                })
                banner.addView(TextView(context).apply {
                    text = detail
                    setTextColor(p.text)
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
                    setPadding(0, ui.dp(4), 0, ui.dp(10))
                })
                if (outcome.needsPin) {
                    banner.addView(ui.makeButton("Enter PIN", primary = true) {
                        actions.onPromptPin(outcome.primaryClass?.title ?: "Class", outcome.primaryClass?.settingId)
                    })
                } else {
                    banner.addView(ui.makeButton("Wi-Fi Settings", primary = false) {
                        actions.onOpenWifiSettings()
                    })
                }
                container.addView(banner)
            }
            else -> Unit
        }

        renderClassesList(context, container, ui, outcome.classes, 0L, actions.onCheckinClass, animate = animate)
    }

    fun renderErrorCard(
        context: Context,
        container: LinearLayout,
        ui: UiFactory,
        headline: String,
        message: String,
        showWifiButton: Boolean,
        onOpenWifiSettings: () -> Unit,
    ) {
        val p = ui.palette
        container.removeAllViews()
        container.addView(TextView(context).apply {
            text = headline
            setTextColor(p.dangerFg)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 17f)
            setTypeface(null, Typeface.BOLD)
        })
        container.addView(TextView(context).apply {
            text = message
            setTextColor(p.muted)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            setPadding(0, ui.dp(6), 0, ui.dp(14))
        })
        if (showWifiButton) {
            container.addView(ui.makeButton("Wi-Fi Settings", primary = false) { onOpenWifiSettings() })
        }
    }

    private fun buildDateStepper(
        context: Context,
        ui: UiFactory,
        dayOffset: Long,
        dateIso: String,
        statusText: String,
        statusSuccess: Boolean,
        calendar: AcademicCalendar?,
        classes: List<ClassSession>?,
        onStepOffset: (Long) -> Unit,
    ): LinearLayout {
        val p = ui.palette
        val calInfo = AttendanceClient.getDateCalendarInfo(dateIso, calendar, classes)
        val hasTodayJump = kotlin.math.abs(dayOffset) >= 2L
        val hasHoliday = calInfo.holiday.isNotBlank()
        val stackSecondRow = hasHoliday || (hasTodayJump && statusText.isNotBlank()) ||
            (calInfo.weekLabel.isNotBlank() && statusText.length > 14)

        val wrap = LinearLayout(context).apply {
            orientation = LinearLayout.VERTICAL
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT
            ).apply { bottomMargin = ui.dp(10) }
        }
        val bar = LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT
            )
        }
        val prevBtn = ui.makeIconButton(R.drawable.ic_chevron_left, "Previous day") {
            onStepOffset(dayOffset - 1L)
        }
        val dateTv = TextView(context).apply {
            text = AttendanceClient.formatCompactDate(dateIso)
            fontFeatureSettings = "tnum"
            setTextColor(p.text)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
            setTypeface(null, Typeface.BOLD)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
            setPadding(ui.dp(4), 0, ui.dp(4), 0)
        }
        val nextBtn = ui.makeIconButton(R.drawable.ic_chevron_right, "Next day") {
            onStepOffset(dayOffset + 1L)
        }
        bar.addView(prevBtn)
        bar.addView(dateTv)
        bar.addView(nextBtn)
        if (calInfo.weekLabel.isNotBlank()) {
            bar.addView(ui.makePill(calInfo.weekLabel, p.neutralBg, p.neutralFg).apply {
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
                setPadding(ui.dp(7), ui.dp(3), ui.dp(7), ui.dp(3))
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.WRAP_CONTENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT
                ).apply { marginStart = ui.dp(6) }
            })
        }
        if (hasTodayJump) {
            bar.addView(ui.makePill("Today", p.successBg, p.successFg).apply {
                contentDescription = "Jump to today"
                minHeight = ui.dp(34)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 11.5f)
                setPadding(ui.dp(10), ui.dp(4), ui.dp(10), ui.dp(4))
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.WRAP_CONTENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT
                ).apply { marginStart = ui.dp(4) }
                ui.attachApplePressScale(this)
                setOnClickListener { onStepOffset(0L) }
            })
        }
        if (!stackSecondRow && statusText.isNotBlank()) {
            val rightSlot = FrameLayout(context).apply {
                layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f).apply {
                    marginStart = ui.dp(6)
                }
            }
            rightSlot.addView(TextView(context).apply {
                text = statusText
                setTextColor(if (statusSuccess) p.successFg else p.subtle)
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
            val subRow = LinearLayout(context).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT
                ).apply { topMargin = ui.dp(6) }
            }
            if (hasHoliday) {
                subRow.addView(ui.makePill(calInfo.holiday, p.warnBg, p.warnFg).apply {
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
                    setPadding(ui.dp(8), ui.dp(3), ui.dp(8), ui.dp(3))
                    maxLines = 1
                    ellipsize = TextUtils.TruncateAt.END
                })
            }
            if (statusText.isNotBlank()) {
                subRow.addView(TextView(context).apply {
                    text = statusText
                    setTextColor(if (statusSuccess) p.successFg else p.subtle)
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
                    setTypeface(null, if (statusSuccess) Typeface.BOLD else Typeface.NORMAL)
                    maxLines = 1
                    ellipsize = TextUtils.TruncateAt.END
                    layoutParams = LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.WRAP_CONTENT,
                        ViewGroup.LayoutParams.WRAP_CONTENT
                    ).apply { if (hasHoliday) marginStart = ui.dp(8) }
                })
            }
            wrap.addView(subRow)
        }
        return wrap
    }

    private fun renderClassesList(
        context: Context,
        container: LinearLayout,
        ui: UiFactory,
        classes: List<ClassSession>,
        dayOffset: Long,
        onCheckinClass: (settingId: String?) -> Unit,
        animate: Boolean = true,
    ) {
        val p = ui.palette
        if (classes.isEmpty()) {
            container.addView(TextView(context).apply {
                text = "No classes"
                gravity = Gravity.CENTER
                setTextColor(p.muted)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT
                )
                setPadding(0, ui.dp(56), 0, ui.dp(64))
            })
            return
        }
        val nowHHmm = if (dayOffset == 0L) AttendanceClient.getMytHHmm() else ""
        classes.forEachIndexed { idx, cls ->
            if (idx > 0) {
                container.addView(View(context).apply {
                    setBackgroundColor(p.divider)
                    layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ui.dp(1))
                })
            }
            val row = LinearLayout(context).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
                setPadding(0, ui.dp(12), 0, ui.dp(12))
            }
            val left = LinearLayout(context).apply {
                orientation = LinearLayout.VERTICAL
                layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f).apply {
                    marginEnd = ui.dp(10)
                }
            }
            left.addView(TextView(context).apply {
                text = cls.title
                setTextColor(p.text)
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
                    "live" -> p.successFg
                    "soon" -> p.warnFg
                    else -> p.infoFg
                }
                metaText.setSpan(ForegroundColorSpan(cdColor), startIdx + 3, metaText.length, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
                if (cdKind != "later") {
                    metaText.setSpan(StyleSpan(Typeface.BOLD), startIdx + 3, metaText.length, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
                }
            }
            left.addView(TextView(context).apply {
                text = metaText
                fontFeatureSettings = "tnum"
                setTextColor(p.muted)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
                maxLines = 1
                ellipsize = TextUtils.TruncateAt.END
                setPadding(0, ui.dp(2), 0, 0)
            })
            row.addView(left)

            if (dayOffset == 0L && cls.isOpenForStudent) {
                row.addView(ui.makeButton("Check in", primary = true) { onCheckinClass(cls.settingId) }.apply {
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
                    setPadding(ui.dp(13), 0, ui.dp(13), 0)
                    layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ui.dp(40))
                })
            } else {
                val (badgeTxt, bBg, bFg) = when {
                    cls.isSignedIn -> Triple("Signed In", p.successBg, p.successFg)
                    cls.teacherMarkedAbsentLocked -> Triple("Absent", p.dangerBg, p.dangerFg)
                    cls.statusCode == "2" -> Triple("N/A", p.neutralBg, p.neutralFg)
                    dayOffset > 0L -> Triple("Upcoming", p.infoBg, p.infoFg)
                    dayOffset < 0L -> if (!cls.settingId.isNullOrBlank()) Triple("Absent", p.dangerBg, p.dangerFg) else Triple("Past", p.neutralBg, p.neutralFg)
                    cls.isEnded() -> if (!cls.settingId.isNullOrBlank()) Triple("Absent", p.dangerBg, p.dangerFg) else Triple("Ended", p.neutralBg, p.neutralFg)
                    else -> Triple("Not Open", p.neutralBg, p.neutralFg)
                }
                row.addView(ui.makePill(badgeTxt, bBg, bFg))
            }
            container.addView(row)
            if (animate) ui.animateStaggeredRow(row, idx)
        }
    }
}
