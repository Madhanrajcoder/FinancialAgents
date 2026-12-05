import base64
import os
from uuid import UUID

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class VaultCipher:
    def __init__(self, key_hex: str):
        key = bytes.fromhex(key_hex)
        if len(key) != 32:
            raise ValueError("MASTER_KEK_HEX must encode exactly 32 bytes")
        self.cipher = AESGCM(key)

    def encrypt(self, value: str, user_id: UUID, field: str) -> str:
        nonce = os.urandom(12)
        aad = f"fin-agent:v1:{user_id}:{field}".encode()
        ciphertext = self.cipher.encrypt(nonce, value.encode(), aad)
        return "v1." + base64.urlsafe_b64encode(nonce + ciphertext).decode()

    def decrypt(self, value: str, user_id: UUID, field: str) -> str:
        if not value.startswith("v1."):
            raise ValueError("Unsupported vault ciphertext version")
        raw = base64.b64decode(value[3:], altchars=b"-_", validate=True)
        aad = f"fin-agent:v1:{user_id}:{field}".encode()
        return self.cipher.decrypt(raw[:12], raw[12:], aad).decode()
