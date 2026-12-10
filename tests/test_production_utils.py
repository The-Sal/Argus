"""
ProductionUtils request handling and security rules. Offline: a real server on a loopback port, throwaway
keys under a temporary HOME. Nothing here runs `update` or `restart` for real.
"""
import contextlib
import fcntl
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from argus import protocol
from argus._argus_utils import SECURE_ENV_VAR_LOADER
from argus.production import ProductionUtils, _replay

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import production_cli as cli

DISPATCHER_ID = "test.disp"
_REAL_BOOTSTRAP = ProductionUtils._boostrap_init


def _make_key(home: Path, folder: str, name: str) -> bytes:
    path = home / ".argus" / "pky" / folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(os.urandom(32))
    path.chmod(0o600)
    return path.read_bytes()


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    home = tmp_path_factory.mktemp("home")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(SECURE_ENV_VAR_LOADER, "load_env", lambda: False)  # never load a real .env
        mp.setenv("HOME", str(home))
        mp.setenv("ARGUS_LOGS_DIR", str(home / "logs"))
        mp.setattr(ProductionUtils, "_boostrap_init", staticmethod(lambda idx: ("127.0.0.1", port)))
        keys = {
            "own": _make_key(home, DISPATCHER_ID, "own"),
            "rootkey": _make_key(home, "root", "rootkey"),
            "otherkey": _make_key(home, "other.disp", "otherkey"),
        }
        server = ProductionUtils(DISPATCHER_ID)
        server.routing_table["echo"] = lambda args: args.args
        restarts = []
        server.routing_table["restart"] = lambda args: restarts.append(1) or {"restarting": True}
        threading.Thread(target=server._dispatcher_server.start, daemon=True).start()
        time.sleep(0.2)
        yield {"port": port, "keys": keys, "server": server, "restarts": restarts, "home": home}
        server._dispatcher_server.socket.close()


def _client(env, name="own", idx=None):
    client = cli.ProductionClient("127.0.0.1", env["port"], env["keys"][name], idx or name, DISPATCHER_ID)
    client.connect()
    return client


def _error_for(env, payload: bytes):
    return _client(env).send_raw(protocol.encode_packet(payload), 3)["error"]


def _log_text(env) -> str:
    env["server"].logs.flush()
    return "".join(p.read_text() for p in (env["home"] / "logs").glob("*.log"))


@pytest.mark.parametrize("payload", [b"[]", b"null", b'"x"', b"not json", b"\xff\xfe"])
def test_non_object_payload_gets_protocol_error(env, payload):
    assert _error_for(env, payload) == 2


@pytest.mark.parametrize("field", ["idx", "action", "data", "correlation_id"])
def test_missing_field_gets_a_reply(env, field):
    envelope = _client(env).build_envelope("echo")
    del envelope[field]
    assert _error_for(env, json.dumps(envelope).encode()) == 6


@pytest.mark.parametrize("nonce", [float("nan"), float("inf"), float("-inf"), 10 ** 400])
def test_nonce_cache_rejects_non_finite(tmp_path, nonce):
    assert not _replay.NonceCache(path=tmp_path / "nonces").check(nonce)


def test_nonce_is_single_use_across_instances(tmp_path):
    path, now = tmp_path / "nonces", time.time()
    first, second = _replay.NonceCache(path=path), _replay.NonceCache(path=path)
    assert first.check(now)
    assert not first.check(now)
    assert not second.check(now)
    assert second.check(now + 0.001)
    assert path.stat().st_mode & 0o777 == 0o600


def test_only_one_of_many_processes_can_use_a_nonce(tmp_path):
    path = tmp_path / "nonces"
    # each child waits for a line on stdin, so they all race at once with a nonce that is still fresh
    child = ("import sys; from argus.production._replay import NonceCache; "
             "print('ready', flush=True); n = float(sys.stdin.readline()); "
             "print(NonceCache(tolerance=30, path=sys.argv[1]).check(n))")
    root = str(Path(__file__).resolve().parent.parent)
    procs = [subprocess.Popen([sys.executable, "-c", child, str(path)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                              env={**os.environ, "PYTHONPATH": root}, cwd=tmp_path)
             for _ in range(8)]
    for p in procs:
        while p.stdout.readline().strip() not in ("ready", ""):
            pass
    now = time.time()
    for p in procs:
        p.stdin.write(f"{now!r}\n")
        p.stdin.flush()
    results = [p.communicate(timeout=60)[0].strip().splitlines()[-1] for p in procs]
    assert sorted(results) == ["False"] * 7 + ["True"]


def test_a_stuck_lock_holder_causes_refusal_not_a_hang(tmp_path):
    path = tmp_path / "nonces"
    with open(path, "w") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        start = time.monotonic()
        with pytest.raises(TimeoutError):
            _replay.NonceCache(tolerance=0.2, path=path).check(time.time())
        assert time.monotonic() - start < 2
    assert _replay.NonceCache(path=path).check(time.time())  # works again once released


def test_damaged_nonce_file_is_tolerated(tmp_path):
    path = tmp_path / "nonces"
    path.write_text("garbage\n17")
    assert _replay.NonceCache(path=path).check(time.time())


def test_unconfigured_dispatcher_does_nothing(monkeypatch):
    monkeypatch.delenv("PROD_HOST_MAPPING_nothing.here", raising=False)
    server = ProductionUtils("nothing.here")
    server.run()  # must be safe to call
    assert not server._enabled


@pytest.mark.parametrize("port", ["not-a-number", "70000", "busy"])
def test_bad_configuration_disables_instead_of_raising(monkeypatch, env, port):
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        monkeypatch.setenv("PROD_HOST_MAPPING_broken", "127.0.0.1")
        monkeypatch.setenv("PROD_PORT_MAPPING_broken", str(taken.getsockname()[1]) if port == "busy" else port)
        # the module fixture stubs _boostrap_init for its own server; use the real one here
        monkeypatch.setattr(ProductionUtils, "_boostrap_init", staticmethod(_REAL_BOOTSTRAP))
        server = ProductionUtils("broken")
        server.run()
        assert not server._enabled


def test_run_serves_in_the_background(monkeypatch, env):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    monkeypatch.setenv("PROD_HOST_MAPPING_bg", "127.0.0.1")
    monkeypatch.setenv("PROD_PORT_MAPPING_bg", str(port))
    monkeypatch.setattr(ProductionUtils, "_boostrap_init", staticmethod(_REAL_BOOTSTRAP))
    server = ProductionUtils("bg")
    try:
        server.run()  # returns immediately
        time.sleep(0.2)
        client = cli.ProductionClient("127.0.0.1", port, env["keys"]["rootkey"], "rootkey", "bg")
        client.connect()
        assert client.request("version", timeout=10)[0]["version"]
    finally:
        server._dispatcher_server.socket.close()


@pytest.mark.parametrize("host_var,port_var", [
    ("PROD_HOST_MAPPING_MiXed.Id", "PROD_PORT_MAPPING_MiXed.Id"),
    ("PROD_HOST_MAPPING_MIXED.ID", "PROD_PORT_MAPPING_MIXED.ID"),
    ("prod_host_mapping_mixed.id", "Prod_Port_Mapping_mixed.id"),
])
def test_mapping_variable_names_ignore_case(monkeypatch, host_var, port_var):
    monkeypatch.setattr(SECURE_ENV_VAR_LOADER, "load_env", lambda: False)
    monkeypatch.setattr(SECURE_ENV_VAR_LOADER, "_active", False)
    monkeypatch.setenv(host_var, "127.0.0.1")
    monkeypatch.setenv(port_var, "1234")
    assert _REAL_BOOTSTRAP("MiXed.Id") == ("127.0.0.1", 1234)


@contextlib.contextmanager
def _second_instance(dispatcher_id):
    """Another ProductionUtils sharing the same HOME (so the same root key and nonce file)."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(ProductionUtils, "_boostrap_init", staticmethod(lambda idx: ("127.0.0.1", port)))
        server = ProductionUtils(dispatcher_id)
    threading.Thread(target=server._dispatcher_server.start, daemon=True).start()
    time.sleep(0.2)
    try:
        yield port
    finally:
        server._dispatcher_server.socket.close()


def test_intercepted_request_cannot_be_redirected_to_another_dispatcher(env):
    with _second_instance("sibling.disp") as port:
        envelope = _client(env, "rootkey").build_envelope("echo")  # never delivered to its real target
        sibling = cli.ProductionClient("127.0.0.1", port, env["keys"]["rootkey"], "rootkey", "sibling.disp")
        sibling.connect()
        assert sibling.send_envelope(envelope, 3)["error"] == 1
        assert sibling.request("version", timeout=10)[0]["version"]  # the sibling itself accepts root


def test_delivered_request_cannot_be_replayed_to_a_twin_instance(env):
    """Same dispatcher id, so the AAD matches: the shared nonce file is what stops this."""
    with _second_instance(DISPATCHER_ID) as port:
        first = _client(env, "rootkey")
        envelope = first.build_envelope("echo")
        assert first.send_envelope(envelope, 3)["error"] is None
        twin = cli.ProductionClient("127.0.0.1", port, env["keys"]["rootkey"], "rootkey", DISPATCHER_ID)
        twin.connect()
        assert twin.send_envelope(envelope, 3)["error"] == 1


@pytest.mark.parametrize("name,idx", [("rootkey", "../root/rootkey"), ("otherkey", "../other.disp/otherkey"),
                                      ("otherkey", "otherkey")])
def test_keys_outside_this_dispatcher_are_rejected(env, name, idx):
    with pytest.raises(cli.ProductionError) as e:
        _client(env, name, idx).request("echo", timeout=3)
    assert e.value.code == 1


def test_restart_requires_root(env):
    with pytest.raises(cli.ProductionError) as e:
        _client(env).request("restart", timeout=3)
    assert e.value.code == 5
    assert not env["restarts"]
    assert _client(env, "rootkey").request("restart", timeout=3)[0] == {"restarting": True}


def test_successful_request_is_logged_but_its_payload_is_not(env, capsys):
    assert _client(env).request("echo", {"pw": "SECRET-PAYLOAD"}, timeout=3)[0] == {"pw": "SECRET-PAYLOAD"}
    time.sleep(0.1)
    log = _log_text(env)
    assert "REQUEST action='echo'" in log and "OK action='echo'" in log
    assert "SECRET-PAYLOAD" not in log
    assert "SECRET-PAYLOAD" not in capsys.readouterr().out


def test_newlines_from_the_client_cannot_forge_log_lines(env):
    with pytest.raises(cli.ProductionError):
        _client(env).request("x\nFORGED-ACTION", timeout=3)
    client = _client(env)
    envelope = client.build_envelope("echo")
    envelope["correlation_id"] = "a\nFORGED-CORR"
    client.send_envelope(envelope, 3)
    time.sleep(0.1)
    assert not any(line.startswith("FORGED") for line in _log_text(env).splitlines())
