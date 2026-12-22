package com.xmum.attendance

import android.annotation.SuppressLint
import android.content.Context
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.provider.Settings
import android.text.TextUtils
import android.util.TypedValue
import android.view.Gravity
import android.view.HapticFeedbackConstants
import android.view.MotionEvent
import android.view.View
import android.view.animation.OvershootInterpolator
import android.view.animation.PathInterpolator
import android.widget.Button
import android.widget.FrameLayout
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.TextView

/** Shared programmatic Apple-Craft UI widget builders, drawables, and motion helpers. */
internal class UiFactory(
    val context: Context,
    val palette: ThemePalette,
    val isReducedMotion: () -> Boolean,
) {
    val appleEaseOut = PathInterpolator(0.33f, 1f, 0.68f, 1f)
    val appleExpoOut = PathInterpolator(0.16f, 1f, 0.3f, 1f)
    val applePop = OvershootInterpolator(1.35f)

    fun dp(v: Int): Int = TypedValue.applyDimension(
        TypedValue.COMPLEX_UNIT_DIP,
        v.toFloat(),
        context.resources.displayMetrics
    ).toInt()

    fun roundedBg(fill: Int, radiusDp: Int, strokeColor: Int? = null, strokeDp: Int = 1): GradientDrawable {
        return GradientDrawable().apply {
            setColor(fill)
            cornerRadius = dp(radiusDp).toFloat()
            if (strokeColor != null) setStroke(dp(strokeDp), strokeColor)
        }
    }

    @SuppressLint("ClickableViewAccessibility")
    fun attachApplePressScale(view: View) {
        view.setOnTouchListener { v, event ->
            if (!v.isEnabled) return@setOnTouchListener false
            when (event.actionMasked) {
                MotionEvent.ACTION_DOWN -> {
                    v.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP)
                    if (!isReducedMotion()) {
                        v.animate().scaleX(0.97f).scaleY(0.97f).setDuration(80L).setInterpolator(appleEaseOut).start()
                    }
                }
                MotionEvent.ACTION_UP, MotionEvent.ACTION_CANCEL -> {
                    if (!isReducedMotion()) {
                        v.animate().scaleX(1f).scaleY(1f).setDuration(160L).setInterpolator(appleEaseOut).start()
                    }
                }
            }
            false
        }
    }

    fun animateContentReveal(view: View, direction: Int = 0) {
        view.animate().cancel()
        if (isReducedMotion()) {
            view.alpha = 1f
            view.translationX = 0f
            view.translationY = 0f
            view.scaleX = 1f
            view.scaleY = 1f
            return
        }
        view.alpha = 0f
        if (direction != 0) {
            view.translationX = dp(if (direction > 0) 16 else -16).toFloat()
            view.translationY = 0f
            view.scaleX = 1f
            view.scaleY = 1f
            view.animate()
                .alpha(1f)
                .translationX(0f)
                .setDuration(240L)
                .setInterpolator(appleExpoOut)
                .start()
        } else {
            view.translationX = 0f
            view.translationY = dp(8).toFloat()
            view.scaleX = 0.99f
            view.scaleY = 0.99f
            view.animate()
                .alpha(1f)
                .translationY(0f)
                .scaleX(1f)
                .scaleY(1f)
                .setDuration(220L)
                .setInterpolator(appleExpoOut)
                .start()
        }
    }

    fun animateStaggeredRow(view: View, index: Int) {
        if (isReducedMotion()) return
        val delay = (index.coerceAtMost(5) * 32L)
        view.alpha = 0f
        view.translationY = dp(8).toFloat()
        view.animate()
            .alpha(1f)
            .translationY(0f)
            .setStartDelay(delay)
            .setDuration(250L)
            .setInterpolator(appleExpoOut)
            .start()
    }

    fun animateCheckinConfirmation(banner: View, checkDisc: View, rippleRing: View) {
        if (isReducedMotion()) {
            rippleRing.alpha = 0f
            return
        }
        banner.alpha = 0f
        banner.scaleX = 0.965f
        banner.scaleY = 0.965f
        banner.translationY = dp(5).toFloat()
        banner.animate()
            .alpha(1f)
            .scaleX(1f)
            .scaleY(1f)
            .translationY(0f)
            .setDuration(280L)
            .setInterpolator(appleExpoOut)
            .start()

        checkDisc.alpha = 0.4f
        checkDisc.scaleX = 0.80f
        checkDisc.scaleY = 0.80f
        checkDisc.animate()
            .alpha(1f)
            .scaleX(1f)
            .scaleY(1f)
            .setStartDelay(45L)
            .setDuration(360L)
            .setInterpolator(applePop)
            .start()

        rippleRing.alpha = 0.55f
        rippleRing.scaleX = 0.92f
        rippleRing.scaleY = 0.92f
        rippleRing.animate()
            .alpha(0f)
            .scaleX(1.65f)
            .scaleY(1.65f)
            .setStartDelay(90L)
            .setDuration(620L)
            .setInterpolator(appleExpoOut)
            .start()
    }

    fun animateBarSweep(fill: View, widthPx: Int, delayMs: Long, isRtl: Boolean) {
        if (widthPx <= 0 || isReducedMotion()) {
            fill.scaleX = 1f
            return
        }
        fill.pivotX = if (isRtl) widthPx.toFloat() else 0f
        fill.scaleX = 0f
        fill.animate()
            .scaleX(1f)
            .setStartDelay(delayMs)
            .setDuration(480L)
            .setInterpolator(appleExpoOut)
            .start()
    }

    fun makeIconButton(iconRes: Int, description: String, onClick: () -> Unit): FrameLayout {
        return FrameLayout(context).apply {
            contentDescription = description
            isClickable = true
            isFocusable = true
            layoutParams = LinearLayout.LayoutParams(dp(44), dp(44))
            val disc = FrameLayout(context).apply {
                background = roundedBg(palette.platter, 999)
                layoutParams = FrameLayout.LayoutParams(dp(34), dp(34), Gravity.CENTER)
                addView(ImageView(context).apply {
                    setImageResource(iconRes)
                    setColorFilter(palette.muted)
                    layoutParams = FrameLayout.LayoutParams(dp(16), dp(16), Gravity.CENTER)
                })
            }
            addView(disc)
            attachApplePressScale(this)
            setOnClickListener { onClick() }
        }
    }

    fun makeButton(label: String, primary: Boolean, onClick: () -> Unit): Button {
        return Button(context).apply {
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
            setTextColor(if (primary) Color.WHITE else palette.text)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
            setTypeface(null, Typeface.BOLD)
            background = roundedBg(if (primary) palette.primary else palette.secBg, 22)
            setPadding(dp(14), dp(8), dp(14), dp(8))
            attachApplePressScale(this)
            setOnClickListener { onClick() }
        }
    }

    fun makePill(label: String, bg: Int, fg: Int): TextView {
        return TextView(context).apply {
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

    companion object {
        fun readReducedMotion(context: Context): Boolean {
            return try {
                Settings.Global.getFloat(context.contentResolver, Settings.Global.ANIMATOR_DURATION_SCALE, 1f) == 0f
            } catch (_: Exception) {
                false
            }
        }
    }
}
