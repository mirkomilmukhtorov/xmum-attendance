package com.xmum.attendance

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyPermanentlyInvalidatedException
import android.security.keystore.KeyProperties
import android.util.Base64
import org.json.JSONArray
import org.json.JSONObject
import java.security.InvalidKeyException
import java.security.KeyStore
import java.security.UnrecoverableKeyException
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

data class EncryptedAccountRecord(
    val ct: String,
    val iv: String,
    val keyAlias: String = CredentialStore.DEFAULT_KEY_ALIAS
)

data class AccountVaultState(
    val active: String,
    val accounts: LinkedHashMap<String, EncryptedAccountRecord>
) {
    fun orderedUsernames(): List<String> {
        val out = ArrayList<String>(accounts.size)
        if (active.isNotEmpty() && accounts.containsKey(active)) {
            out.add(active)
        }
        for (u in accounts.keys) {
            if (u != active) out.add(u)
        }
        return out
    }
}

/**
 * Local-only multi-account credential storage encrypted with hardware-backed Android Keystore (AES-256-GCM).
 * Preserved automatically across APK updates and migrates legacy single-account entries seamlessly.
 */
class CredentialStore(context: Context) {
    private val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    companion object {
        private const val PREFS_NAME = "xmum_att_secure_creds"
        internal const val DEFAULT_KEY_ALIAS = "xmum_att_aes_v1"
        private const val KEY_USER = "user"
        private const val KEY_PASS_CT = "pass_ct"
        private const val KEY_PASS_IV = "pass_iv"
        private const val KEY_VAULT_JSON = "accounts_vault_v1"
        private const val KEY_SESSION_PREFIX = "portal_sess_v1_"
        private const val TRANSFORMATION = "AES/GCM/NoPadding"
        private val vaultLock = Any()
        @Volatile private var memCachedCreds: Pair<String, String>? = null

        internal fun isPermanentKeyFailure(t: Throwable): Boolean {
            var cur: Throwable? = t
            var depth = 0
            while (cur != null && depth < 8) {
                if (cur is KeyPermanentlyInvalidatedException ||
                    cur is UnrecoverableKeyException ||
                    cur is InvalidKeyException
                ) {
                    return true
                }
                cur = cur.cause
                depth++
            }
            return false
        }

        fun parseVault(
            vaultJson: String?,
            legacyUser: String?,
            legacyCt: String?,
            legacyIv: String?
        ): AccountVaultState {
            val accounts = LinkedHashMap<String, EncryptedAccountRecord>()
            var active = ""
            if (!vaultJson.isNullOrBlank()) {
                try {
                    val obj = JSONObject(vaultJson)
                    active = obj.optStr("active").uppercase()
                    val order = obj.optJSONArray("order")
                    val map = obj.optJSONObject("accounts")
                    if (map != null) {
                        if (order != null) {
                            for (i in 0 until order.length()) {
                                val rawOrder = order.opt(i)
                                val u = if (rawOrder == null || rawOrder == JSONObject.NULL) "" else rawOrder.toString().trim().uppercase()
                                if (u.isEmpty()) continue
                                val rec = map.optJSONObject(u) ?: continue
                                val ct = rec.optStr("ct")
                                val iv = rec.optStr("iv")
                                val ka = rec.optStr("ka").ifBlank { DEFAULT_KEY_ALIAS }
                                if (ct.isNotEmpty() && iv.isNotEmpty()) {
                                    accounts[u] = EncryptedAccountRecord(ct, iv, ka)
                                }
                            }
                        }
                        val keys = map.keys()
                        while (keys.hasNext()) {
                            val rawKey = keys.next()
                            val u = rawKey.trim().uppercase()
                            if (u.isEmpty() || accounts.containsKey(u)) continue
                            val rec = map.optJSONObject(rawKey) ?: continue
                            val ct = rec.optStr("ct")
                            val iv = rec.optStr("iv")
                            val ka = rec.optStr("ka").ifBlank { DEFAULT_KEY_ALIAS }
                            if (ct.isNotEmpty() && iv.isNotEmpty()) {
                                accounts[u] = EncryptedAccountRecord(ct, iv, ka)
                            }
                        }
                    }
                } catch (_: Exception) {
                }
            }
            val cleanLegacyUser = legacyUser?.trim()?.uppercase().orEmpty()
            if (cleanLegacyUser.isNotEmpty() && !legacyCt.isNullOrEmpty() && !legacyIv.isNullOrEmpty()) {
                if (!accounts.containsKey(cleanLegacyUser)) {
                    accounts[cleanLegacyUser] = EncryptedAccountRecord(legacyCt, legacyIv)
                }
                if (active.isEmpty()) active = cleanLegacyUser
            }
            if (active.isEmpty() || !accounts.containsKey(active)) {
                active = accounts.keys.firstOrNull().orEmpty()
            }
            return AccountVaultState(active = active, accounts = accounts)
        }

        fun serializeVault(state: AccountVaultState): String {
            val root = JSONObject()
            root.put("active", state.active)
            val order = JSONArray()
            val map = JSONObject()
            for ((u, rec) in state.accounts) {
                order.put(u)
                val entry = JSONObject()
                    .put("ct", rec.ct)
                    .put("iv", rec.iv)
                if (rec.keyAlias.isNotBlank() && rec.keyAlias != DEFAULT_KEY_ALIAS) {
                    entry.put("ka", rec.keyAlias)
                }
                map.put(u, entry)
            }
            root.put("order", order)
            root.put("accounts", map)
            return root.toString()
        }

        fun upsertVaultAccount(
            state: AccountVaultState,
            username: String,
            record: EncryptedAccountRecord
        ): AccountVaultState {
            val cleanUser = username.trim().uppercase()
            if (cleanUser.isEmpty()) return state
            val next = LinkedHashMap<String, EncryptedAccountRecord>()
            next[cleanUser] = record
            for ((u, rec) in state.accounts) {
                if (u != cleanUser) next[u] = rec
            }
            return AccountVaultState(active = cleanUser, accounts = next)
        }

        fun switchVaultAccount(state: AccountVaultState, username: String): AccountVaultState? {
            val cleanUser = username.trim().uppercase()
            val target = state.accounts[cleanUser] ?: return null
            val next = LinkedHashMap<String, EncryptedAccountRecord>()
            next[cleanUser] = target
            for ((u, rec) in state.accounts) {
                if (u != cleanUser) next[u] = rec
            }
            return AccountVaultState(active = cleanUser, accounts = next)
        }

        fun removeVaultAccount(state: AccountVaultState, username: String): AccountVaultState {
            val cleanUser = username.trim().uppercase()
            val next = LinkedHashMap<String, EncryptedAccountRecord>()
            for ((u, rec) in state.accounts) {
                if (u != cleanUser) next[u] = rec
            }
            val nextActive = if (state.active != cleanUser && next.containsKey(state.active)) {
                state.active
            } else {
                next.keys.firstOrNull().orEmpty()
            }
            return AccountVaultState(active = nextActive, accounts = next)
        }
    }

    private fun getExistingKey(alias: String = DEFAULT_KEY_ALIAS): SecretKey? {
        val ks = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
        return ks.getKey(alias, null) as? SecretKey
    }

    private fun getOrCreateKey(alias: String = DEFAULT_KEY_ALIAS): SecretKey {
        val existing = getExistingKey(alias)
        if (existing != null) return existing
        val gen = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore")
        val spec = KeyGenParameterSpec.Builder(
            alias,
            KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT
        )
            .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
            .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
            .setKeySize(256)
            .build()
        gen.init(spec)
        return gen.generateKey()
    }

    private fun readVault(): AccountVaultState {
        return parseVault(
            vaultJson = prefs.getString(KEY_VAULT_JSON, null),
            legacyUser = prefs.getString(KEY_USER, null),
            legacyCt = prefs.getString(KEY_PASS_CT, null),
            legacyIv = prefs.getString(KEY_PASS_IV, null)
        )
    }

    private fun writeVault(state: AccountVaultState) {
        val editor = prefs.edit()
        if (state.accounts.isEmpty()) {
            editor.remove(KEY_VAULT_JSON)
                .remove(KEY_USER)
                .remove(KEY_PASS_CT)
                .remove(KEY_PASS_IV)
        } else {
            val activeRec = state.accounts[state.active]
            editor.putString(KEY_VAULT_JSON, serializeVault(state))
            if (activeRec != null && activeRec.keyAlias == DEFAULT_KEY_ALIAS) {
                editor.putString(KEY_USER, state.active)
                    .putString(KEY_PASS_CT, activeRec.ct)
                    .putString(KEY_PASS_IV, activeRec.iv)
            } else {
                editor.remove(KEY_USER)
                    .remove(KEY_PASS_CT)
                    .remove(KEY_PASS_IV)
            }
        }
        editor.apply()
    }

    private fun decrypt(rec: EncryptedAccountRecord): String? {
        return try {
            val alias = rec.keyAlias.ifBlank { DEFAULT_KEY_ALIAS }
            val key = getExistingKey(alias) ?: return null
            val cipher = Cipher.getInstance(TRANSFORMATION)
            val spec = GCMParameterSpec(128, Base64.decode(rec.iv, Base64.NO_WRAP))
            cipher.init(Cipher.DECRYPT_MODE, key, spec)
            val plain = cipher.doFinal(Base64.decode(rec.ct, Base64.NO_WRAP)).toString(Charsets.UTF_8)
            plain.ifEmpty { null }
        } catch (_: Exception) {
            null
        }
    }

    private fun recreateKey(alias: String = DEFAULT_KEY_ALIAS): SecretKey {
        try {
            val ks = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
            if (ks.containsAlias(alias)) ks.deleteEntry(alias)
        } catch (_: Exception) {
        }
        return getOrCreateKey(alias)
    }

    fun save(username: String, password: String): Boolean = synchronized(vaultLock) {
        val cleanUser = username.trim().uppercase()
        if (cleanUser.isEmpty() || password.isEmpty()) return false
        fun encryptWith(key: SecretKey, alias: String): EncryptedAccountRecord {
            val cipher = Cipher.getInstance(TRANSFORMATION)
            cipher.init(Cipher.ENCRYPT_MODE, key)
            val ct = Base64.encodeToString(cipher.doFinal(password.toByteArray(Charsets.UTF_8)), Base64.NO_WRAP)
            val iv = Base64.encodeToString(cipher.iv, Base64.NO_WRAP)
            return EncryptedAccountRecord(ct = ct, iv = iv, keyAlias = alias)
        }

        val currentVault = readVault()
        var rotatedDefaultKey = false
        val rec = try {
            encryptWith(getOrCreateKey(DEFAULT_KEY_ALIAS), DEFAULT_KEY_ALIAS)
        } catch (firstErr: Exception) {
            if (!isPermanentKeyFailure(firstErr)) {
                try {
                    encryptWith(getOrCreateKey(DEFAULT_KEY_ALIAS), DEFAULT_KEY_ALIAS)
                } catch (_: Exception) {
                    return false
                }
            } else {
                val otherUsesDefaultAndWorks = currentVault.accounts.any { (u, r) ->
                    u != cleanUser && r.keyAlias == DEFAULT_KEY_ALIAS && decrypt(r) != null
                }
                if (otherUsesDefaultAndWorks) {
                    val freshAlias = "${DEFAULT_KEY_ALIAS}_${System.currentTimeMillis()}"
                    try {
                        encryptWith(getOrCreateKey(freshAlias), freshAlias)
                    } catch (_: Exception) {
                        return false
                    }
                } else {
                    try {
                        rotatedDefaultKey = true
                        encryptWith(recreateKey(DEFAULT_KEY_ALIAS), DEFAULT_KEY_ALIAS)
                    } catch (_: Exception) {
                        return false
                    }
                }
            }
        }
        val baseVault = if (rotatedDefaultKey) {
            val surviving = LinkedHashMap<String, EncryptedAccountRecord>()
            for ((u, r) in currentVault.accounts) {
                if (u != cleanUser && r.keyAlias != DEFAULT_KEY_ALIAS && decrypt(r) != null) {
                    surviving[u] = r
                }
            }
            AccountVaultState(active = currentVault.active, accounts = surviving)
        } else {
            currentVault
        }
        val next = upsertVaultAccount(baseVault, cleanUser, rec)
        writeVault(next)
        memCachedCreds = Pair(cleanUser, password)
        clearSessionCache(cleanUser)
        return true
    }

    fun load(): Pair<String, String>? {
        val snap = synchronized(vaultLock) {
            val vault = readVault()
            if (vault.active.isEmpty()) {
                memCachedCreds = null
                return null
            }
            val cached = memCachedCreds
            if (cached != null && cached.first == vault.active) {
                return cached
            }
            val rec = vault.accounts[vault.active] ?: return null
            Pair(vault.active, rec)
        }
        val plain = decrypt(snap.second) ?: return null
        val pair = Pair(snap.first, plain)
        synchronized(vaultLock) {
            if (readVault().active == snap.first) {
                memCachedCreds = pair
            }
        }
        return pair
    }

    fun listAccounts(): List<String> = synchronized(vaultLock) { readVault().orderedUsernames() }

    fun activeUsername(): String = synchronized(vaultLock) { readVault().active }

    fun switchTo(username: String): Pair<String, String>? {
        val target = synchronized(vaultLock) {
            val next = switchVaultAccount(readVault(), username) ?: return null
            val rec = next.accounts[next.active] ?: return null
            Pair(next.active, rec)
        }
        val plain = decrypt(target.second) ?: return null
        val pair = Pair(target.first, plain)
        synchronized(vaultLock) {
            val next = switchVaultAccount(readVault(), target.first) ?: return null
            writeVault(next)
            memCachedCreds = pair
        }
        return pair
    }

    fun removeAccount(username: String): String = synchronized(vaultLock) {
        val cleanUser = username.trim().uppercase()
        val next = removeVaultAccount(readVault(), cleanUser)
        writeVault(next)
        if (memCachedCreds?.first == cleanUser || next.active.isEmpty()) {
            memCachedCreds = null
        }
        clearSessionCache(cleanUser)
        return next.active
    }

    fun saveSessionCache(
        username: String,
        session: PortalSession?,
        semesterId: String,
        openClass: ClassSession? = null,
        clearOpenClass: Boolean = false
    ): Boolean {
        val cleanUser = username.trim().uppercase()
        if (cleanUser.isEmpty()) return false
        val effectiveOpen = when {
            clearOpenClass -> null
            openClass != null -> openClass
            else -> loadSessionCache(cleanUser, todayIso = AttendanceClient.getMytDateIso())?.openClass
        }
        val rawJson = AttendanceClient.serializeSessionCache(
            session = session,
            semesterId = semesterId,
            openClass = effectiveOpen
        ) ?: return false
        return try {
            val key = getOrCreateKey(DEFAULT_KEY_ALIAS)
            val cipher = Cipher.getInstance(TRANSFORMATION)
            cipher.init(Cipher.ENCRYPT_MODE, key)
            val ct = Base64.encodeToString(cipher.doFinal(rawJson.toByteArray(Charsets.UTF_8)), Base64.NO_WRAP)
            val iv = Base64.encodeToString(cipher.iv, Base64.NO_WRAP)
            val envelope = JSONObject().put("ct", ct).put("iv", iv).put("ka", DEFAULT_KEY_ALIAS).toString()
            prefs.edit().putString("$KEY_SESSION_PREFIX$cleanUser", envelope).apply()
            true
        } catch (_: Exception) {
            false
        }
    }

    fun loadSessionCache(username: String, todayIso: String? = null): CachedPortalSession? {
        val cleanUser = username.trim().uppercase()
        if (cleanUser.isEmpty()) return null
        val rawEnv = prefs.getString("$KEY_SESSION_PREFIX$cleanUser", null) ?: return null
        return try {
            val obj = JSONObject(rawEnv)
            val ct = obj.optStr("ct")
            val iv = obj.optStr("iv")
            val ka = obj.optStr("ka").ifBlank { DEFAULT_KEY_ALIAS }
            if (ct.isEmpty() || iv.isEmpty()) return null
            val plain = decrypt(EncryptedAccountRecord(ct = ct, iv = iv, keyAlias = ka)) ?: return null
            AttendanceClient.deserializeSessionCache(plain, todayIso = todayIso)
        } catch (_: Exception) {
            null
        }
    }

    fun clearSessionCache(username: String? = null) {
        val cleanUser = username?.trim()?.uppercase().orEmpty()
        val editor = prefs.edit()
        if (cleanUser.isNotEmpty()) {
            editor.remove("$KEY_SESSION_PREFIX$cleanUser")
        } else {
            for (k in prefs.all.keys) {
                if (k.startsWith(KEY_SESSION_PREFIX)) editor.remove(k)
            }
        }
        editor.apply()
    }
}
