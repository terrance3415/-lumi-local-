package com.lumi.auth

import androidx.biometric.BiometricManager
import androidx.biometric.BiometricPrompt
import androidx.core.content.ContextCompat
import androidx.fragment.app.FragmentActivity

/**
 * Native biometric entry point for Lumi Android hosts.
 *
 * BIOMETRIC_STRONG lets the device use a Class 3 fingerprint sensor; DEVICE_CREDENTIAL
 * is the secure fallback configured by Android (PIN, pattern, or password).
 */
object LumiBiometricAuth {
    private const val AUTHENTICATORS =
        BiometricManager.Authenticators.BIOMETRIC_STRONG or
            BiometricManager.Authenticators.DEVICE_CREDENTIAL

    internal fun allowedAuthenticators(): Int = AUTHENTICATORS

    fun canAuthenticate(activity: FragmentActivity): Boolean {
        return BiometricManager.from(activity).canAuthenticate(AUTHENTICATORS) ==
            BiometricManager.BIOMETRIC_SUCCESS
    }

    fun authenticate(
        activity: FragmentActivity,
        onSuccess: () -> Unit,
        onError: (code: Int, message: CharSequence) -> Unit
    ) {
        val manager = BiometricManager.from(activity)
        val availability = manager.canAuthenticate(AUTHENTICATORS)
        if (availability != BiometricManager.BIOMETRIC_SUCCESS) {
            onError(availability, "A strong biometric or secure device credential is unavailable.")
            return
        }

        val executor = ContextCompat.getMainExecutor(activity)
        val callback = object : BiometricPrompt.AuthenticationCallback() {
            override fun onAuthenticationSucceeded(result: BiometricPrompt.AuthenticationResult) {
                onSuccess()
            }

            override fun onAuthenticationError(errorCode: Int, errString: CharSequence) {
                onError(errorCode, errString)
            }
        }
        val prompt = BiometricPrompt(activity, executor, callback)
        val info = BiometricPrompt.PromptInfo.Builder()
            .setTitle("Unlock Lumi")
            .setSubtitle("Verify your identity to continue")
            .setAllowedAuthenticators(AUTHENTICATORS)
            .build()
        prompt.authenticate(info)
    }
}
