"""Secrets at rest: a round trip, binding to a purpose, tampering, unknown keys, rotation."""

import base64

import pytest

from blogwriter import crypto


def _keys(*ids: str) -> crypto.Keys:
    return crypto.Keys(",".join(crypto.new_key(i) for i in ids))


def test_a_secret_comes_back_only_for_its_purpose() -> None:
    keys = _keys("k1")

    sealed = keys.encrypt("abcd efgh", "wordpress:acme")

    assert sealed.startswith("k1:") and "abcd" not in sealed
    assert keys.decrypt(sealed, "wordpress:acme") == "abcd efgh"
    with pytest.raises(ValueError, match="can't decrypt"):
        keys.decrypt(sealed, "wordpress:other-brand")


def test_each_encryption_differs() -> None:
    keys = _keys("k1")
    assert keys.encrypt("same", "p") != keys.encrypt("same", "p")


def test_an_altered_secret_fails() -> None:
    keys = _keys("k1")
    key_id, encoded = keys.encrypt("secret", "p").split(":")
    raw = bytearray(base64.b64decode(encoded))
    raw[-1] ^= 1

    with pytest.raises(ValueError, match="altered"):
        keys.decrypt(f"{key_id}:{base64.b64encode(bytes(raw)).decode()}", "p")


def test_a_rotated_key_still_decrypts_old_secrets() -> None:
    old = crypto.new_key("k1")
    sealed = crypto.Keys(old).encrypt("secret", "p")
    rotated = crypto.Keys(f"{crypto.new_key('k2')},{old}")

    assert rotated.current == "k2"
    assert rotated.decrypt(sealed, "p") == "secret"
    assert rotated.encrypt("secret", "p").startswith("k2:")
    with pytest.raises(ValueError, match="isn't in SECRET_KEYS"):
        _keys("k3").decrypt(sealed, "p")


@pytest.mark.parametrize(
    "value", ["no-colon", "k1:not base64!", f"k1:{base64.b64encode(b'short').decode()}", "bad id:x"]
)
def test_bad_keys_are_refused(value: str) -> None:
    with pytest.raises(ValueError, match="SECRET_KEYS"):
        crypto.Keys(value)
