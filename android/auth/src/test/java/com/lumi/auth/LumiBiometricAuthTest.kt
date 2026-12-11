package com.lumi.auth

import androidx.biometric.BiometricManager
import org.junit.Assert.assertEquals
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner

@RunWith(RobolectricTestRunner::class)
class LumiBiometricAuthTest {
    @Test
    fun requiresStrongBiometricWithDeviceCredentialFallback() {
        val expected = BiometricManager.Authenticators.BIOMETRIC_STRONG or
            BiometricManager.Authenticators.DEVICE_CREDENTIAL
        assertEquals(expected, LumiBiometricAuth.allowedAuthenticators())
    }
}
