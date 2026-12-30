package com.xmum.attendance

import android.Manifest
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.appwidget.AppWidgetManager
import android.appwidget.AppWidgetProvider
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.widget.RemoteViews
import android.widget.Toast
import androidx.core.content.ContextCompat
import java.io.File
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Headless 1-tap Home Screen Widget that checks in directly in the background without
 * inflating MainActivity, falling back to MainActivity only for PIN, login, or failure recovery.
 */
class AttendanceWidgetProvider : AppWidgetProvider() {

    companion object {
        const val ACTION_WIDGET_CHECKIN = "com.xmum.attendance.ACTION_WIDGET_CHECKIN"
        private const val CHANNEL_ID = "xmum_checkin"
        private const val NOTIF_ID = 4101
        private val inFlight = AtomicBoolean(false)
    }

    override fun onUpdate(context: Context, appWidgetManager: AppWidgetManager, appWidgetIds: IntArray) {
        for (widgetId in appWidgetIds) {
            val intent = Intent(context, AttendanceWidgetProvider::class.java).apply {
                action = ACTION_WIDGET_CHECKIN
            }
            val pi = PendingIntent.getBroadcast(
                context,
                widgetId,
                intent,
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
            )
            val views = RemoteViews(context.packageName, R.layout.widget_attendance)
            views.setOnClickPendingIntent(R.id.widget_root, pi)
            appWidgetManager.updateAppWidget(widgetId, views)
        }
    }

    override fun onReceive(context: Context, intent: Intent) {
        super.onReceive(context, intent)
        if (intent.action != ACTION_WIDGET_CHECKIN) return

        val appCtx = context.applicationContext
        if (!inFlight.compareAndSet(false, true)) {
            showToast(appCtx, "XMUM Attendance: Checking in…")
            return
        }

        val pending = goAsync()
        val worker = Thread({
            try {
                runHeadlessWidgetCheckin(appCtx)
            } finally {
                inFlight.set(false)
                try {
                    pending.finish()
                } catch (_: Exception) {
                }
            }
        }, "xmum-widget-checkin")
        worker.isDaemon = true
        worker.start()
    }

    private fun runHeadlessWidgetCheckin(appCtx: Context) {
        val credStore = CredentialStore(appCtx)
        val creds = credStore.load()
        if (creds == null) {
            openMainActivity(appCtx, autoCheckin = true)
            return
        }

        val (user, pass) = creds
        val todayIso = AttendanceClient.getMytDateIso(0L)
        val cached = credStore.loadSessionCache(user, todayIso = todayIso)
        val useSess = cached?.session
        val useSem = cached?.semesterId?.takeIf { it.isNotBlank() }
        val cachedOpen = if (useSess != null && cached.openClass != null) listOf(cached.openClass) else null
        val wifi = RoomApManager.readCurrentWifiInfo(appCtx)
        val apCacheFile = File(appCtx.filesDir, "room_aps.json")

        try {
            val outcome = AttendanceClient.runAttendanceCheckin(
                username = user,
                password = pass,
                statusOnly = false,
                existingSession = useSess,
                existingSemester = useSem,
                prefetchedClasses = cachedOpen,
                verify = false,
                speculativePrefetch = (cachedOpen != null)
            )
            val roomName = outcome.primaryClass?.roomName.orEmpty()
            val label = outcome.primaryClass?.title?.takeIf { it.isNotBlank() } ?: "Class"

            when (outcome.status) {
                "signed_in", "already_signed_in" -> {
                    val title = if (outcome.status == "signed_in") "Signed in ✓" else "Already signed in ✓"
                    showToast(appCtx, "$title · $label")
                    postResultNotification(appCtx, title, label, autoCheckinOnTap = false)
                    credStore.saveSessionCache(
                        username = user,
                        session = outcome.session,
                        semesterId = outcome.semesterId,
                        clearOpenClass = true
                    )
                    if (roomName.isNotEmpty()) {
                        RoomApManager.reportVerifiedRoomAp(roomName, wifi, apCacheFile)
                    }
                }
                "none_open" -> {
                    val idleLbl = AttendanceClient.summarizeTodayStatus(outcome.classes)
                    val toastTxt = if (idleLbl == "No open attendance") {
                        "XMUM Attendance: No open attendance slot right now"
                    } else {
                        "XMUM Attendance: $idleLbl"
                    }
                    showToast(appCtx, toastTxt)
                    credStore.saveSessionCache(
                        username = user,
                        session = outcome.session,
                        semesterId = outcome.semesterId,
                        clearOpenClass = true
                    )
                }
                else -> {
                    val isClosed = AttendanceClient.isClosedOrEndedError(outcome.message)
                    val openCls = outcome.primaryClass?.takeIf { !isClosed && it.isOpenForStudent && !it.settingId.isNullOrBlank() }
                    credStore.saveSessionCache(
                        username = user,
                        session = outcome.session,
                        semesterId = outcome.semesterId,
                        openClass = openCls,
                        clearOpenClass = (openCls == null)
                    )
                    if (isClosed) {
                        val msg = outcome.message.ifBlank { "Attendance closed" }
                        showToast(appCtx, "XMUM Attendance: $msg")
                        postResultNotification(appCtx, "Attendance closed", msg, autoCheckinOnTap = false)
                        return
                    }
                    val title = if (outcome.needsPin) "Attendance PIN required" else "Check-in needs attention"
                    val body = if (outcome.needsPin) {
                        "$label — tap to enter PIN"
                    } else {
                        outcome.message.ifBlank { "Connect to Student Wi-Fi in $roomName" }
                    }
                    showToast(appCtx, "$title · opening app…")
                    postResultNotification(appCtx, title, body, autoCheckinOnTap = true)
                    openMainActivity(appCtx, autoCheckin = true)
                }
            }
        } catch (auth: AuthError) {
            credStore.clearSessionCache(user)
            showToast(appCtx, "XMUM Attendance: Sign in again")
            postResultNotification(
                appCtx,
                "Sign-in required",
                auth.message ?: "CAS rejected your saved password.",
                autoCheckinOnTap = true
            )
            openMainActivity(appCtx, autoCheckin = true)
        } catch (exc: Exception) {
            val msg = exc.message ?: "Could not reach XMUM portal."
            showToast(appCtx, "XMUM Attendance: $msg")
            postResultNotification(appCtx, "Check-in failed", msg, autoCheckinOnTap = true)
            openMainActivity(appCtx, autoCheckin = true)
        }
    }

    private fun showToast(context: Context, text: String) {
        Handler(Looper.getMainLooper()).post {
            try {
                Toast.makeText(context, text, Toast.LENGTH_SHORT).show()
            } catch (_: Exception) {
            }
        }
    }

    private fun openMainActivity(context: Context, autoCheckin: Boolean) {
        try {
            val intent = Intent(context, MainActivity::class.java).apply {
                flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP
                putExtra(MainActivity.EXTRA_AUTO_CHECKIN, autoCheckin)
            }
            context.startActivity(intent)
        } catch (_: Exception) {
        }
    }

    @Suppress("DEPRECATION")
    private fun postResultNotification(
        context: Context,
        title: String,
        body: String,
        autoCheckinOnTap: Boolean
    ) {
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                val granted = ContextCompat.checkSelfPermission(context, Manifest.permission.POST_NOTIFICATIONS) ==
                    PackageManager.PERMISSION_GRANTED
                if (!granted) return
            }
            val nm = context.getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager ?: return
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                if (nm.getNotificationChannel(CHANNEL_ID) == null) {
                    val ch = NotificationChannel(
                        CHANNEL_ID,
                        "Attendance Check-In",
                        NotificationManager.IMPORTANCE_HIGH
                    ).apply {
                        description = "Instant check-in confirmations from the 1-tap Home Screen widget."
                    }
                    nm.createNotificationChannel(ch)
                }
            }
            val tapIntent = Intent(context, MainActivity::class.java).apply {
                flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP
                putExtra(MainActivity.EXTRA_AUTO_CHECKIN, autoCheckinOnTap)
            }
            val tapPi = PendingIntent.getActivity(
                context,
                NOTIF_ID,
                tapIntent,
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
            )
            val builder = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                Notification.Builder(context, CHANNEL_ID)
            } else {
                Notification.Builder(context)
            }
            val notif = builder
                .setSmallIcon(R.drawable.ic_check)
                .setContentTitle(title)
                .setContentText(body)
                .setStyle(Notification.BigTextStyle().bigText(body))
                .setAutoCancel(true)
                .setContentIntent(tapPi)
                .build()
            nm.notify(NOTIF_ID, notif)
        } catch (_: Exception) {
        }
    }
}
