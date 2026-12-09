package com.xmum.attendance

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import java.security.KeyStore
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

/**
 * Local-only credential storage encrypted with hardware-backed Android Keystore (AES-256-GCM).
 * Preserved automatically across APK updates.
 */
class CredentialStore(context: Context) {
    private val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    companion object {
        private const val PREFS_NAME = "xmum_att_secure_creds"
        private const val KEY_ALIAS = "xmum_att_aes_v1"
        private const val KEY_USER = "user"
        private const val KEY_PASS_CT = "pass_ct"
        private const val KEY_PASS_IV = "pass_iv"
        private const val TRANSFORMATION = "AES/GCM/NoPadding"
    }

    private fun getOrCreateKey(): SecretKey {
        val ks = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
        val existing = ks.getKey(KEY_ALIAS, null) as? SecretKey
        if (existing != null) return existing
        val gen = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore")
        val spec = KeyGenParameterSpec.Builder(
            KEY_ALIAS,
            KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT
        )
            .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
            .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
            .setKeySize(256)
            .build()
        gen.init(spec)
        return gen.generateKey()
    }

    fun save(username: String, password: String) {
        val cleanUser = username.trim().uppercase()
        val cipher = Cipher.getInstance(TRANSFORMATION)
        cipher.init(Cipher.ENCRYPT_MODE, getOrCreateKey())
        val ct = cipher.doFinal(password.toByteArray(Charsets.UTF_8))
        val iv = cipher.iv
        prefs.edit()
            .putString(KEY_USER, cleanUser)
            .putString(KEY_PASS_CT, Base64.encodeToString(ct, Base64.NO_WRAP))
            .putString(KEY_PASS_IV, Base64.encodeToString(iv, Base64.NO_WRAP))
            .apply()
    }

    fun load(): Pair<String, String>? {
        val u = prefs.getString(KEY_USER, null)?.trim().orEmpty()
        val ctB64 = prefs.getString(KEY_PASS_CT, null) ?: return null
        val ivB64 = prefs.getString(KEY_PASS_IV, null) ?: return null
        if (u.isEmpty()) return null
        return try {
            val cipher = Cipher.getInstance(TRANSFORMATION)
            val spec = GCMParameterSpec(128, Base64.decode(ivB64, Base64.NO_WRAP))
            cipher.init(Cipher.DECRYPT_MODE, getOrCreateKey(), spec)
            val plain = cipher.doFinal(Base64.decode(ctB64, Base64.NO_WRAP)).toString(Charsets.UTF_8)
            if (plain.isEmpty()) null else Pair(u, plain)
        } catch (_: Exception) {
            null
        }
    }

    fun clear() {
        prefs.edit().clear().apply()
    }
}
