#!/usr/bin/env python3
"""
Seed the Al Ramz dispatcher's disk catalog cache from the captured endpoint fixtures in
tests/fixtures/alramz/, so `search_symbols` / `iterate_symbols` can be exercised end-to-end over P1
without a live session (no OTP, no webtrade round-trip).

Usage:
    python tests/alramz_seed_cache.py            # seed ~/.argus/alramz_catalog.json
    python tests/alramz_seed_cache.py --show     # report what is seeded and where

The dispatcher picks the cache up at boot when no ALRAMZ_SOCKET_SESSION is set (or when the live
refresh fails), and `products_version` reports it as catalog.source == "disk-cache".
"""
import argparse
import json
import os
import sys

sys.path.insert(0, __file__.replace('/tests/alramz_seed_cache.py', ''))

from argus.alramz._catalog import AlRamzCatalog, DEFAULT_CACHE_FILE


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cache-file', default=DEFAULT_CACHE_FILE,
                        help=f"Cache location (default: {DEFAULT_CACHE_FILE})")
    parser.add_argument('--show', action='store_true', help="Report the seeded cache and exit")
    args = parser.parse_args()

    fixture_dir = os.path.join(os.path.dirname(__file__), 'fixtures', 'alramz')
    with open(os.path.join(fixture_dir, 'get_search_scripts.json'), encoding='utf-8') as f:
        equity_payload = json.load(f)
    with open(os.path.join(fixture_dir, 'user_index_model_data.json'), encoding='utf-8') as f:
        index_payload = json.load(f)

    catalog = AlRamzCatalog.from_payloads(equity_payload, index_payload, cache_file=args.cache_file)
    n_indices = sum(1 for i in catalog.instruments if i.type == 'INDEX')
    ok = catalog.save_to_disk()

    cache_path = os.path.expanduser(args.cache_file)
    size = os.path.getsize(cache_path) if os.path.exists(cache_path) else 0
    print(f"Catalog: {len(catalog)} instruments ({len(catalog) - n_indices} equities + {n_indices} indices)")
    print(f"Cache file: {cache_path}")
    print(f"Saved: {'yes' if ok else 'NO (ARGUS_CACHES_DISABLED or write failure)'} ({size:,} bytes)")
    if not args.show:
        print("\nThe dispatcher will serve this cache at boot when unauthenticated "
              "(catalog.source == 'disk-cache').")


if __name__ == '__main__':
    main()
