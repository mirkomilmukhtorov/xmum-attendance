"""Pure-Python RSA encryption matching cas.xmu.edu.my's client-side Barrett RSA engine."""

PUBLIC_EXPONENT = 0x010001
MODULUS_HEX = (
    "00b5eeb166e069920e80bebd1fea4829d3d1f3216f2aabe79b6c47a3c18dcee5"
    "fd22c2e7ac519cab59198ece036dcf289ea8201e2a0b9ded307f8fb704136eae"
    "b670286f5ad44e691005ba9ea5af04ada5367cd724b5a26fdb5120cc95b64316"
    "04bd219c6b7d83a6f8f24b43918ea988a76f93c333aa5a20991493d4eb1117e7b1"
)
MODULUS = int(MODULUS_HEX, 16)
CHUNK_SIZE = 2 * ((MODULUS.bit_length() - 1) // 16)  # 126 bytes


def encrypt_cas_password(password: str) -> str:
    """Encrypt a plaintext CAS password into the 256-char hex string expected by cas.xmu.edu.my."""
    if not password:
        return ""
    clean = "".join(str(password).split())
    if not clean:
        return ""
    data = [ord(ch) & 0xFF for ch in clean]
    while len(data) % CHUNK_SIZE != 0:
        data.append(0)

    out = []
    for i in range(0, len(data), CHUNK_SIZE):
        chunk = data[i : i + CHUNK_SIZE]
        block = int.from_bytes(bytes(chunk), "little")
        enc = pow(block, PUBLIC_EXPONENT, MODULUS)
        hex_len = ((enc.bit_length() - 1) // 16 + 1) * 4 if enc > 0 else 4
        out.append(f"{enc:0{hex_len}x}")
    return " ".join(out)
