#!/usr/bin/env python3
"""
Interactive CLI client for the Argus ProductionUtils dispatcher.

Mirrors tests/poly_cli.py, but speaks ProductionUtils' encrypted envelope
(argus/production/__init__.py:ProductionUtils).

Usage:
    python tests/production_cli.py --dispatcher-id ib.core --key-name mykey --port 9990
    python tests/production_cli.py ... --test     # run the security gauntlet and exit

Protocol:
    P1 framing: ~NNNN|<json-payload>
    Request:  {"idx": <key_name>, "correlation_id": <uuid>,
               "action": b64(AES-256-GCM({"raw": <str>, "nonce": <unix ts>}, aad=b"action:<dispatcher_id>")),
               "data":   b64(AES-256-GCM({"raw": <any>, "nonce": <same ts>}, aad=b"data:<dispatcher_id>"))}
    The AAD binds a request to one dispatcher, so --dispatcher-id must be the server's exact id;
    a mismatch is answered with UNAUTHENTICATED. Replies are bound the same way.
    Success replies carry encrypted "action"/"data". Error replies are plaintext with an
    integer "error" (see ERROR_CODES). The server only accepts a nonce within 1s of its
    own clock, so keep both machines NTP-synced.

The key is read from --key-path, else ~/.argus/pky/<dispatcher_id>/<key_name>, else
~/.argus/pky/root/<key_name>. It is never printed or sent.
"""

import argparse
import json
import os
import socket
import sys
import time
import uuid
from base64 import b64decode, b64encode
from pathlib import Path
from typing import Any, Callable, Optional, Tuple

from Crypto.Cipher import AES

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from argus import protocol

# Wire contract; must match argus/production/_aes.py. Deliberately re-implemented rather than
# imported: importing argus.production pulls in the whole server stack.
_IV_LEN = 12
_TAG_LEN = 16

# Must match argus/production/__init__.py:ErrCodes
ERROR_CODES = {
    1: "UNAUTHENTICATED",
    2: "PROTOCOL_ERROR",
    3: "INTERNAL_ERROR",
    4: "API_UNAVAILABLE",
    5: "UNDERPRIVILEGED",
    6: "MISSING_FIELDS",
}

# utils3's Server reads 1024 bytes at a time and ProductionUtils does not reassemble chunks.
SERVER_RECV_CHUNK = 1024


# =============================================================================
# Crypto
# =============================================================================

def aad(field: str, dispatcher_id: str) -> bytes:
    """Additional authenticated data for the "action" or "data" field; see _aes.aad."""
    return f"{field}:{dispatcher_id}".encode()


def encrypt_field(key: bytes, obj: Any, associated: bytes) -> str:
    iv = os.urandom(_IV_LEN)
    cipher = AES.new(key, AES.MODE_GCM, nonce=iv)
    cipher.update(associated)
    ciphertext, tag = cipher.encrypt_and_digest(json.dumps(obj).encode())
    return b64encode(iv + ciphertext + tag).decode()


def decrypt_field(key: bytes, payload_b64: str, associated: bytes) -> str:
    raw = b64decode(payload_b64, validate=True)
    cipher = AES.new(key, AES.MODE_GCM, nonce=raw[:_IV_LEN])
    cipher.update(associated)
    return cipher.decrypt_and_verify(raw[_IV_LEN:-_TAG_LEN], raw[-_TAG_LEN:]).decode()


def resolve_key_path(dispatcher_id: str, key_name: str, explicit: Optional[str]) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    base = Path.home() / ".argus" / "pky"
    for folder in (dispatcher_id, "root"):
        candidate = base / folder / key_name
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(f"No key named {key_name!r} in {base}/{dispatcher_id} or {base}/root")


def load_key(path: Path) -> bytes:
    if path.stat().st_mode & 0o077:
        raise PermissionError(f"{path} is readable by others; run: chmod 600 {path}")
    key = path.read_bytes()
    if len(key) != 32:
        raise ValueError(f"{path} must be exactly 32 bytes (AES-256)")
    return key


# =============================================================================
# Client
# =============================================================================

class ProductionError(Exception):
    """The server answered with an ErrCodes value."""

    def __init__(self, code: Any):
        self.code = code
        super().__init__(f"{ERROR_CODES.get(code, 'UNKNOWN')} ({code})")


class ProductionClient:
    """Client for the Argus ProductionUtils dispatcher."""

    def __init__(self, host: str, port: int, key: bytes, key_name: str, dispatcher_id: str):
        self.host = host
        self.port = port
        self.key = key
        self.key_name = key_name
        self.dispatcher_id = dispatcher_id
        self.socket: Optional[socket.socket] = None
        self._buffer = b""

    def connect(self) -> None:
        try:
            self.socket = socket.create_connection((self.host, self.port), timeout=10)
        except OSError as e:
            raise ConnectionError(f"Could not connect to {self.host}:{self.port} - {e}")
        self._buffer = b""

    def disconnect(self) -> None:
        if self.socket:
            self.socket.close()
            self.socket = None

    def build_envelope(self, action: str, data: Any = None, nonce: Optional[float] = None) -> dict:
        nonce = time.time() if nonce is None else nonce
        return {
            "idx": self.key_name,
            "correlation_id": str(uuid.uuid4()),
            "action": encrypt_field(self.key, {"raw": action, "nonce": nonce}, aad("action", self.dispatcher_id)),
            # always sent, even when empty: the server requires it
            "data": encrypt_field(self.key, {"raw": data, "nonce": nonce}, aad("data", self.dispatcher_id)),
        }

    def send_raw(self, packet: bytes, timeout: float) -> dict:
        """Send pre-framed bytes and return the next reply. Raises TimeoutError if none comes."""
        if not self.socket:
            raise ConnectionError("Not connected to server")
        self.socket.settimeout(timeout)
        self.socket.sendall(packet)
        while True:
            if len(self._buffer) >= 6:
                end = 6 + int(self._buffer[1:5])
                if len(self._buffer) >= end:
                    frame, self._buffer = self._buffer[:end], self._buffer[end:]
                    return protocol.decompress_p1_response(json.loads(protocol.decode_packet(frame)))
            chunk = self.socket.recv(65536)
            if not chunk:
                raise ConnectionError("Server closed the connection")
            self._buffer += chunk

    def send_envelope(self, envelope: dict, timeout: float = 10) -> dict:
        return self.send_raw(protocol.encode_packet(json.dumps(envelope).encode()), timeout)

    def request(self, action: str, data: Any = None, timeout: float = 10) -> Tuple[Any, float]:
        """Send one encrypted request; return (decrypted response, round-trip seconds)."""
        envelope = self.build_envelope(action, data)
        size = len(protocol.encode_packet(json.dumps(envelope).encode()))
        if size > SERVER_RECV_CHUNK:
            print(f"  ⚠ Request is {size} bytes; the server currently cannot receive more than {SERVER_RECV_CHUNK}")

        start = time.perf_counter()
        try:
            reply = self.send_envelope(envelope, timeout)
        except TimeoutError:
            # A late reply would be mistaken for the next request's, so start a fresh stream.
            self.disconnect()
            self.connect()
            raise TimeoutError("No reply from server (unknown key name, or the server handler crashed)")
        elapsed = time.perf_counter() - start

        matched = reply.get("correlation_id") == envelope["correlation_id"]
        if not matched:
            # e.g. an oversized request yields one error per chunk; drop the rest of the stream
            self.disconnect()
            self.connect()
        if reply.get("error") is not None:
            raise ProductionError(reply["error"])
        if not matched:
            raise ValueError("Reply correlation_id does not match the request")
        # Decrypting also authenticates the server: only a holder of our key can produce this.
        if decrypt_field(self.key, reply["action"], aad("action", self.dispatcher_id)) != action:
            raise ValueError("Reply is for a different action")
        return json.loads(decrypt_field(self.key, reply["data"], aad("data", self.dispatcher_id))), elapsed


# =============================================================================
# Security gauntlet
# =============================================================================
#
# Each check states what a secure server SHOULD do. FAIL means the server does something else.
# Every request uses an action name that does not exist, so nothing is ever executed: an
# authenticated request comes back INTERNAL_ERROR, a rejected one with an earlier error code.

PROBE_ACTION = "__gauntlet_probe__"
NO_REPLY = "no reply"
ACCEPTED = "accepted"


def _outcome(client: ProductionClient, send: Callable[[], dict]) -> Any:
    """Run one probe on a fresh connection; return ACCEPTED, NO_REPLY or an error code."""
    client.disconnect()
    client.connect()
    try:
        reply = send()
    except (TimeoutError, ConnectionError):
        return NO_REPLY
    code = reply.get("error")
    return ACCEPTED if code in (None, 3) else code


def _describe(outcome: Any) -> str:
    return outcome if isinstance(outcome, str) else ERROR_CODES.get(outcome, str(outcome))


def run_gauntlet(client: ProductionClient, key_path: Path, timeout: float = 3.0) -> bool:
    def send(envelope: dict) -> dict:
        return client.send_envelope(envelope, timeout)

    def probe(**overrides) -> Callable[[], dict]:
        def _send():
            envelope = client.build_envelope(PROBE_ACTION)
            for field, value in overrides.items():
                if value is None:
                    envelope.pop(field)
                else:
                    envelope[field] = value
            return send(envelope)

        return _send

    def wrong_key():
        other = ProductionClient(client.host, client.port, os.urandom(32), client.key_name, client.dispatcher_id)
        return send(other.build_envelope(PROBE_ACTION))

    def other_dispatcher():
        other = ProductionClient(client.host, client.port, client.key, client.key_name,
                                 client.dispatcher_id + ".other")
        return send(other.build_envelope(PROBE_ACTION))

    def swapped_fields():
        envelope = client.build_envelope(PROBE_ACTION)
        envelope["action"], envelope["data"] = envelope["data"], envelope["action"]
        return send(envelope)

    def replay():
        envelope = client.build_envelope(PROBE_ACTION)
        send(envelope)
        return send(envelope)

    def nonce(value: float) -> Callable[[], dict]:
        return lambda: send(client.build_envelope(PROBE_ACTION, nonce=value))

    def framed(payload: bytes) -> Callable[[], dict]:
        return lambda: client.send_raw(protocol.encode_packet(payload), timeout)

    def traversal():
        envelope = client.build_envelope(PROBE_ACTION)
        # Resolves to the same key file, but only if the server lets idx contain a path.
        envelope["idx"] = f"../{key_path.parent.name}/{key_path.name}"
        return send(envelope)

    def large_request():
        return send(client.build_envelope(PROBE_ACTION, data="x" * 2000))

    # (name, probe, acceptable outcomes)
    checks = [
        ("valid request is accepted", probe(), {ACCEPTED}),
        ("wrong key is rejected", wrong_key, {1}),
        ("request for another dispatcher is rejected", other_dispatcher, {1}),
        ("swapped action/data blobs are rejected", swapped_fields, {1}),
        ("replayed request is rejected", replay, {1}),
        ("stale nonce is rejected", nonce(time.time() - 60), {1}),
        ("future nonce is rejected", nonce(time.time() + 60), {1}),
        ("NaN nonce is rejected", nonce(float("nan")), {1, 2}),
        ("missing idx is rejected", probe(idx=None), {6}),
        ("non-JSON payload is rejected", framed(b"not json"), {2}),
        ("non-object JSON gets an error reply", framed(b"[]"), {2}),
        ("missing data field gets a reply", probe(data=None), {ACCEPTED, 2, 6}),
        ("unknown key name gets UNAUTHENTICATED", probe(idx="no-such-key-" + uuid.uuid4().hex[:8]), {1}),
        ("directory as key name gets UNAUTHENTICATED", probe(idx="."), {1}),
        ("path in key name is rejected", traversal, {1}),
        ("request over 1KB is received", large_request, {ACCEPTED}),
    ]

    # The traversal probe only means something if the key sits where the server would look.
    if key_path.parent.parent.name != "pky":
        checks = [c for c in checks if c[1] is not traversal]
        print("  - skipping path traversal check (key is not under a pky/<folder>/ directory)")

    print("\nProductionUtils security gauntlet\n" + "=" * 50)
    failures = 0
    for name, run, expected in checks:
        outcome = _outcome(client, run)
        ok = outcome in expected
        failures += not ok
        print(f"  {'✓ PASS' if ok else '✗ FAIL'}  {name:<46} got: {_describe(outcome)}")
        if name == "valid request is accepted" and not ok:
            print("\nBaseline failed, so the other results would be meaningless. Check key, idx and clocks.")
            return False
    print("=" * 50)
    print(f"  {len(checks) - failures}/{len(checks)} passed")
    client.disconnect()
    client.connect()
    return failures == 0


# =============================================================================
# Interactive mode
# =============================================================================

def print_banner(client: ProductionClient):
    print("\n" + "=" * 50)
    print("  Argus ProductionUtils Interactive CLI")
    print(f"  Connected to {client.host}:{client.port} (key: {client.key_name})")
    print("  Type 'help' for commands, 'quit' to exit")
    print("=" * 50 + "\n")


def print_help():
    print("\nAvailable commands:")
    print("  call <action> [json]  - Send an encrypted request (e.g. call status {\"verbose\": true})")
    print("  auth                  - Check that the server accepts your key (runs nothing)")
    print("  version               - Argus version, git branch and commit")
    print("  update                - git pull on the server, like runtime.py --update (root key)")
    print("  restart               - Restart the server process (root key)")
    print("  test | gauntlet       - Run the security gauntlet")
    print("  clear                 - Clear screen")
    print("  help                  - Show this help")
    print("  quit                  - Exit the program")
    print()


def check_auth(client: ProductionClient) -> float:
    """An unknown action that gets INTERNAL_ERROR has passed decryption and replay checks."""
    start = time.perf_counter()
    try:
        client.request(PROBE_ACTION, timeout=5)
    except ProductionError as e:
        if e.code != 3:
            raise
    return time.perf_counter() - start


def wait_for_restart(client: ProductionClient, delay: float, patience: float = 60):
    """Wait out the old process, then reconnect until the new one answers."""
    client.disconnect()
    time.sleep(delay + 0.5)
    deadline = time.time() + patience
    while time.time() < deadline:
        try:
            client.connect()
            check_auth(client)
            print("✓ Server is back")
            return
        except (OSError, ConnectionError):
            client.disconnect()
            time.sleep(1)
    print(f"✗ Server did not come back within {patience:.0f}s")


def interactive_loop(client: ProductionClient, key_path: Path):
    print_banner(client)
    while True:
        try:
            query = input("prod> ").strip()
            if not query:
                continue
            command, _, rest = query.partition(" ")
            command = command.lower()

            if command in ("quit", "exit", "q"):
                print("Goodbye!")
                break
            elif command in ("help", "h", "?"):
                print_help()
            elif command == "clear":
                os.system("clear" if os.name == "posix" else "cls")
                print_banner(client)
            elif command == "auth":
                print(f"✓ Authenticated ({check_auth(client) * 1000:.1f}ms)")
            elif command == "version":
                info, elapsed = client.request("version")
                print(f"✓ Argus {info['version']} ({info['branch']} @ {info['commit']}) ({elapsed * 1000:.1f}ms)")
            elif command == "update":
                # the server allows git pull 120s
                result, _ = client.request("update", timeout=150)
                print(result["output"].rstrip())
                print("✓ Update succeeded; run 'restart' to load it" if result["ok"] else "✗ Update failed")
            elif command == "restart":
                result, _ = client.request("restart")
                print(f"✓ Server restarting in {result['delay_s']}s")
                wait_for_restart(client, result["delay_s"])
            elif command in ("test", "gauntlet"):
                run_gauntlet(client, key_path)
            elif command == "call":
                action, _, payload = rest.strip().partition(" ")
                if not action:
                    print("Usage: call <action> [json]")
                    continue
                data = json.loads(payload) if payload.strip() else None
                response, elapsed = client.request(action, data)
                print(f"✓ {action} ({elapsed * 1000:.1f}ms)")
                print(json.dumps(response, indent=2))
            else:
                print(f"Unknown command: {command}. Type 'help'.")
        except (KeyboardInterrupt, EOFError):
            print("\nGoodbye!")
            break
        except Exception as e:
            print(f"✗ {e}")


def env_ignoring_case(name: str) -> Optional[str]:
    """Same rule as the server: PROD_*_MAPPING_<id> names are case-insensitive, an exact match wins."""
    if name in os.environ:
        return os.environ[name]
    return next((value for key, value in os.environ.items() if key.lower() == name.lower()), None)


def main():
    parser = argparse.ArgumentParser(description="Argus ProductionUtils Interactive CLI Client")
    parser.add_argument("--dispatcher-id", required=True, help="Dispatcher id, e.g. ib.core")
    parser.add_argument("--key-name", required=True, help="Key file name, sent as idx")
    parser.add_argument("--key-path", help="Read the key from this file instead of ~/.argus/pky/...")
    parser.add_argument("--host", help="Default: $PROD_HOST_MAPPING_<id> (.env is not read), else localhost")
    parser.add_argument("--port", type=int, help="Default: $PROD_PORT_MAPPING_<id> (.env is not read)")
    parser.add_argument("--test", action="store_true", help="Run the security gauntlet and exit")
    parser.add_argument("--test-timeout", type=float, default=3.0, help="Seconds to wait per check (default: 3)")
    args = parser.parse_args()

    host = args.host or env_ignoring_case(f"PROD_HOST_MAPPING_{args.dispatcher_id}") or "localhost"
    port = args.port or env_ignoring_case(f"PROD_PORT_MAPPING_{args.dispatcher_id}")
    if not port:
        parser.error("--port is required")

    client = None
    try:
        key_path = resolve_key_path(args.dispatcher_id, args.key_name, args.key_path)
        client = ProductionClient(host, int(port), load_key(key_path), args.key_name, args.dispatcher_id)
        print(f"Connecting to ProductionUtils at {host}:{port}...")
        client.connect()

        if args.test:
            sys.exit(0 if run_gauntlet(client, key_path, args.test_timeout) else 1)

        print(f"✓ Authenticated ({check_auth(client) * 1000:.1f}ms)")
        interactive_loop(client, key_path)
    except KeyboardInterrupt:
        print("\nOperation cancelled.")
    except Exception as e:
        print(f"Error: {e}")
        sys.exit(1)
    finally:
        if client:
            client.disconnect()


if __name__ == "__main__":
    main()
