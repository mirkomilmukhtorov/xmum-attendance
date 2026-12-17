package com.xmum.attendance

import android.content.res.Configuration
import android.content.res.Resources

/** Immutable Apple-Craft Light / True-Black Dark color palette for the native Android app. */
internal data class ThemePalette(
    val isDarkMode: Boolean,
    val bg: Int,
    val surface: Int,
    val platter: Int,
    val thumbBg: Int,
    val thumbBorder: Int,
    val border: Int,
    val inputBorder: Int,
    val divider: Int,
    val primary: Int,
    val accentText: Int,
    val secBg: Int,
    val text: Int,
    val muted: Int,
    val subtle: Int,
    val successBg: Int,
    val successBorder: Int,
    val successFg: Int,
    val dotOnline: Int,
    val warnBg: Int,
    val warnFg: Int,
    val warnFill: Int,
    val dangerBg: Int,
    val dangerBorder: Int,
    val dangerFg: Int,
    val infoBg: Int,
    val infoBorder: Int,
    val infoFg: Int,
    val neutralBg: Int,
    val neutralFg: Int,
    val trackBg: Int,
    val tickColor: Int,
) {
    fun toneColors(tone: String): Pair<Int, Int> = when (tone) {
        "success" -> Pair(successBg, successFg)
        "warn" -> Pair(warnBg, warnFg)
        "danger" -> Pair(dangerBg, dangerFg)
        "info" -> Pair(infoBg, infoFg)
        else -> Pair(neutralBg, neutralFg)
    }

    companion object {
        val LIGHT = ThemePalette(
            isDarkMode = false,
            bg = 0xFFF5F5F7.toInt(),
            surface = 0xFFFFFFFF.toInt(),
            platter = 0xFFECECF0.toInt(),
            thumbBg = 0xFFFFFFFF.toInt(),
            thumbBorder = 0xFFDFDFE5.toInt(),
            border = 0xFFE5E5EA.toInt(),
            inputBorder = 0xFF8E8E93.toInt(),
            divider = 0xFFEBEBF0.toInt(),
            primary = 0xFF0F5C3A.toInt(),
            accentText = 0xFF0F5C3A.toInt(),
            secBg = 0xFFECECF0.toInt(),
            text = 0xFF1D1D1F.toInt(),
            muted = 0xFF5A5A5F.toInt(),
            subtle = 0xFF6E6E73.toInt(),
            successBg = 0xFFE8F5EE.toInt(),
            successBorder = 0xFFC3E4D1.toInt(),
            successFg = 0xFF0F5C3A.toInt(),
            dotOnline = 0xFF16A34A.toInt(),
            warnBg = 0xFFFEF4E5.toInt(),
            warnFg = 0xFF945200.toInt(),
            warnFill = 0xFFD97706.toInt(),
            dangerBg = 0xFFFDECEC.toInt(),
            dangerBorder = 0xFFF5BFBF.toInt(),
            dangerFg = 0xFFB91C1C.toInt(),
            infoBg = 0xFFEAF3FF.toInt(),
            infoBorder = 0xFFC6DDFB.toInt(),
            infoFg = 0xFF0057B8.toInt(),
            neutralBg = 0xFFF2F2F5.toInt(),
            neutralFg = 0xFF5A5A5F.toInt(),
            trackBg = 0xFFCFE6D8.toInt(),
            tickColor = 0x551D1D1F,
        )

        val DARK = ThemePalette(
            isDarkMode = true,
            bg = 0xFF000000.toInt(),
            surface = 0xFF1C1C1E.toInt(),
            platter = 0xFF2C2C2E.toInt(),
            thumbBg = 0xFF3A3A3C.toInt(),
            thumbBorder = 0xFF48484A.toInt(),
            border = 0xFF38383A.toInt(),
            inputBorder = 0xFF636366.toInt(),
            divider = 0xFF2C2C2E.toInt(),
            primary = 0xFF15803D.toInt(),
            accentText = 0xFF34D399.toInt(),
            secBg = 0xFF2C2C2E.toInt(),
            text = 0xFFF5F5F7.toInt(),
            muted = 0xFFA1A1A6.toInt(),
            subtle = 0xFF98989D.toInt(),
            successBg = 0xFF0F291C.toInt(),
            successBorder = 0xFF1E5638.toInt(),
            successFg = 0xFF34D399.toInt(),
            dotOnline = 0xFF34D399.toInt(),
            warnBg = 0xFF2B1E08.toInt(),
            warnFg = 0xFFFBBF24.toInt(),
            warnFill = 0xFFF59E0B.toInt(),
            dangerBg = 0xFF2D1215.toInt(),
            dangerBorder = 0xFF6E242A.toInt(),
            dangerFg = 0xFFF87171.toInt(),
            infoBg = 0xFF0D223D.toInt(),
            infoBorder = 0xFF1D4A80.toInt(),
            infoFg = 0xFF60A5FA.toInt(),
            neutralBg = 0xFF2C2C2E.toInt(),
            neutralFg = 0xFFB4B4BA.toInt(),
            trackBg = 0xFF24382C.toInt(),
            tickColor = 0x77F5F5F7,
        )

        fun fromResources(resources: Resources): ThemePalette {
            val isDark = (resources.configuration.uiMode and Configuration.UI_MODE_NIGHT_MASK) == Configuration.UI_MODE_NIGHT_YES
            return if (isDark) DARK else LIGHT
        }
    }
}
