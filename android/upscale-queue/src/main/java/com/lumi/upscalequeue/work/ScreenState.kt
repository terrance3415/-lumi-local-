package com.lumi.upscalequeue.work

import android.content.Context
import android.os.PowerManager

fun interface ScreenState {
    fun isInteractive(): Boolean

    companion object {
        fun system(context: Context): ScreenState {
            val pm = context.applicationContext.getSystemService(Context.POWER_SERVICE) as PowerManager
            return ScreenState { pm.isInteractive }
        }
    }
}
