"""
Offline tests for the Al Ramz instrument catalog and its dispatcher handlers.

The catalog (argus/alramz/_catalog.py) is exercised against the two captured endpoint payloads in
tests/fixtures/alramz/ (real GetSearchScripts + UserIndexModelData responses, 2026-11-30), so no
network, session or websocket is needed. The P1 handlers are called unbound against a minimal stub
dispatcher (only `_catalog` is used), the same pattern as tests/test_perpetuals_search.py.

Run with: pytest tests/test_alramz_catalog.py
"""
import json
import os
import sys
import tempfile
import unittest
from typing import Any, Dict, List

sys.path.append(__file__.replace("tests/" + __file__.split("/")[-1], ""))

from argus._argus_utils import ArgsObject
from argus.alramz._catalog import (
    AlRamzCatalog,
    AlRamzInstrument,
    TYPE_EQUITY,
    TYPE_INDEX,
)
from argus.alramz.dispatcher import AlRamzDispatcher
from argus.perpetuals.shared import errors as ers

FIXTURE_DIR = os.path.join(os.path.dirname(__file__), "fixtures", "alramz")


def _load_fixtures() -> Dict[str, Any]:
    with open(os.path.join(FIXTURE_DIR, "get_search_scripts.json"), encoding="utf-8") as f:
        equity_payload = json.load(f)
    with open(os.path.join(FIXTURE_DIR, "user_index_model_data.json"), encoding="utf-8") as f:
        index_payload = json.load(f)
    return {"equity": equity_payload, "index": index_payload}


def _catalog_from_fixtures(tmp: str) -> AlRamzCatalog:
    fx = _load_fixtures()
    return AlRamzCatalog.from_payloads(fx["equity"], fx["index"], cache_file=tmp)


class StubDispatcher:
    """Minimal stand-in exposing only what the catalog handlers touch."""

    def __init__(self, catalog: AlRamzCatalog):
        self._catalog = catalog


def _args(**kwargs: Any) -> ArgsObject:
    return ArgsObject(sock=None, args=kwargs)


class CatalogParsingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.catalog = _catalog_from_fixtures(cls.tmpdir.name + "/cache.json")

    @classmethod
    def tearDownClass(cls):
        cls.tmpdir.cleanup()

    def test_universe_size(self):
        # The raw feed carries 2,682 equity rows but 8 duplicate (exchange, ISIN) pairs
        # (one of them the same ISIN under two tickers), so the deduped universe is 2,674.
        self.assertEqual(len(self.catalog), 2681)  # 2674 equities + 7 indices
        n_indices = sum(1 for i in self.catalog.instruments if i.type == TYPE_INDEX)
        self.assertEqual(n_indices, 7)

    def test_duplicate_feed_rows_are_deduped(self):
        symbols = [i.symbol for i in self.catalog.instruments]
        self.assertEqual(len(symbols), len(set(symbols)))
        # BKH (NYSE) appears twice in the raw feed; exactly once in the catalog.
        bkh = [i for i in self.catalog.instruments if i.ticker == "BKH" and i.exchange == "NYSE"]
        self.assertEqual(len(bkh), 1)

    def test_equity_symbol_format_and_known_instrument(self):
        du = next(i for i in self.catalog.instruments if i.ticker == "DU" and i.exchange == "DFM")
        self.assertEqual(du.symbol, "DFM,AEE000701012")
        self.assertEqual(du.type, TYPE_EQUITY)
        self.assertEqual(du.currency, "AED")
        self.assertTrue(du.islamic)
        self.assertIn("EMIRATES INTEGRATED TELECOMMUNICATIONS", du.name_en)

    def test_all_har_symbols_resolve(self):
        """Every symbol observed in the 2026-11-04 webtrade HAR must exist in the catalog."""
        symbols = {i.symbol for i in self.catalog.instruments}
        for expected in (
            "DFM,AEE000701012",   # DU
            "ADSM,AEI000201014",  # IHC
            "NSDQ,US46090E1038",  # QQQ
            "NYSE,US78462F1030",  # SPY
            "DFM,DFMGI",          # index
            "ADSM,ADI",           # index
            "TDWL,TASI",          # index
        ):
            self.assertIn(expected, symbols)

    def test_index_instruments(self):
        indices = {i.symbol: i for i in self.catalog.instruments if i.type == TYPE_INDEX}
        self.assertEqual(set(indices), {
            "DFM,DFMGI", "ADSM,ADI", "TDWL,TASI", "BHB,^BHBX.BI",
            "MSX,^MSX30.MSX", "NSDQ,I:NDX", "NYSE,I:SP500",
        })

    def test_malformed_rows_are_skipped(self):
        payload = {"code": 0, "responseObj": [
            {"sC_ISIN_CODE": "", "sc_exchange": "DFM"},          # no isin -> dropped
            {"sC_ISIN_CODE": "X", "sc_exchange": ""},            # no exchange -> dropped
            {"sC_ISIN_CODE": "AEE000701012", "sc_exchange": "DFM", "tickeR_ID": "DU"},
        ]}
        catalog = AlRamzCatalog.from_payloads(payload, {"code": 0, "responseobj": {}},
                                              cache_file=self.tmpdir.name + "/c.json")
        self.assertEqual(len(catalog), 1)
        self.assertEqual(catalog.instruments[0].symbol, "DFM,AEE000701012")


class CatalogSearchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.catalog = _catalog_from_fixtures(cls.tmpdir.name + "/cache.json")

    @classmethod
    def tearDownClass(cls):
        cls.tmpdir.cleanup()

    def test_exact_ticker_ranks_first(self):
        results = self.catalog.search("DU", limit=10)
        self.assertGreater(len(results), 0)
        self.assertEqual(results[0].symbol, "DFM,AEE000701012")
        self.assertEqual(results[0].ticker, "DU")
        # Results are full instruments, so the ticker/name travel with the opaque symbol.
        self.assertIn("EMIRATES INTEGRATED TELECOMMUNICATIONS", results[0].name_en)

    def test_exact_etf_ticker_ranks_first_with_name(self):
        results = self.catalog.search("CHADX15", limit=5)
        self.assertGreater(len(results), 0)
        self.assertEqual(results[0].symbol, "ADSM,AEC01137C226")
        self.assertEqual(results[0].ticker, "CHADX15")
        self.assertIn("LUNATE", results[0].name_en.upper())

    def test_search_matches_long_name(self):
        results = self.catalog.search("emirates integrated telecommunications", limit=5)
        self.assertIn("DFM,AEE000701012", [i.symbol for i in results])

    def test_search_is_case_insensitive(self):
        upper = self.catalog.search("du", limit=3)
        lower = self.catalog.search("DU", limit=3)
        self.assertEqual(upper, lower)

    def test_limit_respected(self):
        self.assertLessEqual(len(self.catalog.search("a", limit=7)), 7)
        self.assertEqual(len(self.catalog.search("a", limit=0)), 0)

    def test_empty_keyword_yields_nothing(self):
        self.assertEqual(self.catalog.search("", limit=10), [])

    def test_empty_catalog_yields_nothing(self):
        empty = AlRamzCatalog.from_payloads({"code": 0, "responseObj": []}, {"code": 0, "responseobj": {}},
                                            cache_file=self.tmpdir.name + "/e.json")
        self.assertEqual(empty.search("DU"), [])

    def test_index_is_findable(self):
        results = self.catalog.search("DFMGI", limit=5)
        self.assertIn("DFM,DFMGI", [i.symbol for i in results])


class CatalogPaginationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.catalog = _catalog_from_fixtures(cls.tmpdir.name + "/cache.json")

    @classmethod
    def tearDownClass(cls):
        cls.tmpdir.cleanup()

    def test_page_slicing(self):
        total = len(self.catalog)
        first = self.catalog.page(0, 10)
        second = self.catalog.page(10, 10)
        self.assertEqual(len(first), 10)
        self.assertEqual(len(second), 10)
        self.assertNotEqual(first[0].symbol, second[0].symbol)

    def test_offset_past_end_is_empty(self):
        self.assertEqual(self.catalog.page(offset=len(self.catalog) + 5, limit=10), [])

    def test_negative_values_rejected(self):
        with self.assertRaises(ers.MissingArgumentError):
            self.catalog.page(-1, 10)
        with self.assertRaises(ers.MissingArgumentError):
            self.catalog.page(0, -1)

    def test_full_walk_covers_every_instrument_once(self):
        seen: List[str] = []
        offset = 0
        while True:
            page = self.catalog.page(offset, 100)
            if not page:
                break
            seen.extend(i.symbol for i in page)
            offset += len(page)
        self.assertEqual(len(seen), len(self.catalog))
        self.assertEqual(len(set(seen)), len(self.catalog))


class CatalogDiskCacheTests(unittest.TestCase):
    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_file = os.path.join(tmp, "cache.json")
            original = _catalog_from_fixtures(cache_file)
            self.assertTrue(original.save_to_disk())

            restored = AlRamzCatalog(cache_file=cache_file)
            self.assertTrue(restored.load_from_disk())
            self.assertEqual(len(restored), len(original))
            self.assertEqual(restored.source, "disk-cache")
            self.assertIsNotNone(restored.fetched_at)

            orig_syms = [i.to_dict() for i in original.instruments]
            new_syms = [i.to_dict() for i in restored.instruments]
            self.assertEqual(orig_syms, new_syms)

    def test_load_missing_file_is_false(self):
        with tempfile.TemporaryDirectory() as tmp:
            catalog = AlRamzCatalog(cache_file=os.path.join(tmp, "nope.json"))
            self.assertFalse(catalog.load_from_disk())
            self.assertEqual(catalog.source, "none")
            self.assertEqual(len(catalog), 0)

    def test_save_honours_caches_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_file = os.path.join(tmp, "cache.json")
            catalog = _catalog_from_fixtures(cache_file)
            os.environ["ARGUS_CACHES_DISABLED"] = "1"
            try:
                self.assertFalse(catalog.save_to_disk())
                self.assertFalse(os.path.exists(cache_file))
            finally:
                del os.environ["ARGUS_CACHES_DISABLED"]


class HandlerTests(unittest.TestCase):
    """The two new P1 handlers, called unbound against a stub (offline; no dispatcher boot)."""

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.catalog = _catalog_from_fixtures(cls.tmpdir.name + "/cache.json")
        cls.stub = StubDispatcher(cls.catalog)

    @classmethod
    def tearDownClass(cls):
        cls.tmpdir.cleanup()

    def test_search_symbols_returns_ranked_rows(self):
        result = AlRamzDispatcher._handle_search_symbols(self.stub, _args(keyword="DU", limit=5))
        self.assertIn("symbols", result)
        self.assertIsInstance(result["symbols"], list)
        self.assertLessEqual(len(result["symbols"]), 5)
        row = result["symbols"][0]
        self.assertEqual(row["symbol"], "DFM,AEE000701012")
        self.assertEqual(row["ticker"], "DU")
        # Every row carries the identity fields, not just the opaque symbol.
        for field in ("symbol", "ticker", "exchange", "isin", "type", "name",
                      "short_name", "name_ar", "currency", "islamic"):
            self.assertIn(field, row)

    def test_search_symbols_requires_keyword(self):
        with self.assertRaises(ers.MissingArgumentError):
            AlRamzDispatcher._handle_search_symbols(self.stub, _args())

    def test_iterate_symbols_default_page(self):
        result = AlRamzDispatcher._handle_iterate_symbols(self.stub, _args())
        symbols = result["symbols"]
        self.assertEqual(len(symbols), 25)  # DEFAULT_PAGE_SIZE
        row = symbols[0]
        for field in ("symbol", "ticker", "exchange", "isin", "type", "name",
                      "short_name", "name_ar", "currency", "islamic"):
            self.assertIn(field, row)

    def test_iterate_symbols_offset_limit(self):
        first = AlRamzDispatcher._handle_iterate_symbols(self.stub, _args(offset=0, limit=3))["symbols"]
        second = AlRamzDispatcher._handle_iterate_symbols(self.stub, _args(offset=3, limit=3))["symbols"]
        self.assertEqual(len(first), 3)
        self.assertEqual(len(second), 3)
        self.assertNotEqual(first[0]["symbol"], second[0]["symbol"])

    def test_iterate_symbols_past_end_is_empty(self):
        total = len(self.catalog)
        result = AlRamzDispatcher._handle_iterate_symbols(self.stub, _args(offset=total, limit=10))
        self.assertEqual(result["symbols"], [])

    def test_products_version_reports_catalog(self):
        info = AlRamzDispatcher._handle_products_version(StubDispatcherWithCatalog(self.catalog), _args())
        self.assertEqual(info["catalog"]["instruments"], len(self.catalog))
        self.assertEqual(info["catalog"]["source"], "live")


class StubDispatcherWithCatalog(StubDispatcher):
    """Adds the attributes `_handle_products_version` reads off the dispatcher itself."""

    def __init__(self, catalog: AlRamzCatalog):
        super().__init__(catalog)
        self._orderbook_depth = 10
        self.market_data = None


if __name__ == "__main__":
    unittest.main()
