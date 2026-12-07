package com.lumi.thermal

/**
 * Integration point for the WorkManager queue/scheduler PR (Room job queue,
 * CoroutineWorker, charging + device-idle constraints). This PR deliberately does
 * NOT contain the queue, Room DB or scheduler.
 *
 * Intended worker usage, checked between frames:
 *
 *   if (!gate.canRun()) {
 *       checkpoint(frameIndex)      // persist progress in the job queue
 *       return Result.retry()       // let the scheduler re-run later; don't fight it
 *   }
 *
 * Cooling guidance: keep the phone flat on a hard surface, case off,
 * not on a bed or pillow, for cooling.
 */
interface ThermalGate {
    /** True only while plugged in and not thermally paused. */
    fun canRun(): Boolean

    /** Human-readable reason when [canRun] is false, else null. */
    fun pauseReason(): String?
}
