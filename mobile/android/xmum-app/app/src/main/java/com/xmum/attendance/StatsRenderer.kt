package com.xmum.attendance

import android.content.Context
import android.graphics.Typeface
import android.text.TextUtils
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.TextView

/** Pure renderer for the Attendance Rates & Safe-Skip Budget (Stats) tab. */
internal object StatsRenderer {

    fun render(
        context: Context,
        container: LinearLayout,
        summary: AttendanceSummary,
        currentWeek: Int?,
        ui: UiFactory,
        onRefresh: () -> Unit,
        animate: Boolean = true,
    ) {
        val p = ui.palette
        val head = LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT
            ).apply { bottomMargin = ui.dp(10) }
        }
        val wkTag = currentWeek?.let { " · W$it" }.orEmpty()
        val semText = TextView(context).apply {
            text = "${summary.semesterId.ifBlank { "Semester" }}$wkTag · ${summary.thresholdPercent}% min"
            fontFeatureSettings = "tnum"
            setTextColor(p.text)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            setTypeface(null, Typeface.BOLD)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
            layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f).apply {
                marginEnd = ui.dp(8)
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
            val (bg, fg) = p.toneColors(tone)
            head.addView(ui.makePill("$avg% avg", bg, fg).apply {
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.WRAP_CONTENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT
                ).apply { marginEnd = ui.dp(2) }
            })
        }
        lateinit var refBtn: FrameLayout
        refBtn = ui.makeIconButton(R.drawable.ic_refresh, "Refresh attendance stats") {
            if (!ui.isReducedMotion()) {
                refBtn.rotation = 0f
                refBtn.animate().rotation(360f).setDuration(460L).setInterpolator(ui.appleExpoOut).start()
            }
            onRefresh()
        }
        head.addView(refBtn)
        container.addView(head)

        if (summary.courses.isEmpty()) {
            container.addView(TextView(context).apply {
                text = "No attendance records yet"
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

        summary.courses.forEachIndexed { idx, c ->
            if (idx > 0) {
                container.addView(View(context).apply {
                    setBackgroundColor(p.divider)
                    layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ui.dp(1))
                })
            }
            val item = LinearLayout(context).apply {
                orientation = LinearLayout.VERTICAL
                setPadding(0, ui.dp(10), 0, ui.dp(10))
            }
            val top = LinearLayout(context).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
            }
            top.addView(TextView(context).apply {
                text = c.title
                setTextColor(p.text)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
                setTypeface(null, Typeface.BOLD)
                maxLines = 1
                ellipsize = TextUtils.TruncateAt.END
                layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f).apply {
                    marginEnd = ui.dp(8)
                }
            })
            val (_, rateFg) = p.toneColors(c.rateTone)
            top.addView(TextView(context).apply {
                text = c.rateLabel
                fontFeatureSettings = "tnum"
                setTextColor(rateFg)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
                setTypeface(null, Typeface.BOLD)
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.WRAP_CONTENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT
                ).apply { marginEnd = ui.dp(8) }
            })
            val (skipBg, skipFg) = p.toneColors(c.skipTone)
            top.addView(ui.makePill(c.skipLabel, skipBg, skipFg))
            item.addView(top)

            // Progress bar with RTL-safe 80% threshold marker
            val barWrap = FrameLayout(context).apply {
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    ui.dp(9)
                ).apply {
                    topMargin = ui.dp(6)
                    bottomMargin = ui.dp(4)
                }
            }
            val track = View(context).apply {
                background = ui.roundedBg(p.platter, 999)
                layoutParams = FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ui.dp(5)).apply {
                    gravity = Gravity.CENTER_VERTICAL
                }
            }
            val pct = (c.ratePercent ?: 0).coerceIn(0, 100)
            val fillColor = when (c.rateTone) {
                "danger" -> p.dangerFg
                "warn" -> p.warnFill
                "success" -> p.accentText
                else -> p.subtle
            }
            val fill = View(context).apply {
                background = ui.roundedBg(fillColor, 999)
                layoutParams = FrameLayout.LayoutParams(0, ui.dp(5)).apply {
                    gravity = Gravity.CENTER_VERTICAL or Gravity.START
                }
            }
            val tick = View(context).apply {
                background = ui.roundedBg(p.tickColor, 2)
                layoutParams = FrameLayout.LayoutParams(ui.dp(2), ui.dp(9), Gravity.TOP or Gravity.START)
            }
            barWrap.addView(track)
            barWrap.addView(fill)
            barWrap.addView(tick)
            var barAnimated = false
            fun updateBarMetrics(w: Int) {
                if (w <= 0) return
                val lp = fill.layoutParams as FrameLayout.LayoutParams
                val targetW = (w * pct) / 100
                if (lp.width != targetW || fill.width != targetW) {
                    lp.width = targetW
                    fill.layoutParams = lp
                }
                val tickOffset = (w * summary.thresholdPercent / 100f) - ui.dp(1)
                val isRtl = barWrap.layoutDirection == View.LAYOUT_DIRECTION_RTL
                tick.translationX = if (isRtl) -tickOffset else tickOffset
                if (animate && !barAnimated && targetW > 0) {
                    barAnimated = true
                    ui.animateBarSweep(fill, targetW, idx.coerceAtMost(5) * 45L, isRtl)
                }
            }
            barWrap.addOnLayoutChangeListener { _, left, _, right, _, oldLeft, _, oldRight, _ ->
                val w = right - left
                if (w > 0 && w != (oldRight - oldLeft)) {
                    barWrap.post { updateBarMetrics(barWrap.width) }
                }
            }
            barWrap.post { updateBarMetrics(barWrap.width) }
            item.addView(barWrap)

            item.addView(TextView(context).apply {
                text = c.meta
                fontFeatureSettings = "tnum"
                setTextColor(p.muted)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 11.5f)
            })
            container.addView(item)
            if (animate) ui.animateStaggeredRow(item, idx)
        }
    }
}
