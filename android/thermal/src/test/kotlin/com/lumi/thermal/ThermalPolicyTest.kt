package com.lumi.thermal

import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertNull
import kotlin.test.assertTrue

class ThermalPolicyTest {
    private fun ThermalPolicy.temp(c: Float, plugged: Boolean = true, level: Int = 50) =
        onBattery(BatterySnapshot(c, plugged, level))

    @Test fun runsWhenCoolAndPlugged() {
        val p = ThermalPolicy().also { it.temp(30f) }
        assertTrue(p.canRun()); assertNull(p.pauseReason())
    }

    @Test fun pausesAt40() {
        val p = ThermalPolicy().also { it.temp(39.9f) }
        assertTrue(p.canRun())
        p.temp(40f)
        assertFalse(p.canRun())
    }

    @Test fun staysPausedInBandAndResumesAt36() {
        val p = ThermalPolicy().also { it.temp(40f) }
        for (t in listOf(39f, 38f, 36.1f)) { p.temp(t); assertFalse(p.canRun(), "at $t") }
        p.temp(36f)
        assertTrue(p.canRun())
    }

    @Test fun bandWithoutPriorPauseDoesNotPause() {
        val p = ThermalPolicy().also { it.temp(38f) }
        assertTrue(p.canRun())
    }

    @Test fun requiresCharging() {
        val p = ThermalPolicy().also { it.temp(25f, plugged = false) }
        assertFalse(p.canRun()); assertEquals("not charging", p.pauseReason())
    }

    @Test fun protectBattery85PercentPluggedCountsAsCharging() {
        val p = ThermalPolicy().also { it.temp(30f, plugged = true, level = 85) }
        assertTrue(p.canRun())
        p.temp(30f, plugged = false, level = 85)
        assertFalse(p.canRun())
    }

    @Test fun moderateThermalStatusPauses() {
        val p = ThermalPolicy().also { it.temp(30f) }
        for (s in ThermalStatus.MODERATE..ThermalStatus.SHUTDOWN) {
            val q = ThermalPolicy().also { it.temp(30f); it.onThermalStatus(s) }
            assertFalse(q.canRun(), "status $s")
        }
        p.onThermalStatus(ThermalStatus.LIGHT)
        assertTrue(p.canRun())
    }

    @Test fun resumeNeedsBothSignalsCool() {
        val p = ThermalPolicy().also { it.temp(30f); it.onThermalStatus(ThermalStatus.MODERATE) }
        p.temp(35f)
        assertFalse(p.canRun())
        p.onThermalStatus(ThermalStatus.NONE)
        assertTrue(p.canRun())
    }

    @Test fun thermalPauseStillHeldInBandAfterStatusClears() {
        val p = ThermalPolicy().also { it.temp(38f); it.onThermalStatus(ThermalStatus.MODERATE) }
        p.onThermalStatus(ThermalStatus.NONE)
        assertFalse(p.canRun())
        p.temp(36f)
        assertTrue(p.canRun())
    }
}
