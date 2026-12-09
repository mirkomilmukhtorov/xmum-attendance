package com.xmum.attendance

import java.math.BigInteger

/**
 * Pure-Kotlin 1024-bit RSA password encryption matching XMUM CAS (`cas.xmu.edu.my`).
 * Produces byte-for-byte identical ciphertext to `xmum_attendance/cas_rsa.py`.
 */
object CasRsa {
    private val PUBLIC_EXPONENT = BigInteger.valueOf(0x010001L)
    private val MODULUS = BigInteger(
        "00b5eeb166e069920e80bebd1fea4829d3d1f3216f2aabe79b6c47a3c18dcee5" +
            "fd22c2e7ac519cab59198ece036dcf289ea8201e2a0b9ded307f8fb704136eae" +
            "b670286f5ad44e691005ba9ea5af04ada5367cd724b5a26fdb5120cc95b64316" +
            "04bd219c6b7d83a6f8f24b43918ea988a76f93c333aa5a20991493d4eb1117e7b1",
        16
    )
    private const val CHUNK_SIZE = 126

    fun encrypt(password: String): String {
        if (password.isEmpty()) return ""
        val clean = password.filterNot { it.isWhitespace() }
        if (clean.isEmpty()) return ""

        val paddedLen = ((clean.length + CHUNK_SIZE - 1) / CHUNK_SIZE) * CHUNK_SIZE
        val data = ByteArray(paddedLen)
        for (i in clean.indices) {
            data[i] = (clean[i].code and 0xFF).toByte()
        }

        val out = ArrayList<String>(paddedLen / CHUNK_SIZE)
        var offset = 0
        while (offset < paddedLen) {
            val bigEndian = ByteArray(CHUNK_SIZE)
            for (j in 0 until CHUNK_SIZE) {
                bigEndian[CHUNK_SIZE - 1 - j] = data[offset + j]
            }
            val block = BigInteger(1, bigEndian)
            val enc = block.modPow(PUBLIC_EXPONENT, MODULUS)
            val hexLen = if (enc > BigInteger.ZERO) {
                (((enc.bitLength() - 1) / 16) + 1) * 4
            } else {
                4
            }
            out.add(enc.toString(16).padStart(hexLen, '0'))
            offset += CHUNK_SIZE
        }
        return out.joinToString(" ")
    }
}
