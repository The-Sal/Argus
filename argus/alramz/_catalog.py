"""
Al Ramz instrument catalog
==========================

The upstream app (``webtrade.alramz.ae``) has no server-side search: it downloads the full
instrument master once and filters it in memory. This module mirrors that architecture for the
dispatcher -- the whole universe is loaded into memory at boot, so ``search_symbols`` /
``iterate_symbols`` are cheap, network-free lookups (the same model as Polymarket's APDB ticker
search and Hyperliquid's in-memory perpetual index).

Catalog sources (both plain REST on the webtrade host, authenticated with the same SocketSession
token the SignalR feed uses; an empty-body POST must carry ``Content-Length: 0`` or the Oracle LB
answers HTTP 411):

- ``POST /Base/GetSearchScripts`` -- the full equity master (~2,682 rows, ~2 MB). No parameters.
- ``POST /Base/UserIndexModelData`` -- the index universe (``ExchangeList``: DFMGI, ADI, TASI,
  ^BHBX.BI, ^MSX30.MSX, I:NDX, I:SP500) plus per-user and ETF lists. No parameters.

The ``EtfList`` section is deliberately ignored: its entries (QQQ, SPY) already appear in the
equity master as listed securities.

A disk cache (``~/.argus/alramz_catalog.json`` by default) keeps search/iterate working when the
dispatcher boots without a session or the webtrade host is unreachable; a live refresh replaces
it. Writes honour ``ARGUS_CACHES_DISABLED`` like :class:`argus.cache_sys.FastCache`.
"""

from __future__ import annotations
import os
import json
import difflib
import threading
from datetime import datetime, timezone
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional
from argus.perpetuals.shared._classes import paginate



#: Root of the webtrade site that serves the discovery endpoints.
WEBTRADE_ROOT = "https://webtrade.alramz.ae"

#: The Oracle LB fronts a browser-shaped client; a bare requests UA gets 302'd off some routes.
_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36"
)

#: Default on-disk cache location (same ``~/.argus`` home as FastCache users).
DEFAULT_CACHE_FILE = "~/.argus/alramz_catalog.json"

EQUITY_ENDPOINT = "/Base/GetSearchScripts"
INDEX_ENDPOINT = "/Base/UserIndexModelData"

TYPE_EQUITY = "EQUITY"
TYPE_INDEX = "INDEX"


@dataclass
class AlRamzInstrument:
    """One discoverable instrument. ``symbol`` is the hub symbol (``EXCHANGE,ISIN``) clients
    pass to ``subscribe`` / ``subscribe_depth`` / ``subscribe_index``."""

    symbol: str
    ticker: str
    exchange: str
    isin: str
    type: str  # TYPE_EQUITY | TYPE_INDEX
    name_en: str = ""
    short_name_en: str = ""
    name_ar: str = ""
    currency: str = ""
    islamic: bool = False

    #: Precomputed lowercase search keys (ticker, short name, long name); empty strings dropped.
    _search_keys: tuple = field(default=(), repr=False, compare=False)

    def __post_init__(self) -> None:
        self._search_keys = tuple(
            k for k in (self.ticker, self.short_name_en, self.name_en) if k and k.lower()
        )

    def to_dict(self) -> Dict[str, Any]:
        """The wire shape served by ``iterate_symbols``."""
        return {
            "symbol": self.symbol,
            "ticker": self.ticker,
            "exchange": self.exchange,
            "isin": self.isin,
            "type": self.type,
            "name": self.name_en,
            "short_name": self.short_name_en,
            "name_ar": self.name_ar,
            "currency": self.currency,
            "islamic": self.islamic,
        }


def _parse_equity(row: Dict[str, Any]) -> Optional[AlRamzInstrument]:
    """One ``GetSearchScripts`` row -> instrument, or None when identifying fields are missing."""
    isin = (row.get("sC_ISIN_CODE") or "").strip()
    exchange = (row.get("sc_exchange") or "").strip()
    if not isin or not exchange:
        return None
    ticker = (row.get("tickeR_ID") or row.get("display_name") or isin).strip()
    return AlRamzInstrument(
        symbol=f"{exchange},{isin}",
        ticker=ticker,
        exchange=exchange,
        isin=isin,
        type=TYPE_EQUITY,
        name_en=(row.get("scE_LONG_NAME") or "").strip(),
        short_name_en=(row.get("scE_SHORT_NAME") or "").strip(),
        name_ar=(row.get("scA_LONG_NAME") or "").strip(),
        currency=(row.get("cuR_CODE") or "").strip(),
        islamic=str(row.get("is_Islamic", "")).upper() == "Y",
    )


def _parse_index(entry: Dict[str, Any]) -> Optional[AlRamzInstrument]:
    """One ``UserIndexModelData`` ExchangeList entry -> instrument."""
    isin = (entry.get("isin") or "").strip()
    exchange = (entry.get("exchange") or "").strip()
    if not isin or not exchange:
        return None
    return AlRamzInstrument(
        symbol=f"{exchange},{isin}",
        ticker=isin,
        exchange=exchange,
        isin=isin,
        type=TYPE_INDEX,
        name_en=isin,
        short_name_en=isin,
    )


class AlRamzCatalog:
    """The in-memory instrument universe with a disk-cache fallback.

    The instrument list is swapped atomically under a lock, so readers (the P1 handler threads)
    always see a consistent snapshot while ``refresh`` rebuilds in the background.
    """

    def __init__(self, cache_file: str = DEFAULT_CACHE_FILE):
        self._cache_file = os.path.expanduser(cache_file)
        self._lock = threading.RLock()
        self._instruments: List[AlRamzInstrument] = []
        self._source: str = "none"  # none | live | disk-cache
        self._fetched_at: Optional[str] = None

    # ------------------------------------------------------------------ construction

    @classmethod
    def from_payloads(
        cls,
        equity_payload: Dict[str, Any],
        index_payload: Dict[str, Any],
        cache_file: str = DEFAULT_CACHE_FILE,
        fetched_at: Optional[str] = None,
    ) -> "AlRamzCatalog":
        """Build a catalog from the two raw endpoint payloads (``{"code": 0, "responseObj": [...]}``
        and ``{"code": 0, "responseobj": {...}}``). Shared by the live refresh and offline seeding
        from captured fixtures."""
        catalog = cls(cache_file=cache_file)
        instruments: List[AlRamzInstrument] = []
        seen = set()

        # GetSearchScripts' responseObj is a list; UserIndexModelData's responseobj is a
        # STRINGIFIED JSON object (the web app json.parses it client-side) -- normalise both.
        equity_rows = (equity_payload or {}).get("responseObj") or []
        if isinstance(equity_rows, str):
            equity_rows = json.loads(equity_rows)

        for row in equity_rows:
            inst = _parse_equity(row)
            if inst is not None and inst.symbol not in seen:
                seen.add(inst.symbol)
                instruments.append(inst)

        index_obj = (index_payload or {}).get("responseobj") or {}
        if isinstance(index_obj, str):
            index_obj = json.loads(index_obj)
        for entry in index_obj.get("ExchangeList") or []:
            inst = _parse_index(entry)
            if inst is not None and inst.symbol not in seen:
                seen.add(inst.symbol)
                instruments.append(inst)

        with catalog._lock:
            catalog._instruments = instruments
            catalog._source = "live"
            catalog._fetched_at = fetched_at or datetime.now(timezone.utc).isoformat(timespec="seconds")
        return catalog

    # ------------------------------------------------------------------ persistence

    def save_to_disk(self) -> bool:
        """Persist the current snapshot. Returns False when caching is disabled or the write fails."""
        if os.getenv("ARGUS_CACHES_DISABLED", "").lower() in ("1", "true"):
            return False
        try:
            with self._lock:
                payload = {
                    "fetched_at": self._fetched_at,
                    "instruments": [i.to_dict() for i in self._instruments],
                }
            os.makedirs(os.path.dirname(self._cache_file), exist_ok=True)
            tmp = self._cache_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
            os.replace(tmp, self._cache_file)
            return True
        except OSError:
            return False

    def load_from_disk(self) -> bool:
        """Load a previous snapshot. Returns True when a usable cache was found."""
        try:
            with open(self._cache_file, encoding="utf-8") as f:
                payload = json.load(f)
            # to_dict() emits 'name'/'short_name'; the dataclass fields are name_en/short_name_en.
            instruments = [
                AlRamzInstrument(
                    symbol=row["symbol"], ticker=row["ticker"], exchange=row["exchange"],
                    isin=row["isin"], type=row["type"], name_en=row.get("name", ""),
                    short_name_en=row.get("short_name", ""), name_ar=row.get("name_ar", ""),
                    currency=row.get("currency", ""), islamic=bool(row.get("islamic", False)),
                )
                for row in payload.get("instruments", [])
            ]
            if not instruments:
                return False
            with self._lock:
                self._instruments = instruments
                self._source = "disk-cache"
                self._fetched_at = payload.get("fetched_at")
            return True
        except (OSError, ValueError, KeyError):
            return False

    # ------------------------------------------------------------------ network refresh

    def refresh(self, token: str, webtrade_root: str = WEBTRADE_ROOT, timeout: int = 60) -> Dict[str, int]:
        """Fetch both endpoints with ``token`` and atomically replace the in-memory universe.

        Returns ``{"equities": N, "indices": M}``. Raises on HTTP/parse failure -- callers decide
        whether to keep the previous (or disk-cached) snapshot.
        """
        import requests  # local import: keeps catalog construction dependency-free for tests

        http = requests.Session()
        http.headers.update({
            "User-Agent": _USER_AGENT,
            "Origin": webtrade_root,
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        })

        def _post(path: str) -> Dict[str, Any]:
            url = f"{webtrade_root}{path}?SocketSession={token}"
            # data=b"" forces Content-Length: 0 -- the Oracle LB rejects body-less POSTs otherwise.
            resp = http.post(url, data=b"", timeout=timeout)
            resp.raise_for_status()
            return resp.json()

        equity_payload = _post(EQUITY_ENDPOINT)
        index_payload = _post(INDEX_ENDPOINT)

        fresh = AlRamzCatalog.from_payloads(
            equity_payload, index_payload, cache_file=self._cache_file
        )
        with self._lock:
            self._instruments = fresh._instruments
            self._source = "live"
            self._fetched_at = fresh._fetched_at
        self.save_to_disk()

        n_indices = sum(1 for i in self._instruments if i.type == TYPE_INDEX)
        return {"equities": len(self._instruments) - n_indices, "indices": n_indices}

    # ------------------------------------------------------------------ reads

    @property
    def instruments(self) -> List[AlRamzInstrument]:
        with self._lock:
            return list(self._instruments)

    @property
    def source(self) -> str:
        with self._lock:
            return self._source

    @property
    def fetched_at(self) -> Optional[str]:
        with self._lock:
            return self._fetched_at

    def __len__(self) -> int:
        with self._lock:
            return len(self._instruments)

    def search(self, keyword: str, limit: int = 10) -> List[AlRamzInstrument]:
        """Return the instruments most similar to ``keyword``, best first.

        Mirrors ``PerpetualsIndex.search`` / Polymarket's ``search_markets``: a case-insensitive
        difflib.SequenceMatcher ratio over each instrument's ticker and English names (the best
        ratio across those keys wins), ranked descending. Runs entirely off the in-memory universe
        -- no network round-trip per query. An empty keyword or empty catalog yields [].

        Returns full instruments (not bare symbols): the hub symbol is an opaque
        ``EXCHANGE,ISIN`` pair, so callers need the ticker/name alongside it to verify a hit.
        """
        if limit <= 0:
            return []
        needle = (keyword or "").lower()
        if not needle:
            return []
        ranked = sorted(
            self.instruments,
            key=lambda i: max((difflib.SequenceMatcher(None, needle, k.lower()).ratio()
                               for k in i._search_keys), default=0.0),
            reverse=True,
        )
        return ranked[:limit]

    def page(self, offset: int = 0, limit: int = 25) -> List[AlRamzInstrument]:
        """One page of the universe via the dispatcher-wide ``paginate`` primitive (P1 responses
        are capped at ~9.9 KB compressed, so the full list is served in pages)."""
        return paginate(self.instruments, offset, limit)
