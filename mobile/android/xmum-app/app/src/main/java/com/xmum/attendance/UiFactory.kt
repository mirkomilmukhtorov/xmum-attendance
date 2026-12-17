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

    fun animateContentReveal(view: View) {
        if (isReducedMotion()) return
        view.alpha = 0.2f
        view.translationY = dp(6).toFloat()
        view.animate()
            .alpha(1f)
            .translationY(0f)
            .setDuration(200L)
            .setInterpolator(appleEaseOut)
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
