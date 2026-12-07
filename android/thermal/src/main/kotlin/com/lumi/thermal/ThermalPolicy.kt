package com.lumi.thermal

/** Platform-independent mirror of PowerManager.THERMAL_STATUS_* values we care about. */
object ThermalStatus {
    const val NONE = 0
    const val LIGHT = 1
    const val MODERATE = 2
    const val SEVERE = 3
    const val CRITICAL = 4
    const val EMERGENCY = 5
    const val SHUTDOWN = 6
}

/**
 * @param tempCelsius battery temperature in °C (EXTRA_TEMPERATURE / 10)
 * @param plugged true if EXTRA_PLUGGED != 0 (AC/USB/wireless)
 * @param levelPercent battery level, informational only
 */
data class BatterySnapshot(
    val tempCelsius: Float,
    val plugged: Boolean,
    val levelPercent: Int = 0,
)

/**
 * Pure hysteresis logic: pause at 40°C (or thermal status MODERATE+), resume only
 * once temperature falls to 36°C and thermal status is below MODERATE.
 *
 * Charging-only: "charging" means plugged in. Samsung 'Protect battery' caps charge
 * at ~85%, where BatteryManager may report NOT_CHARGING/FULL while still plugged, so
 * we rely on the plugged state and never wait for 100%.
 *
 * Cooling guidance: keep the phone flat on a hard surface, case off,
 * not on a bed or pillow, for cooling.
 */
class ThermalPolicy(
    private val pauseAtCelsius: Float = PAUSE_AT_C,
    private val resumeAtCelsius: Float = RESUME_AT_C,
) : ThermalGate {
    private var thermalLatched = false
    private var plugged = false
    private var tempCelsius: Float? = null
    private var thermalStatus = ThermalStatus.NONE

    @Synchronized
    fun onBattery(snapshot: BatterySnapshot) {
        plugged = snapshot.plugged
        tempCelsius = snapshot.tempCelsius
        evaluate()
    }

    @Synchronized
    fun onThermalStatus(status: Int) {
        thermalStatus = status
        evaluate()
    }

    private fun evaluate() {
        val temp = tempCelsius
        val statusHot = thermalStatus >= ThermalStatus.MODERATE
        if (statusHot || (temp != null && temp >= pauseAtCelsius)) {
            thermalLatched = true
        } else if (thermalLatched && (temp == null || temp <= resumeAtCelsius)) {
            thermalLatched = false
        }
    }

    @Synchronized
    override fun canRun(): Boolean = plugged && !thermalLatched

    @Synchronized
    override fun pauseReason(): String? = when {
        !plugged -> "not charging"
        thermalLatched -> "too hot"
        else -> null
    }

    companion object {
        const val PAUSE_AT_C = 40f
        const val RESUME_AT_C = 36f
    }
}
