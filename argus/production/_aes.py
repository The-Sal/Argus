"""
This is the ONLY file within the entire argus package that will read from the ~/.argus/pkey/* and is available as source for audit.
"""
import re
from pathlib import Path
from Crypto.Cipher import AES
from os import stat as os_stat, urandom
from base64 import b64encode, b64decode

_NONCE_LEN = 12  # GCM standard IV size (16-byte IVs force the slower GHASH path; 12 is the norm)
_TAG_LEN = 16


def aad(field: str, dispatcher_id: str) -> bytes:
    """
    The GCM additional authenticated data for one field ("action" or "data") of a message to or from
    `dispatcher_id`: b"<field>:<dispatcher_id>". It is never read from the wire; both ends build it from
    what they already know, and decryption fails if they disagree. So a ciphertext cannot be moved into
    the other field, or delivered to a different dispatcher (the root key works on all of them).
    """
    return f"{field}:{dispatcher_id}".encode()

# A key name comes off the wire, so it must be a bare file name: no separators, no leading dot.
_KEY_NAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,127}")
ROOT_FOLDER = "root"

class ProductionCryptoError(Exception):
    """Single failure type; maps to ErrCodes upstream. Never leaks details."""

def load_keys(dispatcher_id: str, key_name: str) -> list[tuple[bytes, bool]]:
    """
    Every key called `key_name` that may talk to this dispatcher, as (key, is_root) pairs: the
    dispatcher's own and/or the root one. Privilege comes from the folder a key was read from,
    never from anything the client says.
    """
    if not isinstance(key_name, str) or not _KEY_NAME_RE.fullmatch(key_name):
        raise ProductionCryptoError("Invalid key name.")
    keys = []
    for folder in dict.fromkeys((dispatcher_id, ROOT_FOLDER)):
        path = Path.home() / ".argus" / "pky" / folder / key_name
        if path.is_file():
            keys.append((_read_key(path), folder == ROOT_FOLDER))
    if not keys:
        raise ProductionCryptoError("No such key.")
    return keys

def _read_key(path: Path) -> bytes:
    mode = os_stat(path).st_mode
    if mode & 0o077:  # group/world readable
        raise ProductionCryptoError("You must not make your private key readable by others.")
    raw = path.read_bytes()
    if len(raw) != 32:  # AES-256
        raise ProductionCryptoError()
    return raw

def encrypt_field(key: bytes, plaintext: str, associated: bytes) -> str:
    iv = urandom(_NONCE_LEN)
    c = AES.new(key, AES.MODE_GCM, nonce=iv)
    c.update(associated)  # see aad()
    ct, tag = c.encrypt_and_digest(plaintext.encode())
    return b64encode(iv + ct + tag).decode()

def decrypt_field(key: bytes, payload_b64: str, associated: bytes) -> str:
    try:
        raw = b64decode(payload_b64, validate=True)
        if len(raw) < _NONCE_LEN + _TAG_LEN:
            raise ProductionCryptoError("There is not enough data to decrypt.")
        iv, ct, tag = raw[:_NONCE_LEN], raw[_NONCE_LEN:-_TAG_LEN], raw[-_TAG_LEN:]
        c = AES.new(key, AES.MODE_GCM, nonce=iv)
        c.update(associated)
        return c.decrypt_and_verify(ct, tag).decode()
    except Exception as e:
        raise ProductionCryptoError("Failed to decrypt the field.") from e

