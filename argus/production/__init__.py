"""
This module contains the production niceties that Argus exposes for sysadmins to manage
and configure Argus in a production environment. It can do highly privileged tasks such
as swaping the .env file, restarting the server, updating (trusts PATH git) and more.
For this reason the server requires ahead of time authentication from all clients.
The server uses AES-256-GCM encryption to secure communication on the wire and also for authentication.
Clients that want to access this server must install their AES-256 key at ~/.argus/pky/<dispatcher_id>/<key_name>.
This module is not compatible with the SECURE ENCLAVE encrypted .env files as they require user to be biometrically present.
If the .env is encrypted (.env.enc.se) then this module will be deactivated (ignoring any flags/envars to enable production).
Dispatcher ID is the same as the cli flag used to select dispatchers (i.e., ib.core, etc...). There is also a special
path ~/.argus/pky/root/<key_name> this is the root key and works with every dispatcher. Certain functionality is restricted
only to the root key.
Every message is encrypted for one specific dispatcher ID (see ProductionUtils), so a client must know the ID of
the dispatcher it is talking to.
"""
import os
import sys
import json
import socket
import threading
import traceback
import subprocess
from pathlib import Path
from argus import protocol, __version__
from argus.production import _aes, _replay
from argus.perpetuals.shared import errors as ers
from argus._argus_utils import SECURE_ENV_VAR_LOADER
from argus.perpetuals.shared import BaseDispatcher, PrintInterface, ArgsObject, OutboundMessage


_REPO_DIR = Path(__file__).resolve().parents[2]
_ROOT_ONLY_ACTIONS = frozenset({"restart", "update"})
_RESTART_DELAY_S = 1.0  # long enough for the reply to reach the client
_UPDATE_TIMEOUT_S = 120


def _env_ignoring_case(name: str):
    """
    The environment variable `name`, matched case-insensitively, or None. An exact match wins; otherwise
    variants that disagree raise ValueError, since picking one would be a guess.
    """
    if name in os.environ:
        return os.environ[name]
    values = {value for key, value in os.environ.items() if key.lower() == name.lower()}
    if len(values) > 1:
        raise ValueError(f"conflicting values for {name} under different capitalisations")
    return values.pop() if values else None


class ErrCodes:
    UNAUTHENTICATED = 1  # unable to encrypt/no key on disk/etc...
    PROTOCOL_ERROR = 2  # failure to adhere to protocol spec (p1)
    INTERNAL_ERROR = 3  # internal exception
    API_UNAVAILABLE = 4  # api is not available for this dispatcher
    UNDERPRIVILEGED = 5  # wrong privilege
    MISSING_FIELDS = 6  # missing required fields


class ProductionUtils(BaseDispatcher):
    """
    Production utils uses BaseDispatcher as it's server, while the envelope is near-identical to all other v2 dispatchers
    there is an important difference. The server requires that all clients must encrypt their "action" field
    with AES-256 then base64 encode it. The same applies to the "data" field. Another change is within the action/data
    fields they must strictly be dicts both with the keys:
        "raw": -> passed into the server fn (i.e., if this was the action field it would have a str for the endpoint and for data whatever the payload is)
        "nonce": -> client-side unix timestamp of when the request was sent
    You are also required to give "idx" key which corresponds to <key_name>
    Both fields, in requests and in responses, are bound to the dispatcher through the GCM additional
    authenticated data: b"action:<dispatcher_id>" and b"data:<dispatcher_id>", e.g. b"action:ib.core".
    A request therefore only decrypts on the dispatcher it was encrypted for, even with the root key.
    Note: a maximum tolerance of 1s is allowed for the "nonce" field and once used cannot be reused again,
    on this or any other instance on the same machine (see _replay.py).
    All inbound communication with ProductionUtils is logged. The response from the server will follow the regular
    keys action/data/error/correlation_id/compressed. Action/data fields will be AES-256 encrypted then base64 encoded.
    In the event of an error the server will not respond with any traceback information you will only get ErrorCodes defined in production/__init__.py:ErrCodes.

    Note: ProductionUtils unlike most other Argus dispatchers can run multiple instances on the same server as each instance
    only deals with its running dispatchers. Availability of the API depends on access (root/dispatcher-level) and the dispatcher you
    are using. You can declare the hosts/ports of these dispatchers in the .env file using similar syntax to wireproxy:
    PROD_HOST_MAPPING_<DISPATCHER_ID>=, PROD_PORT_MAPPING_<DISPATCHER_ID>=.
    These variable names are case-insensitive (PROD_PORT_MAPPING_HYPERLIQUID works for "hyperliquid").
    runtime.py starts it automatically alongside a dispatcher when both are set for that dispatcher.

    Actions:
        version          -> {"version", "branch", "commit"}
        update  (root)   -> runs `runtime.py --update`; {"ok", "output"}. Does not restart.
        restart (root)   -> re-executes this whole process with its original command line;
                            {"restarting": true, "delay_s"}. State toggled at runtime is lost.
    """

    @staticmethod
    def _boostrap_init(idx: str):
        """
        (host, port) to serve on, or None if ProductionUtils is not configured for this dispatcher.
        Raises ValueError if it is configured but must not or cannot run.
        """
        # checked before loading: this module must never be the reason for a biometric prompt
        encrypted_env = SECURE_ENV_VAR_LOADER.active
        if not encrypted_env:
            SECURE_ENV_VAR_LOADER.load_env()
        host = _env_ignoring_case(f"PROD_HOST_MAPPING_{idx}")
        port = _env_ignoring_case(f"PROD_PORT_MAPPING_{idx}")
        if host is None or port is None:
            return None
        if encrypted_env:
            raise ValueError("not available with an encrypted .env (.env.enc.se)")
        return host, int(port)

    def __init__(self, dispatcher_id: str):
        """Never raises for a configuration problem: the instance is just left disabled and `run` does nothing."""
        self._dispatcher_id = dispatcher_id
        self._enabled = False
        try:
            address = self._boostrap_init(dispatcher_id)
            if address is None:
                return
            host, port = address
            pi = PrintInterface(name="ProductionUtils ({})".format(dispatcher_id))
            super().__init__(
                host=host,
                port=port,
                routing_table={
                    "version": self._handle_version,
                    "update": self._handle_update,
                    "restart": self._handle_restart,
                },
                pi=pi,
                common_rest=None,
                configurations={},
                interactive_functions=None,
                account_rest=None
            )
            self._enabled = True
        except (ValueError, OSError, OverflowError) as e:  # bad config, port taken or out of range
            print(f"[ProductionUtils] Disabled for {dispatcher_id}: {e}")
            return

        self._nonce_cache = _replay.NonceCache()
        self._update_lock = threading.Lock()

    ########################################
    # Actions
    ########################################
    @staticmethod
    def _handle_version(args: ArgsObject) -> dict:
        def git(*cmd):
            try:
                proc = subprocess.run(["git", "-C", str(_REPO_DIR), *cmd],
                                      capture_output=True, text=True, timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                return None
            return proc.stdout.strip() if proc.returncode == 0 else None

        return {
            "version": __version__,
            "branch": git("rev-parse", "--abbrev-ref", "HEAD"),
            "commit": git("rev-parse", "--short", "HEAD"),
        }

    def _handle_update(self, args: ArgsObject) -> dict:
        """Same code path as `runtime.py --update` (git pull --ff-only)."""
        with self._update_lock:
            try:
                proc = subprocess.run(
                    [sys.executable, str(_REPO_DIR / "runtime.py"), "--update"],
                    cwd=_REPO_DIR, stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                    env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},  # fail rather than hang on a password prompt
                    timeout=_UPDATE_TIMEOUT_S,
                )
            except subprocess.TimeoutExpired:
                self.logs.error("Update timed out")
                return {"ok": False, "output": f"Update timed out after {_UPDATE_TIMEOUT_S}s"}
        self.logs.warning(f"Update finished exit={proc.returncode} output={proc.stdout[-1500:]!r}")
        return {"ok": proc.returncode == 0, "output": proc.stdout[-2000:]}

    def _handle_restart(self, args: ArgsObject) -> dict:
        threading.Timer(_RESTART_DELAY_S, self._restart_process).start()
        return {"restarting": True, "delay_s": _RESTART_DELAY_S}

    def _restart_process(self):
        with self._update_lock:  # never re-exec into a half-pulled tree
            self.logs.warning(f"Restarting process: {sys.orig_argv}")
            self.logs.flush()  # execv skips atexit handlers
            sys.stdout.flush()
            os.execv(sys.executable, [sys.executable] + sys.orig_argv[1:])

    def _on_recv(self, client: socket.socket, address: tuple[str, int], data: bytes):
        """
        Typically this is implemented by the base dispatcher but here we are overriding it to handle replay protection and
        other things. To adhere to the BaseDispatcher-style this unwraps all the crypto layer and emits a ArgsObj

        Logging rule: everything that came off the wire is logged with !r, so it cannot start a new log line.
        Payloads (the decrypted "data") are never logged or printed.
        """
        self.logs.info(f"RECV {len(data)} bytes from {address}")
        try:
            packets = protocol.decode_multiple_packets(data)
        except ValueError:
            self.logs.warning(f"P1 DECODE FAILURE from {address}: {len(data)} bytes, starts with {data[:80]!r}")
            self._send_error(client, ErrCodes.PROTOCOL_ERROR)
            return

        for packet in packets:
            try:
                self._handle_packet(client, address, packet)
            except Exception as e:
                # Last resort: whatever went wrong, the client gets an answer.
                self._log_exception(f"Unhandled error from {address}", e)
                self._send_error(client, ErrCodes.INTERNAL_ERROR)

    def _handle_packet(self, client: socket.socket, address: tuple[str, int], packet: bytes):
        """Authenticate one request, route it and send exactly one reply."""
        idx = corr_id = None

        def reject(code: int, reason: str):
            self.logs.warning(f"REJECTED code={code} from {address} idx={idx!r} corr_id={corr_id!r}: {reason}")
            self._send_error(client, code, corr_id)
            return 0  # ignore this value!

        try:
            envelope = json.loads(packet)
        except ValueError:
            return reject(ErrCodes.PROTOCOL_ERROR, "payload is not JSON")
        if not isinstance(envelope, dict):
            return reject(ErrCodes.PROTOCOL_ERROR, "payload is not a JSON object")

        action_enc = envelope.get("action")
        data_enc = envelope.get("data")
        idx = envelope.get("idx")
        corr_id = envelope.get("correlation_id")

        if idx is None or action_enc is None or data_enc is None or corr_id is None:
            return reject(ErrCodes.MISSING_FIELDS, "idx, action, data and correlation_id are all required")

        try:
            candidates = _aes.load_keys(
                dispatcher_id=self._dispatcher_id, key_name=idx
            )
            # The AAD comes from OUR dispatcher id, never from the envelope: a request encrypted
            # for another dispatcher does not decrypt here.
            aad_action = _aes.aad("action", self._dispatcher_id)
            aad_data = _aes.aad("data", self._dispatcher_id)
            # A dispatcher key and a root key may share a name: whichever decrypts is the caller's.
            for position, (key_material, is_root) in enumerate(candidates, start=1):
                try:
                    action_plain = _aes.decrypt_field(
                        key=key_material,
                        payload_b64=action_enc,
                        associated=aad_action,
                    )
                    break
                except _aes.ProductionCryptoError:
                    if position == len(candidates):
                        raise
            action = json.loads(action_plain)
            data = json.loads(_aes.decrypt_field(
                key=key_material,
                payload_b64=data_enc,
                associated=aad_data,
            ))
        except _aes.ProductionCryptoError as e:
            return reject(ErrCodes.UNAUTHENTICATED, f"failed to authenticate: {e}")
        except (ValueError, TypeError, AttributeError):
            return reject(ErrCodes.PROTOCOL_ERROR, "decrypted payload is not JSON")

        # action/data must strictly be {"raw": ..., "nonce": <client unix ts>}
        for field in (action, data):
            if not isinstance(field, dict) or "raw" not in field or "nonce" not in field:
                return reject(ErrCodes.PROTOCOL_ERROR, 'action and data must be {"raw", "nonce"} objects')
        name = action["raw"]
        if not isinstance(name, str):
            return reject(ErrCodes.PROTOCOL_ERROR, "action name is not a string")

        # replay protection: 1s tolerance + single-use, shared by every instance on this machine
        nonce = action["nonce"]
        if nonce != data["nonce"]:
            return reject(ErrCodes.UNAUTHENTICATED, f"nonce mismatch: {nonce!r} != {data['nonce']!r}")
        if not isinstance(nonce, (int, float)) or not self._nonce_cache.check(nonce):
            return reject(ErrCodes.UNAUTHENTICATED, f"nonce replayed, stale or invalid: {nonce!r}")

        if name in _ROOT_ONLY_ACTIONS and not is_root:
            return reject(ErrCodes.UNDERPRIVILEGED, f"DENIED root-only action={name!r}")

        who = f"action={name!r} idx={idx!r} root={is_root} corr_id={corr_id!r} from {address}"
        self.logs.info(f"REQUEST {who}")
        try:
            self._corr_id_check.check_correlation_id(corr_id)
            response = self.route_request(name, ArgsObject(sock=client, args=data["raw"]))
            reply = OutboundMessage(
                action=_aes.encrypt_field(key_material, name, aad_action),
                data=_aes.encrypt_field(key_material, json.dumps(response), aad_data),
                correlation_id=corr_id
            ).convert_to_protocol_1()
        except Exception as e:
            self._log_exception(f"FAILED {who}", e)
            # errors never carry tracebacks; only ErrCodes go out on the wire
            self._send_error(client, ErrCodes.INTERNAL_ERROR, corr_id)
            return None

        client.sendall(reply)
        self.logs.info(f"OK {who}")
        return None

    def route_request(self, function: str, args: ArgsObject):
        """Like BaseDispatcher.route_request, but never prints the arguments: here they arrived encrypted."""
        if not self._state["enable_routing"]:
            raise ers.RoutingDisabledError("Routing is currently disabled.")
        func = self.routing_table.get(function)
        if func is None:
            raise ers.InvalidFunctionError(f"Function {function!r} is not valid")
        self.pi.prt(f"Routing: {function!r}")
        return func(args)

    def _log_exception(self, context: str, e: Exception):
        """Log an error with its stack. The message is repr'd because it can contain client input."""
        stack = "".join(traceback.format_tb(e.__traceback__)).rstrip()
        self.logs.error(f"{context}: {type(e).__name__} {str(e)!r}\n{stack}")

    @staticmethod
    def _send_error(client: socket.socket, err_code: int, correlation_id=None):
        """Errors are deliberately PLAINTEXT (ErrCodes only): at error time we may not have a usable
        key for the client, and the client must be able to demux an error without decrypting."""
        try:
            client.sendall(OutboundMessage(
                action="error",
                data=None,
                correlation_id=correlation_id,
                error=err_code
            ).convert_to_protocol_1())
        except OSError:
            pass  # client already gone
        except ValueError:
            # the echoed correlation_id made the packet too large; answer without it
            ProductionUtils._send_error(client, err_code)

    
    def run(self):
        if self._enabled:
            super().run()
