# ProductionUtils (`argus.production`)

A small management server that runs next to a dispatcher so a sysadmin can check its version, update it and restart it
remotely. Because those are privileged operations, every request is encrypted and authenticated with AES-256-GCM
using a key installed on the server ahead of time.

- [How it works](#how-it-works)
- [Quick start](#quick-start)
- [Keys](#keys)
- [Configuration](#configuration)
- [Wire protocol](#wire-protocol)
- [Actions](#actions)
- [CLI client](#cli-client)
- [Logging](#logging)
- [Security notes and limitations](#security-notes-and-limitations)
- [Troubleshooting](#troubleshooting)

## How it works

`runtime.py <dispatcher_id>` creates a `ProductionUtils(<dispatcher_id>)` before it initialises the dispatcher, so the
management port is reachable even while the dispatcher is still starting up. It runs on a background thread in the same
process, on its own port. It does nothing unless a host and port are configured for that dispatcher id.

```
 admin machine                                   server
┌───────────────────┐                  ┌──────────────────────────────────┐
│ production_cli.py │   P1 + AES-GCM   │ runtime.py ib.core               │
│                   │ ───────────────▶ │  ├─ ProductionUtils  :9990       │
│ key: .../mykey    │ ◀─────────────── │  └─ ib.core dispatcher :9972     │
└───────────────────┘                  │                                  │
                                       │ ~/.argus/pky/ib.core/mykey       │
                                       │ ~/.argus/pky/root/<key_name>     │
                                       │ ~/.argus/prod_nonces             │
                                       └──────────────────────────────────┘
```

The **dispatcher id** is the `runtime.py` target: `ib.core`, `ib.forecast`, `polymarket`, `capital.com`, `binance`,
`hyperliquid`, `lighter`, `tradingview` or `alramz`. Each running dispatcher gets its own instance, so several can run
on one machine, each on a different port.

For each request the server:

1. Unframes the Protocol 1 packet and checks the four envelope fields are present.
2. Loads the key(s) named by `idx` and decrypts `action` and `data`.
3. Checks the shape of the decrypted fields.
4. Checks the nonce: identical in both fields, fresh, and never used before.
5. Checks privilege (`update` and `restart` need a root key).
6. Checks the `correlation_id`, runs the action and sends back an encrypted reply.

A failure at any step produces a plaintext reply carrying only a numeric [error code](#error-codes).

| File | Role |
|------|------|
| `argus/production/__init__.py` | Server, actions, error codes |
| `argus/production/_aes.py` | Key loading, encryption. The only code in the `argus` package that reads `~/.argus/pky` |
| `argus/production/_replay.py` | Replay protection |
| `tests/production_cli.py` | Reference client and security gauntlet |

## Quick start

On the **server**, from the Argus directory:

```bash
# 1. Generate a root key
mkdir -p -m 700 ~/.argus/pky ~/.argus/pky/root
(umask 077 && openssl rand -out ~/.argus/pky/root/admin 32)

# 2. Enable ProductionUtils for a dispatcher
echo 'PROD_HOST_MAPPING_ib.core=127.0.0.1' >> .env
echo 'PROD_PORT_MAPPING_ib.core=9990' >> .env

# 3. Start the dispatcher as usual
uv run runtime.py ib.core
```

Then, on the same machine:

```bash
uv run python3 tests/production_cli.py --dispatcher-id ib.core --key-name admin --port 9990
```

```
prod> version
prod> update
prod> restart
```

To connect from another machine, see [Using a key from another machine](#using-a-key-from-another-machine).

## Keys

A key is a file containing **exactly 32 random bytes** (raw binary, not hex or base64). It is a symmetric key: the
server and the client hold the same file. The file name is the **key name**, which the client sends as `idx`.

### Where keys live

| Path (on the server) | Scope | Allowed actions |
|----------------------|-------|-----------------|
| `~/.argus/pky/<dispatcher_id>/<key_name>` | That dispatcher only | `version` |
| `~/.argus/pky/root/<key_name>` | Every dispatcher | `version`, `update`, `restart` |

`~` is the home directory of the user running the dispatcher. Privilege comes only from the folder the server reads the
key from; nothing the client sends can change it.

### Generating a key

Root key (full control of every dispatcher on the machine):

```bash
mkdir -p -m 700 ~/.argus/pky ~/.argus/pky/root
(umask 077 && openssl rand -out ~/.argus/pky/root/admin 32)
```

Dispatcher key (limited to one dispatcher):

```bash
mkdir -p -m 700 ~/.argus/pky ~/.argus/pky/hyperliquid
(umask 077 && openssl rand -out ~/.argus/pky/hyperliquid/monitor 32)
```

Without `openssl`:

```bash
(umask 077 && head -c 32 /dev/urandom > ~/.argus/pky/root/admin)
```

Do **not** use `openssl rand -hex 32` or `-base64 32`. Those write text that is longer than 32 bytes, and the server
rejects it.

Check the result:

```bash
wc -c ~/.argus/pky/root/admin   # must print 32
ls -l ~/.argus/pky/root/admin   # must be -rw------- (600)
```

### Rules the server enforces

- The file is exactly 32 bytes.
- No group or world permission bits (`chmod 600`).
- The key name matches `[A-Za-z0-9_][A-Za-z0-9._-]{0,127}`: no path separators and no leading dot.

Breaking any of these gives the client `UNAUTHENTICATED`; the reason is in the server log.

If a dispatcher key and a root key share a name, the server tries both and the one that decrypts the request decides the
caller's privilege.


### Rotating and revoking

Keys are read from disk on every request, so no restart is needed. Delete the file to revoke it. To rotate, create a key
under a new name, move clients to it, then delete the old one.

## Configuration

| Variable | Meaning |
|----------|---------|
| `PROD_HOST_MAPPING_<dispatcher_id>` | Address to bind |
| `PROD_PORT_MAPPING_<dispatcher_id>` | Port to bind |

Both must be set, otherwise ProductionUtils stays off.

```bash
# .env
PROD_HOST_MAPPING_ib.core=127.0.0.1
PROD_PORT_MAPPING_ib.core=9990
PROD_HOST_MAPPING_hyperliquid=127.0.0.1
PROD_PORT_MAPPING_hyperliquid=9991
```

- Variable names are case-insensitive (`PROD_PORT_MAPPING_HYPERLIQUID` works for `hyperliquid`). An exact match wins;
  otherwise, variants with different values disable the server.
- Dots in ids (`ib.core`, `capital.com`) are fine in `.env`. Most shells cannot `export` such a name.
- `--host` / `--port` on `runtime.py` apply to the dispatcher, not to ProductionUtils.

### When it is disabled

A configuration problem never stops the dispatcher. ProductionUtils prints
`[ProductionUtils] Disabled for <dispatcher_id>: <reason>` and the dispatcher carries on. This happens when:

- The Secure Enclave `.env` loader is active (macOS with `sdist` on `PATH` and a `.env.enc.se` file). Decryption needs a
  person at the machine, which defeats remote restart.
- The port is not a number, is out of range, or is already taken.

If the variables are simply unset, nothing is printed.

## Wire protocol

TCP, with the same Protocol 1 framing as other v2 dispatchers: `~NNNN|<json>`, where `NNNN` is the byte length of the
JSON, zero-padded to four digits. A connection can be reused for many requests, but send one at a time and wait for
its reply before sending the next: pipelined requests can be split across reads or answered out of order.

> **Size limit:** a framed request must fit in **1024 bytes**. The server reads 1024 bytes at a time and does not
> reassemble, so a larger request is split and each piece is answered with `PROTOCOL_ERROR`.

### Encrypted fields

Each encrypted field is:

```
base64( IV (12 bytes) || ciphertext || GCM tag (16 bytes) )
```

- Cipher: AES-256-GCM.
- IV: random, new for every field.
- Additional authenticated data (AAD): `<field>:<dispatcher_id>`, i.e. `action:ib.core` or `data:ib.core`.

The AAD is never sent. Both sides build it from what they already know, so a ciphertext cannot be moved to the other
field or redirected to another dispatcher, even when it was made with the root key. The client must therefore use the
server's exact dispatcher id.

### Request

```json
{
  "idx": "admin",
  "correlation_id": "5f0c6f5e-9d0a-4d9b-8a53-2f4f6a1b7c10",
  "action": "<encrypted>",
  "data": "<encrypted>"
}
```

All four fields are required.

| Field | Encrypted | Content |
|-------|-----------|---------|
| `idx` | No | Key name |
| `correlation_id` | No | Unique string, at most 40 characters by default (a UUID4 fits) |
| `action` | Yes | `{"raw": "<action name>", "nonce": <unix time>}` |
| `data` | Yes | `{"raw": <payload or null>, "nonce": <unix time>}` |

`data` must be sent even when the action takes no arguments (`"raw": null`).

### Nonce

The nonce is the client's Unix time in seconds, **as a float with sub-second precision**.

- It must be the same value in `action` and `data`.
- It must be within **1 second** of the server's clock, so keep both machines NTP-synced.
- It can be used **once**. Used nonces are shared through `~/.argus/prod_nonces`, so a request captured on its way to one
  instance cannot be replayed against another instance running under the same `HOME`.

### Success reply

```json
{
  "action": "<encrypted>",
  "data": "<encrypted>",
  "error": null,
  "compressed": false,
  "correlation_id": "5f0c6f5e-9d0a-4d9b-8a53-2f4f6a1b7c10"
}
```

Replies use the same key and AAD as the request, but the plaintext is **not** wrapped in `{"raw", "nonce"}`:

- `action` decrypts to the bare action name, e.g. `version` (not JSON).
- `data` decrypts to the JSON result of the action.

A client should check that `correlation_id` and the decrypted `action` match what it sent. A reply that decrypts also
proves the server holds the key.

### Error reply

Errors are **plaintext**, because the server may not have a usable key for the caller. They carry no message or
traceback.

```json
{"action": "error", "data": null, "error": 1, "compressed": false, "correlation_id": "5f0c6f5e-..."}
```

`correlation_id` is `null` when the server could not read it from the request.

### Error codes

| Code | Name | Typical causes |
|------|------|----------------|
| 1 | `UNAUTHENTICATED` | Unknown or invalid key name, bad key file, wrong key, wrong dispatcher id, nonce stale / reused / mismatched |
| 2 | `PROTOCOL_ERROR` | Bad P1 framing, request over 1024 bytes, payload not a JSON object, decrypted fields not `{"raw", "nonce"}` |
| 3 | `INTERNAL_ERROR` | Unknown action, reused or over-long `correlation_id`, handler raised, `~/.argus/prod_nonces` unwritable or locked |
| 4 | `API_UNAVAILABLE` | Reserved; not currently sent |
| 5 | `UNDERPRIVILEGED` | Root-only action with a dispatcher key |
| 6 | `MISSING_FIELDS` | `idx`, `action`, `data` or `correlation_id` absent |

### Minimal Python client

```python
import json, os, socket, time, uuid
from base64 import b64decode, b64encode
from pathlib import Path

from Crypto.Cipher import AES  # pycryptodome

DISPATCHER_ID, KEY_NAME, ADDRESS = "ib.core", "admin", ("127.0.0.1", 9990)
KEY = (Path.home() / ".argus/pky/root" / KEY_NAME).read_bytes()


def seal(field, obj):
    iv = os.urandom(12)
    cipher = AES.new(KEY, AES.MODE_GCM, nonce=iv)
    cipher.update(f"{field}:{DISPATCHER_ID}".encode())
    ciphertext, tag = cipher.encrypt_and_digest(json.dumps(obj).encode())
    return b64encode(iv + ciphertext + tag).decode()


def unseal(field, blob):
    raw = b64decode(blob)
    cipher = AES.new(KEY, AES.MODE_GCM, nonce=raw[:12])
    cipher.update(f"{field}:{DISPATCHER_ID}".encode())
    return cipher.decrypt_and_verify(raw[12:-16], raw[-16:]).decode()


nonce, corr_id = time.time(), str(uuid.uuid4())
body = json.dumps({
    "idx": KEY_NAME,
    "correlation_id": corr_id,
    "action": seal("action", {"raw": "version", "nonce": nonce}),
    "data": seal("data", {"raw": None, "nonce": nonce}),
}).encode()

with socket.create_connection(ADDRESS, timeout=10) as sock:
    sock.sendall(b"~%04d|" % len(body) + body)
    stream = sock.makefile("rb")
    header = stream.read(6)  # ~NNNN|
    reply = json.loads(stream.read(int(header[1:5])))

if reply["error"] is not None:
    raise SystemExit(f"server error {reply['error']}")
assert reply["correlation_id"] == corr_id
assert unseal("action", reply["action"]) == "version"
print(json.loads(unseal("data", reply["data"])))
```

## Actions

None of the current actions takes arguments.

### `version` (any key)

```json
{"version": "<argus version>", "branch": "main", "commit": "abc1234"}
```

`branch` and `commit` are `null` if git cannot be queried.

### `update` (root key)

Runs `runtime.py --update`, i.e. `git pull --ff-only`, in the server's checkout.

```json
{"ok": true, "output": "Updating Argus (main @ abc1234)...\n..."}
```

- `output` is the last 2000 characters. `ok: false` means the pull failed or timed out (120 s).
- Git must be able to pull without prompting; password prompts are disabled.
- It does **not** restart, and does not install new dependencies (`uv sync`).

### `restart` (root key)

Replies, then 1 second later re-executes the whole process (dispatcher included) with its original command line. It
waits for a running `update` to finish first.

```json
{"restarting": true, "delay_s": 1.0}
```

- Anything toggled at runtime (such as the block-order-execution switch) goes back to its startup value, and client
  connections drop.
- `ib.core` and `ib.forecast` ask for an account interactively on startup, so after a restart they wait for input at the
  server's terminal. ProductionUtils itself is back up before that.

## CLI client

```bash
uv run python3 tests/production_cli.py --dispatcher-id <id> --key-name <name> --port <port>
```

| Flag | Meaning |
|------|---------|
| `--dispatcher-id` | Required. Must match the server exactly |
| `--key-name` | Required. Key file name |
| `--key-path` | Read the key from this file instead of `~/.argus/pky/...` |
| `--host` | Default: `$PROD_HOST_MAPPING_<id>`, else `localhost` |
| `--port` | Default: `$PROD_PORT_MAPPING_<id>`. The CLI does not read `.env` |
| `--test` | Run the security gauntlet and exit (non-zero on any failure) |
| `--test-timeout` | Seconds per gauntlet check (default 3) |

Interactive commands: `auth`, `version`, `update`, `restart`, `call <action> [json]`, `test` (or `gauntlet`), `clear`,
`help`, `quit`.

The gauntlet sends only a made-up action name, so it never executes anything. Its "request over 1KB is received" check
exercises the [size limit](#wire-protocol) and is expected to fail against the current server.

The offline test suite is `tests/test_production_utils.py`.

## Logging

Every request, rejection (with the reason) and update result is written to
`~/.argus/dispatcher_logs/ProductionUtils/ProductionUtils.log` (see `ARGUS_LOGS_DIR` and `ARGUS_LOGS_MAX_MB` in
[ENVIRONMENT_VARIABLES.md](ENVIRONMENT_VARIABLES.md#argus_logs_dir)). Decrypted payloads are never logged, and values
from the client are escaped so they cannot forge log lines.

All instances on a machine share this file name. Each one rolls the log when it starts, so after starting a second
dispatcher, look in the timestamped archives too.

## Security notes and limitations

- **A root key is remote control of the machine's Argus install.** It can pull new code and run it. Protect it like an
  SSH key, and protect the git remote it pulls from.
- `update` runs whatever `git` is first on the server's `PATH`.
- Only `action` and `data` are encrypted. `idx`, `correlation_id` and error codes are visible on the network, and error
  replies are not authenticated. Bind to `127.0.0.1` and use SSH or WireGuard rather than exposing the port.
- Replay protection covers one machine (one `HOME`). If you copy the same key to several machines, a request captured
  within its 1 second window could be replayed against a different machine running the same dispatcher id. Use separate
  keys per machine.

## Troubleshooting

| Symptom | Check |
|---------|-------|
| Connection refused | Both `PROD_*_MAPPING_<id>` variables set? Look for the `Disabled for` line at startup |
| `UNAUTHENTICATED` | Same key bytes on both ends, `chmod 600`, 32 bytes, exact `--dispatcher-id`, clocks in sync. The server log says which |
| `UNDERPRIVILEGED` | `update` / `restart` need a key from `~/.argus/pky/root/` |
| `INTERNAL_ERROR` | Action name spelled correctly? `correlation_id` unique and 40 characters or fewer? |
| `PROTOCOL_ERROR` | P1 framing, and the request is 1024 bytes or smaller |
