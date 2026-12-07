package com.lumi.thermal

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.os.BatteryManager
import android.os.Build
import android.os.PowerManager

/**
 * Android adapter feeding [ThermalPolicy] from ACTION_BATTERY_CHANGED and
 * PowerManager thermal status. Hand [gate] to the scheduler's worker (see
 * [ThermalGate] for the integration point).
 *
 * Cooling guidance: keep the phone flat on a hard surface, case off,
 * not on a bed or pillow, for cooling.
 */
class ThermalBatteryManager(
    private val context: Context,
    private val policy: ThermalPolicy = ThermalPolicy(),
) {
    val gate: ThermalGate get() = policy

    private val receiver = object : BroadcastReceiver() {
        override fun onReceive(c: Context, intent: Intent) = handle(intent)
    }
    private val thermalListener = PowerManager.OnThermalStatusChangedListener {
        policy.onThermalStatus(it)
    }

    fun start() {
        // Sticky broadcast: registering returns the current state immediately.
        context.registerReceiver(receiver, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
            ?.let(::handle)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            val pm = context.getSystemService(Context.POWER_SERVICE) as PowerManager
            policy.onThermalStatus(pm.currentThermalStatus)
            pm.addThermalStatusListener(thermalListener)
        }
    }

    fun stop() {
        context.unregisterReceiver(receiver)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            (context.getSystemService(Context.POWER_SERVICE) as PowerManager)
                .removeThermalStatusListener(thermalListener)
        }
    }

    private fun handle(intent: Intent) {
        val tenths = intent.getIntExtra(BatteryManager.EXTRA_TEMPERATURE, Int.MIN_VALUE)
        if (tenths == Int.MIN_VALUE) return
        val level = intent.getIntExtra(BatteryManager.EXTRA_LEVEL, 0)
        val scale = intent.getIntExtra(BatteryManager.EXTRA_SCALE, 100).coerceAtLeast(1)
        policy.onBattery(
            BatterySnapshot(
                tempCelsius = tenths / 10f,
                plugged = intent.getIntExtra(BatteryManager.EXTRA_PLUGGED, 0) != 0,
                levelPercent = level * 100 / scale,
            )
        )
    }
}
