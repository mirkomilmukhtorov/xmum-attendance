package com.xmum.attendance

import android.content.Context
import android.graphics.Typeface
import android.text.InputType
import android.text.TextUtils
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.view.inputmethod.EditorInfo
import android.view.inputmethod.InputMethodManager
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import androidx.appcompat.app.AlertDialog

/** Stateless renderer for the Account Chooser, Sign-In, Password Update, and Delete confirmation views. */
internal object LoginAccountView {

    data class State(
        val cleanPrefill: String,
        val errorMessage: String,
        val accounts: List<String>,
        val activeAcct: String,
        val canGoBack: Boolean,
        val useChooser: Boolean,
    )

    data class Callbacks(
        val onBack: () -> Unit,
        val onSwitchAccount: (acct: String, onFailed: () -> Unit) -> Unit,
        val onDeleteAccount: (acct: String) -> Unit,
        val onSaveCredentials: (user: String, pass: String, onFailed: () -> Unit) -> Unit,
        val showTrackedDialog: (AlertDialog) -> Unit,
    )

    fun render(
        context: Context,
        cardContainer: LinearLayout,
        cardShell: LinearLayout,
        mainScroll: ScrollView,
        ui: UiFactory,
        state: State,
        callbacks: Callbacks,
    ) {
        val p = ui.palette

        if (state.canGoBack) {
            val topBar = LinearLayout(context).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT
                ).apply { bottomMargin = ui.dp(6) }
            }
            val backBtn = TextView(context).apply {
                text = "‹ Back"
                gravity = Gravity.CENTER
                minHeight = ui.dp(40)
                setTextColor(p.accentText)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
                setTypeface(null, Typeface.BOLD)
                setPadding(ui.dp(12), ui.dp(6), ui.dp(14), ui.dp(6))
                background = ui.roundedBg(p.successBg, 999)
                ui.attachApplePressScale(this)
                setOnClickListener { callbacks.onBack() }
            }
            topBar.addView(backBtn)
            cardContainer.addView(topBar)
        }

        val defaultHeading = when {
            state.cleanPrefill.isNotEmpty() -> "Update password"
            state.useChooser && state.canGoBack -> "Accounts"
            state.useChooser -> "Choose account"
            else -> "Sign in"
        }
        val defaultSubtitle = when {
            state.cleanPrefill.isNotEmpty() -> state.cleanPrefill
            state.useChooser && state.canGoBack -> "Switch, add, or remove saved accounts"
            state.useChooser -> "Select an account to sign in"
            else -> "Login credentials · Saved locally"
        }

        val headView = TextView(context).apply {
            text = defaultHeading
            setTextColor(p.text)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 20f)
            setTypeface(Typeface.DEFAULT_BOLD)
            letterSpacing = -0.025f
        }
        val subView = TextView(context).apply {
            text = defaultSubtitle
            setTextColor(p.muted)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            setPadding(0, ui.dp(4), 0, ui.dp(14))
        }
        cardContainer.addView(headView)
        cardContainer.addView(subView)

        val formWrap = LinearLayout(context).apply {
            orientation = LinearLayout.VERTICAL
            visibility = if (state.useChooser) View.GONE else View.VISIBLE
        }
        var addAccountBtn: Button? = null

        lateinit var saveBtn: Button
        val userInput = EditText(context).apply {
            hint = "CST2309001"
            setHintTextColor(p.subtle)
            setText(state.cleanPrefill)
            isSingleLine = true
            typeface = Typeface.DEFAULT
            imeOptions = EditorInfo.IME_ACTION_NEXT
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_CAP_CHARACTERS or InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS
            background = ui.roundedBg(p.surface, 12, p.inputBorder, 1)
            setPadding(ui.dp(14), ui.dp(12), ui.dp(14), ui.dp(12))
            setTextColor(p.text)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT
            ).apply { bottomMargin = ui.dp(12) }
            setOnFocusChangeListener { v, hasFocus ->
                v.background = ui.roundedBg(p.surface, 12, if (hasFocus) p.accentText else p.inputBorder, if (hasFocus) 2 else 1)
            }
        }
        val passWrap = LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            background = ui.roundedBg(p.surface, 12, p.inputBorder, 1)
            setPadding(ui.dp(14), ui.dp(2), ui.dp(8), ui.dp(2))
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT
            ).apply { bottomMargin = ui.dp(8) }
        }
        var passVisible = false
        val passInput = EditText(context).apply {
            hint = "Enter password"
            setHintTextColor(p.subtle)
            isSingleLine = true
            typeface = Typeface.DEFAULT
            imeOptions = EditorInfo.IME_ACTION_DONE
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
            background = null
            setPadding(0, ui.dp(10), ui.dp(8), ui.dp(10))
            setTextColor(p.text)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
            layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)
            setOnFocusChangeListener { _, hasFocus ->
                passWrap.background = ui.roundedBg(p.surface, 12, if (hasFocus) p.accentText else p.inputBorder, if (hasFocus) 2 else 1)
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
        val togglePass = TextView(context).apply {
            text = "Show"
            contentDescription = "Show password"
            gravity = Gravity.CENTER
            minHeight = ui.dp(44)
            setTextColor(p.accentText)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            setTypeface(null, Typeface.BOLD)
            setPadding(ui.dp(10), ui.dp(8), ui.dp(6), ui.dp(8))
            ui.attachApplePressScale(this)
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

        val errView = TextView(context).apply {
            text = state.errorMessage
            setTextColor(p.dangerFg)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            visibility = if (state.errorMessage.isNotEmpty()) View.VISIBLE else View.GONE
            setPadding(0, ui.dp(2), 0, ui.dp(10))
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
            } else if (state.useChooser) {
                headView.text = "Add account"
                subView.text = "Login credentials · Saved locally"
            }
            val targetField = if (focusPassword) passInput else userInput
            targetField.requestFocus()
            formWrap.post {
                val targetY = cardShell.top + cardContainer.top + formWrap.top
                if (ui.isReducedMotion()) mainScroll.scrollTo(0, targetY) else mainScroll.smoothScrollTo(0, targetY)
                try {
                    val imm = context.getSystemService(Context.INPUT_METHOD_SERVICE) as? InputMethodManager
                    imm?.showSoftInput(targetField, InputMethodManager.SHOW_IMPLICIT)
                } catch (_: Exception) {
                }
            }
        }

        val savedSection = LinearLayout(context).apply {
            orientation = LinearLayout.VERTICAL
            if (!state.useChooser) {
                setPadding(0, ui.dp(14), 0, 0)
            }
        }
        if (state.accounts.isNotEmpty()) {
            if (!state.useChooser) {
                savedSection.addView(View(context).apply {
                    setBackgroundColor(p.divider)
                    layoutParams = LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.MATCH_PARENT,
                        ui.dp(1)
                    ).apply { bottomMargin = ui.dp(12) }
                })
                savedSection.addView(TextView(context).apply {
                    text = "Saved accounts"
                    setTextColor(p.subtle)
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
                    setTypeface(null, Typeface.BOLD)
                    setPadding(0, 0, 0, ui.dp(8))
                })
            }
            for (acct in state.accounts) {
                val isActive = acct == state.activeAcct
                val row = LinearLayout(context).apply {
                    orientation = LinearLayout.HORIZONTAL
                    gravity = Gravity.CENTER_VERTICAL
                    background = ui.roundedBg(
                        if (isActive) p.successBg else p.bg,
                        14,
                        if (isActive) p.successBorder else p.border,
                        1
                    )
                    setPadding(ui.dp(12), ui.dp(8), ui.dp(8), ui.dp(8))
                    layoutParams = LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.MATCH_PARENT,
                        ViewGroup.LayoutParams.WRAP_CONTENT
                    ).apply { bottomMargin = ui.dp(8) }
                }
                val leftTap = LinearLayout(context).apply {
                    orientation = LinearLayout.HORIZONTAL
                    gravity = Gravity.CENTER_VERTICAL
                    layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f).apply {
                        marginEnd = ui.dp(6)
                    }
                    setPadding(0, ui.dp(4), 0, ui.dp(4))
                    ui.attachApplePressScale(this)
                    setOnClickListener {
                        callbacks.onSwitchAccount(acct) {
                            revealForm(acct, focusPassword = true)
                            errView.text = "Saved credentials could not be unlocked — re-enter password."
                            errView.visibility = View.VISIBLE
                        }
                    }
                }
                leftTap.addView(TextView(context).apply {
                    text = acct
                    fontFeatureSettings = "tnum"
                    setTextColor(p.text)
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
                    setTypeface(null, Typeface.BOLD)
                    maxLines = 1
                    ellipsize = TextUtils.TruncateAt.END
                    layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)
                })
                if (isActive) {
                    leftTap.addView(ui.makePill("Active", p.surface, p.successFg).apply {
                        setTextSize(TypedValue.COMPLEX_UNIT_SP, 10.5f)
                        setPadding(ui.dp(7), ui.dp(3), ui.dp(7), ui.dp(3))
                        layoutParams = LinearLayout.LayoutParams(
                            ViewGroup.LayoutParams.WRAP_CONTENT,
                            ViewGroup.LayoutParams.WRAP_CONTENT
                        ).apply { marginStart = ui.dp(6) }
                    })
                }
                val editBtn = ui.makeButton("Edit", primary = false) {
                    revealForm(acct, focusPassword = true)
                }.apply {
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
                    setPadding(ui.dp(11), 0, ui.dp(11), 0)
                    background = ui.roundedBg(p.surface, 999, p.border, 1)
                    layoutParams = LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.WRAP_CONTENT,
                        ui.dp(38)
                    ).apply { marginEnd = ui.dp(6) }
                }
                val delBtn = ui.makeButton("Delete", primary = false) {
                    callbacks.showTrackedDialog(
                        AlertDialog.Builder(context)
                            .setTitle("Delete account")
                            .setMessage("Remove $acct and its saved credentials from this device?")
                            .setPositiveButton("Delete") { _, _ -> callbacks.onDeleteAccount(acct) }
                            .setNegativeButton("Cancel", null)
                            .create()
                    )
                }.apply {
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
                    setTextColor(p.dangerFg)
                    setPadding(ui.dp(11), 0, ui.dp(11), 0)
                    background = ui.roundedBg(p.dangerBg, 999, p.dangerBorder, 1)
                    layoutParams = LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.WRAP_CONTENT,
                        ui.dp(38)
                    )
                }
                row.addView(leftTap)
                row.addView(editBtn)
                row.addView(delBtn)
                savedSection.addView(row)
            }
            if (state.useChooser) {
                addAccountBtn = ui.makeButton("+ Add another account", primary = false) {
                    revealForm("", focusPassword = false)
                }.apply {
                    setPadding(ui.dp(14), 0, ui.dp(14), 0)
                    layoutParams = LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.MATCH_PARENT,
                        ui.dp(44)
                    ).apply { topMargin = ui.dp(4) }
                }
                savedSection.addView(addAccountBtn)
            }
        }

        if (state.useChooser) {
            formWrap.addView(View(context).apply {
                setBackgroundColor(p.divider)
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    ui.dp(1)
                ).apply {
                    topMargin = ui.dp(12)
                    bottomMargin = ui.dp(12)
                }
            })
        }
        formWrap.addView(TextView(context).apply {
            text = "Student ID"
            setTextColor(p.text)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            setTypeface(null, Typeface.BOLD)
            setPadding(0, 0, 0, ui.dp(6))
        })
        formWrap.addView(userInput)
        formWrap.addView(TextView(context).apply {
            text = "Password"
            setTextColor(p.text)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            setTypeface(null, Typeface.BOLD)
            setPadding(0, 0, 0, ui.dp(6))
        })
        formWrap.addView(passWrap)
        formWrap.addView(errView)

        val btnRow = LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT
            ).apply { topMargin = ui.dp(4) }
        }
        if (state.useChooser) {
            btnRow.addView(ui.makeButton("Cancel", primary = false) {
                formWrap.visibility = View.GONE
                addAccountBtn?.visibility = View.VISIBLE
                userInput.setText("")
                passInput.setText("")
                errView.text = ""
                errView.visibility = View.GONE
                headView.text = defaultHeading
                subView.text = defaultSubtitle
            }.apply {
                setPadding(ui.dp(16), 0, ui.dp(16), 0)
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.WRAP_CONTENT,
                    ui.dp(46)
                ).apply { marginEnd = ui.dp(8) }
            })
        }
        saveBtn = ui.makeButton("Save & Check In", primary = true) {
            val u = userInput.text.toString().trim().uppercase()
            val pass = passInput.text.toString()
            if (u.isEmpty() || pass.isEmpty()) {
                errView.text = "Enter Student ID and password."
                errView.visibility = View.VISIBLE
                return@makeButton
            }
            saveBtn.isEnabled = false
            saveBtn.alpha = 0.6f
            errView.text = ""
            errView.visibility = View.GONE
            callbacks.onSaveCredentials(u, pass) {
                saveBtn.isEnabled = true
                saveBtn.alpha = 1f
                errView.text = "Could not securely save credentials. Please try again."
                errView.visibility = View.VISIBLE
            }
        }.apply {
            setPadding(ui.dp(14), 0, ui.dp(14), 0)
            layoutParams = LinearLayout.LayoutParams(0, ui.dp(46), 1f)
        }
        btnRow.addView(saveBtn)
        formWrap.addView(btnRow)

        if (state.useChooser) {
            cardContainer.addView(savedSection)
            cardContainer.addView(formWrap)
        } else {
            cardContainer.addView(formWrap)
            if (state.accounts.isNotEmpty()) cardContainer.addView(savedSection)
        }
        ui.animateContentReveal(cardContainer)
    }
}
