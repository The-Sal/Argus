#!/usr/bin/env python3
"""
One-shot end-to-end verification of the Al Ramz discovery actions (issue #116).

Boots a real AlRamzDispatcher IN-PROCESS on its normal port (9975) with NO session -- so the
instrument catalog comes from the disk cache seeded from the captured fixtures -- then drives it
over P1 exactly like tests/alramz_cli.py does: the read-only gauntlet (version / ping /
products_version / search_symbols / iterate_symbols full walk / get_subscriptions) plus a couple of
visible search/iterate demos.

This exercises the real TCP + framing + routing + catalog path end to end, offline (no OTP, no
webtrade round-trip). The live P2 order-book stream is NOT covered here -- run
`python tests/alramz_cli.py --test-stream DFM,AEE000701012` during exchange hours for that.

Usage:
    python tests/alramz_verify.py                # seed cache if missing, boot dispatcher, run gauntlet
    python tests/alramz_verify.py --keep-cache   # never overwrite an existing disk cache
"""
import argparse
import json
import os
import sys
import time

_REPO_ROOT = __file__.replace('/tests/alramz_verify.py', '')
sys.path.insert(0, _REPO_ROOT)
sys.path.insert(0, os.path.join(_REPO_ROOT, 'tests'))


def seed_cache_if_needed(force: bool = False) -> None:
    from argus.alramz._catalog import AlRamzCatalog, DEFAULT_CACHE_FILE

    cache_path = os.path.expanduser(DEFAULT_CACHE_FILE)
    if os.path.exists(cache_path) and not force:
        print(f"[1/3] Disk cache already present: {cache_path}")
        return

    fixture_dir = os.path.join(os.path.dirname(__file__), 'fixtures', 'alramz')
    with open(os.path.join(fixture_dir, 'get_search_scripts.json'), encoding='utf-8') as f:
        equity_payload = json.load(f)
    with open(os.path.join(fixture_dir, 'user_index_model_data.json'), encoding='utf-8') as f:
        index_payload = json.load(f)

    catalog = AlRamzCatalog.from_payloads(equity_payload, index_payload, cache_file=DEFAULT_CACHE_FILE)
    ok = catalog.save_to_disk()
    if not ok:
        raise SystemExit("Failed to seed the disk cache (ARGUS_CACHES_DISABLED set?)")
    n_indices = sum(1 for i in catalog.instruments if i.type == 'INDEX')
    print(f"[1/3] Seeded disk cache from fixtures: {len(catalog)} instruments "
          f"({len(catalog) - n_indices} equities + {n_indices} indices) -> {cache_path}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--force-seed', action='store_true', help="Overwrite the disk cache from fixtures")
    parser.add_argument('--port', type=int, default=9975, help="Dispatcher port (default 9975)")
    args = parser.parse_args()

    print("[1/3] Instrument catalog (disk cache)...")
    seed_cache_if_needed(force=args.force_seed)

    print(f"[2/3] Booting AlRamzDispatcher on localhost:{args.port} (no session -> disk-cache catalog)...")
    # Import after the seed so any earlier failure exits before the heavy import chain.
    from argus.alramz.dispatcher import AlRamzDispatcher
    from alramz_cli import AlRamzArgusClient, run_gauntlet

    dispatcher = AlRamzDispatcher(port=args.port)  # no socket_session -> unauthenticated boot
    dispatcher.run()  # @runAsThread: server on a background thread

    client = AlRamzArgusClient('localhost', args.port)
    for _ in range(50):
        try:
            client.connect()
            break
        except ConnectionError:
            time.sleep(0.2)
    else:
        raise SystemExit("Dispatcher did not open its port in time")

    print(f"[3/3] Running the P1 gauntlet against the live dispatcher...\n")
    try:
        ok = run_gauntlet(client, timeout=20.0)

        # Visible demos of the two new actions (what a client would actually do).
        print("\n--- demo: search_symbols 'du' ---")
        matches, dt = client.search_symbols("du", limit=5)
        for row in matches:
            print(f"  {row['ticker']:<10} {row['exchange']:<6} {row['type']:<7} "
                  f"{(row.get('name') or '')[:38]:<40} {row['symbol']}   ({dt*1000:.1f}ms round-trip)")

        print("\n--- demo: search_symbols 'CHADX15' (opaque symbol + identity) ---")
        matches, _ = client.search_symbols("CHADX15", limit=3)
        for row in matches:
            print(f"  {row['ticker']:<10} {row['exchange']:<6} {row['type']:<7} "
                  f"{(row.get('name') or '')[:38]:<40} {row['symbol']}")

        print("\n--- demo: iterate_symbols offset=0 limit=5 ---")
        rows, _ = client.iterate_symbols(offset=0, limit=5)
        for row in rows:
            print(f"  {row['symbol']:<22} {row.get('ticker', ''):<8} {row.get('type'):<7} "
                  f"{(row.get('name') or '')[:40]}")

        print("\n--- demo: iterate_symbols offset=<end> (expect empty) ---")
        info, _ = client.products_version()
        total = (info.get('catalog') or {}).get('instruments', 0)
        tail, _ = client.iterate_symbols(offset=total, limit=5)
        print(f"  {tail}  (catalog reports {total} instruments)")
    finally:
        client.disconnect()

    print()
    sys.exit(0 if ok else 1)


if __name__ == '__main__':
    main()
