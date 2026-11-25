"""Secrets at rest (the WordPress application password): AES-256-GCM, with keys from the
SECRET_KEYS setting, which never reach the database. A database dump alone gives nothing away.

SECRET_KEYS is "id:base64key", or several separated by commas: the first encrypts, any of them
decrypts, so a key can be rotated by putting a new one first and re-saving the secrets. Each
secret is bound to what it's for (e.g. "wordpress:nisargsattva"), so a ciphertext copied to
another brand's row fails to decrypt instead of logging in as that brand."""

import base64
import os
import re

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_ID = re.compile(r"^[A-Za-z0-9_-]+$")


class Keys:
    def __init__(self, value: str) -> None:
        self._keys: dict[str, bytes] = {}
        for item in value.split(","):
            key_id, _, encoded = item.strip().partition(":")
            if not _ID.match(key_id):
                raise ValueError("SECRET_KEYS: each key is id:base64 (`blogwriter secret-key`)")
            try:
                key = base64.b64decode(encoded, validate=True)
            except ValueError:
                raise ValueError(f"SECRET_KEYS: key {key_id} isn't base64") from None
            if len(key) != 32:
                raise ValueError(f"SECRET_KEYS: key {key_id} isn't 32 bytes (AES-256)")
            self._keys[key_id] = key
        self.current = next(iter(self._keys))

    def encrypt(self, plaintext: str, purpose: str) -> str:
        nonce = os.urandom(12)
        sealed = AESGCM(self._keys[self.current]).encrypt(
            nonce, plaintext.encode(), purpose.encode()
        )
        return f"{self.current}:{base64.b64encode(nonce + sealed).decode()}"

    def decrypt(self, token: str, purpose: str) -> str:
        key_id, _, encoded = token.partition(":")
        if key_id not in self._keys:
            raise ValueError(f"encrypted with key {key_id!r}, which isn't in SECRET_KEYS")
        raw = base64.b64decode(encoded)
        try:
            plain = AESGCM(self._keys[key_id]).decrypt(raw[:12], raw[12:], purpose.encode())
        except InvalidTag:
            raise ValueError(f"can't decrypt the {purpose} secret: wrong key, or altered") from None
        return plain.decode()


def new_key(key_id: str) -> str:
    """A SECRET_KEYS entry with a fresh random key."""
    if not _ID.match(key_id):
        raise ValueError("a key id takes letters, digits, - and _")
    return f"{key_id}:{base64.b64encode(os.urandom(32)).decode()}"
