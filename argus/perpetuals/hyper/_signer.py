"""
`ctypes` bindings for Hyperliquid L1 signing in the Argus Crypto Stack (ACS).

The caller msgpack-packs the action (serialization, not crypto); ACS appends the nonce / vault /
expiry fields, keccak-hashes the result and signs the EIP-712 "phantom agent" struct with
deterministic (RFC 6979) secp256k1. See `argus.perpetuals.hyper.exchange` for the scheme itself.
"""
import ctypes
import threading
from typing import Any, Dict, Optional
from argus.perpetuals.shared import acs
from argus.perpetuals.hyper import _errors as _ers



class _HlSig(ctypes.Structure):
    """Mirrors ACS's `HlSig`. `err` is a heap C string that must be released with `Free`."""
    _fields_ = [
        ('r', ctypes.c_uint8 * 32),
        ('s', ctypes.c_uint8 * 32),
        ('v', ctypes.c_uint8),
        ('err', ctypes.c_void_p),
    ]


_library = None
_library_lock = threading.Lock()


def _get_library() -> ctypes.CDLL:
    """The ACS handle with the Hyperliquid argtypes pinned."""
    global _library
    if _library is not None:
        return _library
    with _library_lock:
        if _library is None:
            lib = acs.load_library()
            lib.HlActionHash.argtypes = [
                ctypes.c_void_p, ctypes.c_size_t, ctypes.c_longlong, ctypes.c_char_p,
                ctypes.c_longlong, ctypes.c_uint8, ctypes.c_void_p,
            ]
            lib.HlActionHash.restype = ctypes.c_int
            lib.HlSignAction.argtypes = [
                ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_longlong,
                ctypes.c_char_p, ctypes.c_longlong, ctypes.c_uint8, ctypes.c_int32,
            ]
            lib.HlSignAction.restype = _HlSig
            lib.Free.argtypes = [ctypes.c_void_p]
            lib.Free.restype = None
            _library = lib
        return _library


def action_hash(
    packed_action: bytes,
    nonce: int,
    vault_address: Optional[str] = None,
    expires_after: Optional[int] = None,
) -> bytes:
    """The 32-byte keccak action hash (the `connectionId` that gets signed)."""
    out = ctypes.create_string_buffer(32)
    status = _get_library().HlActionHash(
        packed_action, len(packed_action), nonce,
        vault_address.encode() if vault_address is not None else None,
        expires_after or 0, expires_after is not None, out,
    )
    if status != 0:
        raise _ers.HyperLiquidError(f"Native signer could not hash the action (vault address {vault_address!r})")
    return out.raw


def sign_action(
    private_key: str,
    packed_action: bytes,
    nonce: int,
    is_mainnet: bool,
    vault_address: Optional[str] = None,
    expires_after: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Sign a packed action. Returns ``{"r", "s", "v"}`` in the shape the exchange endpoint expects,
    with r/s as fixed-width 32-byte hex.

    :raises HyperLiquidError: If the key, vault address or signature operation is rejected.
    """
    library = _get_library()
    signature = library.HlSignAction(
        private_key.encode(), packed_action, len(packed_action), nonce,
        vault_address.encode() if vault_address is not None else None,
        expires_after or 0, expires_after is not None, is_mainnet,
    )
    if signature.err:
        try:
            message = ctypes.cast(signature.err, ctypes.c_char_p).value.decode('utf-8', 'replace')
        finally:
            library.Free(signature.err)
        raise _ers.HyperLiquidError(f"Native signer error: {message}")
    return {
        "r": "0x" + bytes(signature.r).hex(),
        "s": "0x" + bytes(signature.s).hex(),
        "v": int(signature.v),
    }
