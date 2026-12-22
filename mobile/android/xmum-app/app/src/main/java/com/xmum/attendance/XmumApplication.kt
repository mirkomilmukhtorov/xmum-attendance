package com.xmum.attendance

import android.app.Application

/** Pre-warms acad.xmu.edu.my keep-alive TLS pool as soon as the Android process starts. */
class XmumApplication : Application() {
    override fun onCreate() {
        super.onCreate()
        AttendanceClient.prewarmAcadAsync()
    }
}
