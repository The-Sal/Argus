"""
Hyperliquid signing through the Argus Crypto Stack, checked byte-for-byte against an independent
pure-Python reference (msgpack + eth_utils keccak + eth_account EIP-712). ECDSA here is deterministic
(RFC 6979), so r/s/v must match exactly. Offline: nothing is submitted.
"""
import msgpack
import pytest
from eth_utils import keccak
from eth_account import Account
from eth_account.messages import encode_typed_data

from argus.perpetuals.hyper import _errors as _ers
from argus.perpetuals.hyper import _signer
from argus.perpetuals.hyper import exchange as _exch

TEST_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
TEST_ADDRESS = "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"

ACTIONS = [
    {"type": "order", "grouping": "na",
     "orders": [{"a": 3, "b": True, "p": "50000.5", "s": "0.001", "r": False,
                 "t": {"limit": {"tif": "Gtc"}}, "c": "0x" + "ab" * 16}]},
    {"type": "cancel", "cancels": [{"a": 0, "o": 12345}]},
    {"type": "cancelByCloid", "cancels": [{"asset": 110001, "cloid": "0x" + "cd" * 16}]},
    {"type": "updateLeverage", "asset": 0, "isCross": True, "leverage": 10},
]


def _reference_hash(action, nonce, vault=None, expires=None) -> bytes:
    data = msgpack.packb(action, use_bin_type=True) + nonce.to_bytes(8, "big")
    data += b"\x00" if vault is None else b"\x01" + bytes.fromhex(vault[2:])
    if expires is not None:
        data += b"\x00" + expires.to_bytes(8, "big")
    return keccak(data)


def _reference_signature(connection_id: bytes, is_mainnet: bool) -> dict:
    signed = Account.from_key(TEST_KEY).sign_message(encode_typed_data(full_message={
        "domain": _exch._L1_DOMAIN,
        "types": _exch._L1_TYPES,
        "primaryType": "Agent",
        "message": {"source": "a" if is_mainnet else "b", "connectionId": connection_id},
    }))
    return {"r": "0x" + format(signed["r"], "064x"), "s": "0x" + format(signed["s"], "064x"), "v": signed["v"]}


@pytest.mark.parametrize("action", ACTIONS, ids=lambda a: a["type"])
@pytest.mark.parametrize("vault", [None, "0x" + "12" * 20])
@pytest.mark.parametrize("expires", [None, 1_700_000_123_456])
@pytest.mark.parametrize("is_mainnet", [True, False])
def test_matches_reference(action, vault, expires, is_mainnet):
    nonce = 1_700_000_000_000
    expected_hash = _reference_hash(action, nonce, vault, expires)
    assert _exch.HyperLiquidExchange.action_hash(action, nonce, vault, expires) == expected_hash
    packed = msgpack.packb(action, use_bin_type=True)
    signature = _signer.sign_action(TEST_KEY, packed, nonce, is_mainnet, vault, expires)
    assert signature == _reference_signature(expected_hash, is_mainnet)


@pytest.mark.parametrize("key", [TEST_KEY, TEST_KEY[2:], "0X" + TEST_KEY[2:], f"  {TEST_KEY}\n"])
def test_exchange_accepts_the_key_spellings_eth_account_did(key):
    exchange = _exch.HyperLiquidExchange(TEST_ADDRESS, key)
    expected = _reference_signature(_reference_hash(ACTIONS[1], 1), True)
    assert exchange.sign_action(ACTIONS[1], 1) == expected


@pytest.mark.parametrize("key", ["", "0x1234", "zz" * 32, "00" * 32])
def test_bad_key_fails_at_construction(key):
    with pytest.raises(_ers.HyperLiquidError):
        _exch.HyperLiquidExchange(TEST_ADDRESS, key)


def test_bad_vault_address_raises():
    with pytest.raises(_ers.HyperLiquidError):
        _exch.HyperLiquidExchange.action_hash(ACTIONS[1], 1, vault_address="0x1234")
