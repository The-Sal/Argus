#!/usr/bin/env python3
"""
Interactive CLI client for querying the Argus Al Ramz dispatcher.

This mirrors tests/tv_cli.py but targets AlRamzDispatcher (argus/alramz/dispatcher.py). Like the
TradingView dispatcher, the Al Ramz dispatcher is market-data-only: no trading actions and no P1
system pushes -- just subscribe/unsubscribe and live order-book streaming, plus the discovery
actions `search_symbols` / `iterate_symbols` (issue #116) which run against the in-memory
instrument catalog the dispatcher loads at boot.

Usage:
    python tests/alramz_cli.py                 # Start interactive mode
    python tests/alramz_cli.py --test          # Run the read-only gauntlet and exit
    python tests/alramz_cli.py --test-stream DFM,AEE000701012   # Gauntlet + live P2 lifecycle

Protocol:
    - P1 (control): ~NNNN|<json-payload>
      Every request MUST include a "correlation_id" (enforced by BaseDispatcher). Supported
      actions: subscribe / unsubscribe / subscribe_depth / unsubscribe_depth / subscribe_index /
      unsubscribe_index / get_subscriptions / search_symbols / iterate_symbols / ping / version /
      products_version.
    - P2 (async market-data push): ~<packet-length><symbol-length>|<symbol><csv-data>L
      Pushed unsolicited once a client has subscribed. The CSV is `order_book_depth` bid levels
      then `order_book_depth` ask levels as price,size pairs (missing levels 0,0), followed by
      exchange_ts_ms and transmission_time -- the field order reported by AlRamzP2ConvertClass
      .field_order(depth). The depth is read from products_version at connect time.

Symbols use the hub format EXCHANGE,ISIN (e.g. "DFM,AEE000701012" = DU on DFM); indices are
EXCHANGE,CODE (e.g. "DFM,DFMGI"). Discover them with `search` / `symbols`.
"""
import os
import sys
import json
import time
import uuid
import socket
from typing import Any, Callable, Dict, List, Optional, Tuple
sys.path.insert(0, __file__.replace('/tests/alramz_cli.py', ''))
from argus import protocol

DEFAULT_PORT = 9975

# A DFM equity that trades during Gulf market hours (DU -- Emirates Integrated Telecom).
DEFAULT_STREAM_SYMBOL = 'DFM,AEE000701012'


# =============================================================================
# P2 Protocol Parser for Order-Book Data
# =============================================================================
#
# Standalone port of argus.protocol.Protocol2Parser, mirroring the local P2PacketParser in
# tests/tv_cli.py / tests/hyper_cli.py (keeps the CLI self-contained and explicit about the wire).
# Unlike the fixed TV layout, the Al Ramz field order depends on the dispatcher's
# order_book_depth, so it is built at connect time from products_version.

class P2PacketParser:
    """
    Parser for Protocol 2 order-book packets from the Al Ramz dispatcher.
    Format: ~<packet-length><symbol-length>|<symbol><market-data>L
    """

    def __init__(self, decoding_order: List[str]):
        self.decoding_order = decoding_order

    @staticmethod
    def build_decoding_order(order_book_depth: int) -> List[str]:
        """Must match AlRamzP2ConvertClass.field_order (argus/alramz/_classes.py)."""
        fields = []
        for i in range(order_book_depth):
            fields += [f"bid{i + 1}", f"bid{i + 1}_size"]
        for i in range(order_book_depth):
            fields += [f"ask{i + 1}", f"ask{i + 1}_size"]
        fields += ["exchange_ts_ms", "transmission_time"]
        return fields

    def parse(self, packet_bytes: bytes) -> Dict[str, Any]:
        if len(packet_bytes) < 11:
            raise ValueError("Packet too short for Protocol 2 format")

        pos = 0
        if packet_bytes[pos] != ord('~'):
            raise ValueError("Invalid header: missing start marker '~'")
        pos += 1

        packet_length = int(packet_bytes[pos:pos + 4].decode('ascii'))
        pos += 4

        expected_total_length = 5 + packet_length
        if len(packet_bytes) != expected_total_length:
            raise ValueError(
                f"Packet length mismatch: expected {expected_total_length}, got {len(packet_bytes)}"
            )

        symbol_length = int(packet_bytes[pos:pos + 4].decode('ascii'))
        pos += 4

        if packet_bytes[pos] != ord('|'):
            raise ValueError("Missing pipe separator after symbol length")
        pos += 1

        symbol = packet_bytes[pos:pos + symbol_length].decode('ascii')
        pos += symbol_length

        if packet_bytes[-1] != ord('L'):
            raise ValueError("Invalid terminator: expected 'L'")

        market_data_str = packet_bytes[pos:-1].decode('ascii')
        values = self._parse_csv_values(market_data_str)

        if len(values) != len(self.decoding_order):
            raise ValueError(
                f"Field count mismatch: expected {len(self.decoding_order)} values, got {len(values)}"
            )

        result: Dict[str, Any] = {'symbol': symbol}
        for i, field_name in enumerate(self.decoding_order):
            result[field_name] = values[i]
        return result

    @staticmethod
    def _parse_csv_values(data_str: str) -> List[float]:
        if not data_str:
            raise ValueError("Empty market data")
        return [float(v) for v in data_str.split(',')]

    def parse_multiple(self, mixed_packets: bytes) -> List[Dict[str, Any]]:
        packets = []
        position = 0
        while position < len(mixed_packets):
            if mixed_packets[position] != ord('~'):
                raise ValueError(f"Invalid packet start at position {position}")
            packet_length = int(mixed_packets[position + 1:position + 5].decode('ascii'))
            total_packet_length = 5 + packet_length
            packet_bytes = mixed_packets[position:position + total_packet_length]
            packets.append(self.parse(packet_bytes))
            position += total_packet_length
        return packets


# =============================================================================
# Mixed P1/P2 Stream Splitting
# =============================================================================
#
# A subscribed socket carries P2 order-book frames interleaved with P1 responses. The two share a
# '~NNNN' length header but differ after it, so they are told apart by structure: P2's first '|'
# sits at byte 9 (after a 4-digit symbol length) and the frame ends with 'L', while P1 is '~NNNN|'
# followed directly by its JSON payload. Same splitter as tests/tv_cli.py / tests/hyper_cli.py.

def extract_p1_p2_frames(raw: bytes) -> Tuple[List[Tuple[str, bytes]], bytes]:
    """
    Split a mixed byte stream into complete frames. Returns (frames, leftover),
    where each frame is ('p1', raw_frame_bytes) or ('p2', raw_frame_bytes), and
    `leftover` holds an incomplete trailing frame to prepend on the next call.
    """
    frames: List[Tuple[str, bytes]] = []
    while raw and raw[0:1] == b'~':
        if len(raw) < 5:
            break  # need ~NNNN before any length can be read

        pipe_idx = raw.find(b'|')
        if pipe_idx == -1:
            break  # incomplete frame

        # P2 probe: first pipe at byte 9 (after the 4-digit symbol length) and
        # a trailing 'L'. If the probe fails, fall through to the P1 layout.
        if pipe_idx == 9:
            try:
                p2_packet_len = int(raw[1:5].decode('ascii'))
                p2_total = 5 + p2_packet_len
                if len(raw) >= p2_total and raw[p2_total - 1:p2_total] == b'L':
                    frames.append(('p2', raw[:p2_total]))
                    raw = raw[p2_total:]
                    continue
                if len(raw) < p2_total:
                    break  # incomplete P2 frame
            except (ValueError, UnicodeDecodeError):
                pass

        # P1 frame: ~<length>|<payload>
        try:
            payload_len = int(raw[1:pipe_idx].decode('ascii'))
        except (ValueError, UnicodeDecodeError):
            break
        frame_len = pipe_idx + 1 + payload_len
        if len(raw) < frame_len:
            break  # incomplete P1 frame
        frames.append(('p1', raw[:frame_len]))
        raw = raw[frame_len:]

    return frames, raw


# =============================================================================
# Client
# =============================================================================

class AlRamzArgusClient:
    """Client for the Argus Al Ramz dispatcher."""

    def __init__(self, host: str = 'localhost', port: int = DEFAULT_PORT):
        self.host = host
        self.port = port
        self.socket: Optional[socket.socket] = None
        self.p2_parser: Optional[P2PacketParser] = None
        self.order_book_depth: Optional[int] = None
        self._recv_buffer = b''

    def connect(self) -> None:
        try:
            self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.socket.settimeout(30)
            self.socket.connect((self.host, self.port))
        except (ConnectionRefusedError, OSError) as e:
            raise ConnectionError(f"Could not connect to dispatcher at {self.host}:{self.port} - {e}")

    def disconnect(self) -> None:
        if self.socket:
            self.socket.close()
            self.socket = None

    def _recv_framed_payload(self) -> bytes:
        """
        Read one full P1 packet off the socket and return its payload bytes.
        Interleaved P2 (order-book) frames are skipped; an incomplete trailing frame, as well as
        any complete frames after the returned one, are kept in self._recv_buffer for the next read.
        """
        if not self.socket:
            raise ConnectionError("Not connected to server")

        while True:
            frames, self._recv_buffer = extract_p1_p2_frames(self._recv_buffer)
            for i, (frame_type, frame_bytes) in enumerate(frames):
                if frame_type == 'p1':
                    later_frames = b''.join(frame for _, frame in frames[i + 1:])
                    self._recv_buffer = later_frames + self._recv_buffer
                    return protocol.decode_packet(frame_bytes)

            chunk = self.socket.recv(131072)
            if not chunk:
                raise ConnectionError("Server closed connection before responding.")
            self._recv_buffer += chunk

    def send_request(self, action: str, data: Any = None, timeout: int = 30) -> Tuple[dict, float]:
        """Send a P1 request (with a fresh correlation_id) and return (response, round-trip time)."""
        if data is None:
            data = {}

        correlation_id = str(uuid.uuid4())
        request = {'action': action, 'data': data, 'correlation_id': correlation_id}
        packet = protocol.encode_packet(json.dumps(request).encode('utf-8'))

        if not self.socket:
            raise ConnectionError("Not connected to server")

        old_timeout = self.socket.gettimeout()
        self.socket.settimeout(timeout)
        try:
            t0 = time.perf_counter()
            self.socket.sendall(packet)
            payload = self._recv_framed_payload()
            elapsed = time.perf_counter() - t0

            response = json.loads(payload.decode('utf-8'))
            response = protocol.decompress_p1_response(response)

            resp_corr_id = response.get('correlation_id')
            if resp_corr_id is not None and resp_corr_id != correlation_id:
                print(f"  ⚠ Warning: response correlation_id {resp_corr_id} does not match request {correlation_id}")

            return response, elapsed
        finally:
            self.socket.settimeout(old_timeout)

    def ping(self, timeout: int = 30) -> Tuple[str, float]:
        resp, dt = self.send_request('ping', timeout=timeout)
        if resp.get('error'):
            raise Exception(f"ping failed: {resp['error']}")
        return str(resp.get('data') or ''), dt

    def version(self, timeout: int = 30) -> Tuple[dict, float]:
        resp, dt = self.send_request('version', timeout=timeout)
        if resp.get('error'):
            raise Exception(f"version failed: {resp['error']}")
        return dict(resp.get('data') or {}), dt

    def products_version(self, timeout: int = 30) -> Tuple[dict, float]:
        """Dispatcher status incl. order_book_depth (needed to decode P2) and the catalog summary."""
        resp, dt = self.send_request('products_version', timeout=timeout)
        if resp.get('error'):
            raise Exception(f"products_version failed: {resp['error']}")
        return dict(resp.get('data') or {}), dt

    def search_symbols(self, keyword: str, limit: int = 10, timeout: int = 30) -> Tuple[List[dict], float]:
        """Fuzzy-search the in-memory instrument catalog; best match first. Each result is a full
        instrument row ({symbol, ticker, exchange, isin, type, name, ...})."""
        resp, dt = self.send_request('search_symbols', {'keyword': keyword, 'limit': limit}, timeout=timeout)
        if resp.get('error'):
            raise Exception(f"search_symbols failed: {resp['error']}")
        return list((resp.get('data') or {}).get('symbols') or []), dt

    def iterate_symbols(self, offset: int = 0, limit: int = 25, timeout: int = 30) -> Tuple[List[dict], float]:
        """One page of the full instrument catalog (offset/limit pagination)."""
        resp, dt = self.send_request('iterate_symbols', {'offset': offset, 'limit': limit}, timeout=timeout)
        if resp.get('error'):
            raise Exception(f"iterate_symbols failed: {resp['error']}")
        return list((resp.get('data') or {}).get('symbols') or []), dt

    def subscribe(self, symbols: List[str], timeout: int = 30) -> Tuple[dict, float]:
        """Subscribe to the top-of-book stream for one or more symbols."""
        resp, dt = self.send_request('subscribe', symbols, timeout=timeout)
        if resp.get('error'):
            raise Exception(f"subscribe failed: {resp['error']}")
        return dict(resp.get('data') or {}), dt

    def subscribe_depth(self, symbols: List[str], timeout: int = 30) -> Tuple[dict, float]:
        """Subscribe to the full-depth (order book) stream for one or more symbols."""
        resp, dt = self.send_request('subscribe_depth', symbols, timeout=timeout)
        if resp.get('error'):
            raise Exception(f"subscribe_depth failed: {resp['error']}")
        return dict(resp.get('data') or {}), dt

    def subscribe_index(self, indices: List[str], timeout: int = 30) -> Tuple[dict, float]:
        """Subscribe to the index quote stream for one or more indices (e.g. ['DFM,DFMGI'])."""
        resp, dt = self.send_request('subscribe_index', indices, timeout=timeout)
        if resp.get('error'):
            raise Exception(f"subscribe_index failed: {resp['error']}")
        return dict(resp.get('data') or {}), dt

    def unsubscribe(self, symbols: List[str], timeout: int = 30) -> Tuple[dict, float]:
        """Drop every mode (top-of-book, depth, index) this client holds for the symbols."""
        resp, dt = self.send_request('unsubscribe', symbols, timeout=timeout)
        if resp.get('error'):
            raise Exception(f"unsubscribe failed: {resp['error']}")
        return dict(resp.get('data') or {}), dt

    def unsubscribe_depth(self, symbols: List[str], timeout: int = 30) -> Tuple[dict, float]:
        resp, dt = self.send_request('unsubscribe_depth', symbols, timeout=timeout)
        if resp.get('error'):
            raise Exception(f"unsubscribe_depth failed: {resp['error']}")
        return dict(resp.get('data') or {}), dt

    def unsubscribe_index(self, indices: List[str], timeout: int = 30) -> Tuple[dict, float]:
        resp, dt = self.send_request('unsubscribe_index', indices, timeout=timeout)
        if resp.get('error'):
            raise Exception(f"unsubscribe_index failed: {resp['error']}")
        return dict(resp.get('data') or {}), dt

    def get_subscriptions(self, timeout: int = 30) -> Tuple[dict, float]:
        """What THIS client socket is currently subscribed to, split by mode:
        {'symbols': [...], 'depth': [...], 'indices': [...]}.
        """
        resp, dt = self.send_request('get_subscriptions', timeout=timeout)
        if resp.get('error'):
            raise Exception(f"get_subscriptions failed: {resp['error']}")
        data = resp.get('data') or {}
        return {
            'symbols': list(data.get('symbols') or []),
            'depth': list(data.get('depth') or []),
            'indices': list(data.get('indices') or []),
        }, dt

    def receive_packets(self, timeout: float = 0.1) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """
        Drain whatever packets are currently sitting on the socket, without blocking, and return
        them split by type: (P2 order-book packets, P1 system pushes). Incomplete trailing frames
        stay buffered for the next call. The Al Ramz dispatcher emits no P1 system pushes today,
        but the split is kept for API parity with the other CLIs.
        """
        if not self.socket:
            raise ConnectionError("Not connected to server")

        _ = timeout
        data = b''
        self.socket.setblocking(False)
        try:
            while True:
                try:
                    chunk = self.socket.recv(131072)
                except BlockingIOError:
                    break
                if not chunk:
                    raise ConnectionError("Server closed connection.")
                data += chunk
        finally:
            self.socket.setblocking(True)

        frames, self._recv_buffer = extract_p1_p2_frames(self._recv_buffer + data)

        p2_packets: List[Dict[str, Any]] = []
        pushes: List[Dict[str, Any]] = []
        for frame_type, frame_bytes in frames:
            if frame_type == 'p2':
                if self.p2_parser is None:
                    continue  # depth unknown until products_version has been called
                p2_packets.append(self.p2_parser.parse(frame_bytes))
                continue
            try:
                payload = protocol.decode_packet(frame_bytes)
                push = json.loads(payload.decode('utf-8'))
                pushes.append(protocol.decompress_p1_response(push))
            except (ValueError, UnicodeDecodeError):
                continue  # unparseable push -- skip rather than kill the stream

        return p2_packets, pushes

    def receive_p2_packets(self, timeout: float = 0.1) -> List[Dict[str, Any]]:
        """Return only the P2 (order-book push) packets from receive_packets(), discarding any P1
        system pushes. Kept for the gauntlet's stream checks."""
        packets, _ = self.receive_packets(timeout)
        return packets


# =============================================================================
# Gauntlet (live "test mode" that exercises every known action)
# =============================================================================
#
# Reuses AlRamzArgusClient's own methods (no separate request-building logic), so this stays honest
# about what the CLI actually calls. The gauntlet is READ-ONLY by design: it works even while the
# upstream feed is offline, as long as the dispatcher has an instrument catalog (live or disk
# cache). The live P2 lifecycle check is opt-in (--test-stream) because regional exchanges only
# tick during their session hours.

class GauntletFailure(AssertionError):
    """Raised by a gauntlet check to record a readable failure reason."""


def _check(condition: bool, message: str) -> None:
    if not condition:
        raise GauntletFailure(message)


def _gauntlet_version(client: 'AlRamzArgusClient', timeout: float) -> Tuple[float, str]:
    data, dt = client.version(timeout=timeout)
    _check(isinstance(data, dict), "response is not an object")
    _check('argus' in data, "missing 'argus' version")
    alramz_version = data.get('alramz_dispatcher')
    _check(isinstance(alramz_version, list) and len(alramz_version) == 4, f"'alramz_dispatcher' malformed: {alramz_version!r}")
    return dt, f"argus={data.get('argus')} alramz_dispatcher={alramz_version}"


def _gauntlet_ping(client: 'AlRamzArgusClient', timeout: float) -> Tuple[float, str]:
    pong, dt = client.ping(timeout=timeout)
    _check(pong == 'pong', f"expected 'pong', got {pong!r}")
    return dt, "pong"


def _gauntlet_products_version(client: 'AlRamzArgusClient', timeout: float) -> Tuple[float, str]:
    data, dt = client.products_version(timeout=timeout)
    _check(isinstance(data.get('order_book_depth'), int), "missing/invalid order_book_depth")
    client.order_book_depth = data['order_book_depth']
    client.p2_parser = P2PacketParser(P2PacketParser.build_decoding_order(client.order_book_depth))

    catalog = data.get('catalog') or {}
    _check(isinstance(catalog.get('instruments'), int), "missing catalog.instruments")
    _check(catalog['instruments'] > 0,
           f"catalog is empty ({catalog!r}) -- the dispatcher needs a session or a disk cache to serve search/iterate")
    _check(catalog.get('source') in ('live', 'disk-cache'), f"unexpected catalog source {catalog.get('source')!r}")
    return dt, (f"depth={data['order_book_depth']} authenticated={data.get('authenticated')} "
                f"connected={data.get('connected')} catalog={catalog['instruments']} ({catalog.get('source')})")


def _gauntlet_search_symbols(client: 'AlRamzArgusClient', timeout: float) -> Tuple[float, str]:
    # Exact ticker must rank first for its own search (mirrors the hyper gauntlet's check), and
    # every row must carry the human-readable identity (ticker/name) next to the opaque symbol.
    matches, dt = client.search_symbols("DU", limit=10, timeout=int(timeout))
    _check(isinstance(matches, list), "'symbols' search result is not a list")
    _check(len(matches) > 0, "search for 'DU' returned no matches")
    for row in matches:
        _check(isinstance(row, dict), f"search result row is not an object: {row!r}")
        for field in ('symbol', 'ticker', 'exchange', 'type', 'name'):
            _check(field in row, f"search result row missing '{field}': {row!r}")
    _check(matches[0]['symbol'] == "DFM,AEE000701012",
           f"exact ticker 'DU' did not rank first: {[r.get('ticker') for r in matches[:3]]!r}")
    _check(matches[0]['ticker'] == "DU", f"top row ticker is not 'DU': {matches[0]!r}")

    # An ETF's exact ticker (CHADX15) must rank first too, and its name must come back with it.
    etf, dt2 = client.search_symbols("CHADX15", limit=5, timeout=int(timeout))
    _check(etf and etf[0]['symbol'] == "ADSM,AEC01137C226", f"CHADX15 lookup wrong: {etf[:1]!r}")
    _check("LUNATE" in (etf[0].get('name') or '').upper(), f"CHADX15 name missing: {etf[0]!r}")
    return dt + dt2, f"'DU' -> {matches[0]['symbol']} ({matches[0]['ticker']}); 'CHADX15' -> {etf[0]['name'][:28]}"


def _gauntlet_iterate_symbols(client: 'AlRamzArgusClient', timeout: float) -> Tuple[float, str]:
    start = time.perf_counter()
    expected_total = (client.products_version(timeout=timeout)[0].get('catalog') or {}).get('instruments', 0)
    page_size = 100
    walked = 0
    seen = set()
    offset = 0
    pages = 0
    while True:
        page, _dt = client.iterate_symbols(offset=offset, limit=page_size, timeout=int(timeout))
        _check(isinstance(page, list), "iterate page is not a list")
        if not page:
            break
        for row in page:
            _check(isinstance(row, dict) and row.get('symbol'), f"malformed catalog row: {row!r}")
            seen.add(row['symbol'])
        walked += len(page)
        offset += len(page)
        pages += 1
        if pages > 100:  # hard stop against a runaway offset loop
            raise GauntletFailure("more than 100 pages -- pagination is not advancing")

    _check(walked == expected_total, f"walked {walked} instruments but catalog reports {expected_total}")
    _check(len(seen) == walked, "duplicate symbols across pages")
    return time.perf_counter() - start, f"{walked} instruments in {pages} page(s), no duplicates"


def _gauntlet_get_subscriptions(client: 'AlRamzArgusClient', timeout: float) -> Tuple[float, str]:
    subs, dt = client.get_subscriptions(timeout=timeout)
    for key in ('symbols', 'depth', 'indices'):
        _check(isinstance(subs.get(key), list), f"'{key}' is not a list")
        _check(all(isinstance(s, str) for s in subs[key]), f"'{key}' contains non-string symbols")
    total = len(subs['symbols']) + len(subs['depth']) + len(subs['indices'])
    return dt, f"{total} subscription(s): {subs or '(none)'}"


# -----------------------------------------------------------------------------
# Live P2 order-book lifecycle (opt-in; exchanges only tick during session hours)
# -----------------------------------------------------------------------------

def _drain_p2(client: 'AlRamzArgusClient', seconds: float, stop_on_packet: bool) -> List[Dict[str, Any]]:
    """Drain P2 packets for up to `seconds`. If `stop_on_packet`, return on the first non-empty
    drain rather than waiting out the whole window."""
    deadline = time.time() + seconds
    collected: List[Dict[str, Any]] = []
    while time.time() < deadline:
        packets = client.receive_p2_packets()
        if packets:
            collected.extend(packets)
            if stop_on_packet:
                return collected
        time.sleep(0.02)
    return collected


def _has_price_data(packet: Dict[str, Any]) -> bool:
    """True if the book carries at least one real level price. The first push after subscribing
    can be an all-zero placeholder (the dispatcher's merged state is empty until the upstream
    session's fields land), so stream checks wait for a meaningful book."""
    depth = client_depth(packet)
    for k in range(depth):
        if float(packet.get(f"bid{k + 1}", 0) or 0) > 0 or float(packet.get(f"ask{k + 1}", 0) or 0) > 0:
            return True
    return False


def client_depth(packet: Dict[str, Any]) -> int:
    """Infer the book depth from the packet's field names (bidN / askN pairs)."""
    n = 0
    for key in packet:
        if key.startswith('bid') and not key.endswith('_size') and key[3:].isdigit():
            n = max(n, int(key[3:]))
    return max(n, 1)


def _drain_until_meaningful(client: 'AlRamzArgusClient', seconds: float) -> List[Dict[str, Any]]:
    """Drain P2 packets until at least one carries real price data (or `seconds` elapse)."""
    deadline = time.time() + seconds
    collected: List[Dict[str, Any]] = []
    while time.time() < deadline:
        packets = client.receive_p2_packets()
        if packets:
            collected.extend(packets)
            if any(_has_price_data(p) for p in packets):
                return collected
        time.sleep(0.02)
    return collected


def _validate_p2_book(packet: Dict[str, Any], symbol: str) -> float:
    """Validate one decoded P2 order-book packet; return its dispatcher->CLI latency in ms."""
    _check(packet.get('symbol') == symbol, f"P2 packet symbol {packet.get('symbol')!r} != subscribed {symbol!r}")

    depth = client_depth(packet)
    last_bid = 0.0
    first_ask = None
    for k in range(depth):
        bid = float(packet.get(f"bid{k + 1}", 0) or 0)
        ask = float(packet.get(f"ask{k + 1}", 0) or 0)
        if bid > 0:
            _check(bid <= last_bid, f"bids not descending: level {k + 1} bid={bid} > previous {last_bid}")
            last_bid = bid
        if ask > 0 and first_ask is None:
            first_ask = ask
    if last_bid > 0 and first_ask is not None:
        _check(last_bid <= first_ask, f"crossed book bid={last_bid} ask={first_ask}")

    transmission_time = packet.get('transmission_time', 0)
    _check(transmission_time > 0, "P2 packet missing/zero transmission_time")
    latency_ms = time.time() * 1000.0 - transmission_time * 1000.0
    _check(
        -2000.0 < latency_ms < 5000.0,
        f"implausible dispatcher->CLI latency {latency_ms:.1f}ms (clock skew or unit mismatch?)"
    )
    return latency_ms


def _gauntlet_market_data_stream(client: 'AlRamzArgusClient', timeout: float) -> Tuple[float, str]:
    symbol = getattr(client, '_stream_symbol', DEFAULT_STREAM_SYMBOL)

    window = max(5.0, min(timeout, 20.0))
    start = time.perf_counter()

    result, _ = client.subscribe([symbol], timeout=int(timeout))
    _check(symbol in (result.get('subscribed') or []), f"subscribe did not confirm {symbol!r}: {result!r}")
    try:
        first = _drain_until_meaningful(client, window)
        meaningful = [p for p in first if _has_price_data(p)]
        _check(len(meaningful) > 0,
               f"no P2 book with price data for {symbol!r} within {window:.0f}s "
               f"(the exchange may be outside session hours)")
        latencies = [_validate_p2_book(packet, symbol) for packet in meaningful]

        # Unsubscribe: this socket must stop receiving the symbol's books.
        client.unsubscribe([symbol], timeout=int(timeout))
        _drain_p2(client, 0.5, stop_on_packet=False)  # flush in-flight pushes
        quiet = _drain_p2(client, 1.0, stop_on_packet=False)
        _check(not quiet, f"received {len(quiet)} P2 packet(s) after unsubscribing from {symbol!r}")

        # Re-subscribe: pushes must resume.
        client.subscribe([symbol], timeout=int(timeout))
        resumed = _drain_until_meaningful(client, window)
        _check(any(_has_price_data(p) for p in resumed), f"no P2 book with price data for {symbol!r} after re-subscribing")
    finally:
        try:
            client.unsubscribe([symbol], timeout=int(timeout))
        except Exception:
            pass

    dt = time.perf_counter() - start
    avg = sum(latencies) / len(latencies)
    return dt, f"symbol={symbol} meaningful_books={len(meaningful)} avg_latency={avg:.1f}ms (subscribe/unsubscribe/re-subscribe OK)"


# (display name, check function) -- add new actions here as the dispatcher's routing table grows.
GAUNTLET_CHECKS: List[Tuple[str, Callable[['AlRamzArgusClient', float], Tuple[float, str]]]] = [
    ("version", _gauntlet_version),
    ("ping", _gauntlet_ping),
    ("products_version (catalog)", _gauntlet_products_version),
    ("search_symbols", _gauntlet_search_symbols),
    ("iterate_symbols (full walk)", _gauntlet_iterate_symbols),
    ("get_subscriptions", _gauntlet_get_subscriptions),
]


def run_gauntlet(client: 'AlRamzArgusClient', timeout: float = 15.0,
                 stream_symbol: Optional[str] = None) -> bool:
    """Calls every known read-only action against a live dispatcher and validates the shape of each
    response. With `stream_symbol`, also runs the opt-in P2 order-book lifecycle check (requires the
    exchange to be inside session hours)."""
    checks = list(GAUNTLET_CHECKS)
    if stream_symbol is not None:
        client._stream_symbol = stream_symbol
        checks.append(("market_data (P2 lifecycle)", _gauntlet_market_data_stream))

    print("\n" + "=" * 72)
    print("AL RAMZ DISPATCHER GAUNTLET (live endpoint)")
    print(f"  per-check timeout: {timeout:.0f}s")
    if stream_symbol is not None:
        print(f"  stream check symbol: {stream_symbol}")
    else:
        print("  read-only checks only (use --test-stream <symbol> for the P2 lifecycle)")
    print("=" * 72)

    results: List[Tuple[str, str, float, str]] = []
    for name, check in checks:
        start = time.perf_counter()
        try:
            dt, detail = check(client, timeout)
            status, message = "PASS", detail
        except GauntletFailure as e:
            status, message, dt = "FAIL", str(e), time.perf_counter() - start
        except socket.timeout:
            status, message, dt = "FAIL", f"timed out after {timeout:.0f}s", time.perf_counter() - start
        except Exception as e:
            status, message, dt = "ERROR", f"{type(e).__name__}: {e}", time.perf_counter() - start

        results.append((name, status, dt, message))
        icon = {"PASS": "✓", "FAIL": "✗", "ERROR": "‼"}[status]
        print(f"  {icon} {name:<32} {status:<6} {dt*1000:>8.1f}ms  {message}")

    passed = sum(1 for _, status, _, _ in results if status == "PASS")
    total = len(results)
    print("=" * 72)
    print(f"  {passed}/{total} checks passed")
    print("=" * 72 + "\n")
    return passed == total


# =============================================================================
# Formatting helpers
# =============================================================================

def format_version(data: dict) -> str:
    output = []
    output.append("\n" + "=" * 60)
    output.append("VERSION")
    output.append("=" * 60)
    output.append(f"  Argus core:             {data.get('argus')}")
    output.append(f"  Al Ramz dispatcher:     {data.get('alramz_dispatcher')}")
    output.append("=" * 60)
    return "\n".join(output)


def format_catalog(info: dict) -> str:
    catalog = info.get('catalog') or {}
    output = []
    output.append("\n" + "=" * 60)
    output.append("DISPATCHER STATUS")
    output.append("=" * 60)
    output.append(f"  Authenticated:      {info.get('authenticated')}")
    output.append(f"  Upstream connected: {info.get('connected')}")
    output.append(f"  Order book depth:   {info.get('order_book_depth')}")
    output.append(f"  Catalog instruments: {catalog.get('instruments', 0)} "
                  f"(source: {catalog.get('source', 'none')}, fetched: {catalog.get('fetched_at')})")
    output.append("=" * 60)
    return "\n".join(output)


def format_search_results(rows: List[dict]) -> str:
    output = ["\n" + "=" * 78, "SEARCH RESULTS (best match first)", "=" * 78]
    if not rows:
        output.append("  (no matches)")
    for i, row in enumerate(rows):
        name = (row.get('name') or row.get('short_name') or '')[:32]
        output.append(
            f"  {i + 1:>2}. {row.get('ticker', ''):<10} {row.get('exchange', ''):<6} "
            f"{row.get('type', ''):<7} {name:<34} {row.get('symbol', '')}"
        )
    output.append("=" * 78)
    output.append("  (ticker / exchange / type / name / subscribable hub symbol)")
    return "\n".join(output)


def format_symbol_page(rows: List[dict], offset: int) -> str:
    output = ["\n" + "=" * 78, f"CATALOG PAGE (offset {offset})", "=" * 78]
    if not rows:
        output.append("  (end of catalog)")
    for i, row in enumerate(rows):
        name = (row.get('name') or row.get('short_name') or '')[:34]
        output.append(
            f"  {offset + i + 1:>5}  {row['symbol']:<22} {row.get('ticker', ''):<8} "
            f"{row.get('exchange', ''):<6} {row.get('type', ''):<7} {name}"
        )
    output.append("=" * 78)
    return "\n".join(output)


def format_book(packet: Dict[str, Any], receive_time: Optional[float] = None) -> str:
    """Format one decoded P2 order-book packet (the full merged last-known book)."""
    if receive_time is None:
        receive_time = time.time()

    depth = client_depth(packet)
    tx = packet.get('transmission_time', 0)
    net_latency_ms = (receive_time - tx) * 1000.0 if tx > 0 else 0.0

    output = []
    output.append("\n" + "=" * 60)
    output.append(f"ORDER BOOK: {packet.get('symbol')}")
    output.append("=" * 60)
    for k in range(depth):
        bid = float(packet.get(f"bid{k + 1}", 0) or 0)
        bsz = float(packet.get(f"bid{k + 1}_size", 0) or 0)
        ask = float(packet.get(f"ask{k + 1}", 0) or 0)
        asz = float(packet.get(f"ask{k + 1}_size", 0) or 0)
        if bid == 0 and ask == 0:
            continue
        output.append(f"  L{k + 1:<2} bid {bid:>12,.4f} x {bsz:>12,.2f}   |   "
                      f"ask {ask:>12,.4f} x {asz:>12,.2f}")
    ex_ts = packet.get('exchange_ts_ms', 0)
    if ex_ts > 0:
        trade_time = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(ex_ts / 1000.0))
        output.append(f"  Exchange time:  {trade_time}")
    output.append(f"  Net latency:    {net_latency_ms:.1f}ms (dispatcher -> CLI)")
    output.append("=" * 60)
    return "\n".join(output)


# =============================================================================
# Live market-data streaming (P2)
# =============================================================================

def subscribe_book_mode(client: AlRamzArgusClient, symbols: List[str], depth_mode: bool = False):
    """
    Subscribe to one or more symbols' live order books and display each update with latency.
    Press Ctrl+C to stop, unsubscribe everything, and show aggregate statistics.
    Mirrors tests/tv_cli.py's subscribe_quote_mode.
    """
    net_latencies: List[float] = []
    per_symbol_counts: Dict[str, int] = {}
    packet_count = 0
    push_count = 0
    start_time = time.time()

    verb = "depth" if depth_mode else "top-of-book"
    print(f"\n📡 Subscribing to {verb} books: {', '.join(symbols)}")
    try:
        if depth_mode:
            result, rtt = client.subscribe_depth(symbols)
        else:
            result, rtt = client.subscribe(symbols)
        print(f"✓ Subscribed successfully (RTT: {rtt*1000:.1f}ms)")
        print(f"  Subscribed: {result.get('subscribed', [])}")
        if result.get('failed'):
            print(f"  Failed: {result.get('failed', [])}")
    except Exception as e:
        print(f"✗ Subscription failed: {e}")
        return

    print(f"\n📊 Monitoring order books... Press Ctrl+C to stop and view statistics.")
    print(f"\n{'PACKET':<8} {'SYMBOL':<24} {'BID':<14} {'ASK':<14} {'SPREAD':<10} {'NET(ms)':<10}")
    print("-" * 80)

    try:
        while True:
            packets, pushes = client.receive_packets(timeout=0.1)

            for push in pushes:
                push_count += 1
                action = push.get('action', 'unknown')
                print(f"[push] {action}: {push.get('data')}")

            for packet_data in packets:
                packet_count += 1
                receive_time = time.time()
                symbol = packet_data.get('symbol', '?')
                per_symbol_counts[symbol] = per_symbol_counts.get(symbol, 0) + 1

                tx = packet_data.get('transmission_time', 0)
                net_latency_ms = (receive_time - tx) * 1000.0 if tx > 0 else 0.0
                if tx > 0:
                    net_latencies.append(net_latency_ms)

                bid = float(packet_data.get('bid1', 0) or 0)
                ask = float(packet_data.get('ask1', 0) or 0)
                spread = (ask - bid) if (bid > 0 and ask > 0) else 0.0
                print(
                    f"{packet_count:<8} {symbol:<24} "
                    f"{bid:<14,.4f} {ask:<14,.4f} {spread:<10,.4f} {net_latency_ms:<10.2f}"
                )

    except KeyboardInterrupt:
        print(f"\n\n🛑 Stopped by user.")

        try:
            print(f"📡 Unsubscribing from: {', '.join(symbols)}")
            client.unsubscribe(symbols)
            print(f"✓ Unsubscribed successfully")
        except Exception as e:
            print(f"⚠ Unsubscribe warning: {e}")

        duration = time.time() - start_time
        print(f"\n📈 Session Summary:")
        print(f"  Duration: {duration:.1f} seconds")
        print(f"  Total packets: {packet_count}")
        print(f"  System pushes: {push_count}")
        if duration > 0:
            print(f"  Packets/sec: {packet_count/duration:.1f}")
        for symbol in sorted(per_symbol_counts):
            print(f"  {symbol}: {per_symbol_counts[symbol]} packet(s)")
        if net_latencies:
            print(f"  Net latency (dispatcher -> CLI):")
            print(f"    Avg: {sum(net_latencies)/len(net_latencies):.2f}ms")
            print(f"    Min/Max: {min(net_latencies):.2f}ms / {max(net_latencies):.2f}ms")


def book_snapshot_mode(client: AlRamzArgusClient, symbol: str, timeout: float = 30.0):
    """
    One-shot snapshot: subscribe to a symbol, wait for the first meaningful P2 order book, print
    it, then unsubscribe again.
    """
    print(f"\n📸 Snapshot of {symbol} (subscribing briefly)...")
    try:
        result, rtt = client.subscribe([symbol])
        if symbol not in (result.get('subscribed') or []):
            print(f"✗ Subscribe did not confirm {symbol!r}: {result}")
            return
        print(f"✓ Subscribed (RTT: {rtt*1000:.1f}ms), waiting for first book...")

        deadline = time.time() + timeout
        while time.time() < deadline:
            packets = client.receive_p2_packets()
            for packet in packets:
                if packet.get('symbol') == symbol and _has_price_data(packet):
                    print(format_book(packet))
                    return
            time.sleep(0.05)

        print(f"✗ No book with price data for {symbol!r} within {timeout:.0f}s "
              f"(the exchange may be outside session hours)")
    except Exception as e:
        print(f"✗ Snapshot failed: {e}")
    finally:
        try:
            client.unsubscribe([symbol])
            print(f"✓ Unsubscribed from {symbol}")
        except Exception as e:
            print(f"⚠ Unsubscribe warning: {e}")


# =============================================================================
# Interactive CLI
# =============================================================================

def _parse_symbols(rest: str) -> List[str]:
    """Split the remainder of a command line into symbol tokens (whitespace or comma separated)."""
    rest = rest.replace(',', ' ')
    return [s for s in rest.split() if s]


def print_banner(host: str, port: int):
    print("\n" + "=" * 50)
    print("  Argus Al Ramz Interactive CLI")
    print(f"  Connected to {host}:{port}")
    print("  Type 'help' for commands, 'quit' to exit")
    print("=" * 50 + "\n")


def print_help():
    print("\nAvailable commands:")
    print("  ping                       - Ping the dispatcher")
    print("  version                    - Show dispatcher/component version info")
    print("  catalog                    - Dispatcher status + instrument catalog summary")
    print("  search <keyword> [limit]   - Fuzzy-search instruments (default limit 10)")
    print("  symbols [offset] [limit]   - Page through the full catalog (default 0 / 25)")
    print("  subs                       - Show this client's current subscriptions")
    print("  sub <symbol> [symbol...]   - Subscribe to top-of-book streaming (Ctrl+C to stop)")
    print("  subd <symbol> [symbol...]  - Subscribe to full-depth book streaming (Ctrl+C to stop)")
    print("  unsub <symbol> [symbol...] - Unsubscribe from one or more symbols")
    print("  subi <index> [index...]    - Subscribe to index quotes (e.g. DFM,DFMGI)")
    print("  snap <symbol>              - One-shot: subscribe, print the first book, unsubscribe")
    print("  test                       - Run the read-only gauntlet (search/iterate/status)")
    print("  teststream <symbol>        - Gauntlet + live P2 order-book lifecycle check")
    print("  clear                      - Clear screen")
    print("  help                       - Show this help")
    print("  quit                       - Exit the program")
    print("\nSymbols use the hub format EXCHANGE,ISIN (e.g. DFM,AEE000701012 = DU).")
    print("Indices use EXCHANGE,CODE (e.g. DFM,DFMGI, ADSM,ADI, TDWL,TASI).")
    print("\nExamples:")
    print("  search du                  # fuzzy-search for DU (ranks DFM's DU first)")
    print("  symbols 0 10               # first 10 catalog rows")
    print("  sub DFM,AEE000701012       # stream DU's top-of-book")
    print("  subd DFM,AEE000701012      # stream DU's full order book")
    print("  subi DFM,DFMGI             # stream the DFM general index")
    print("  snap ADSM,AEI000201014     # one-shot book snapshot of IHC")
    print("  test                       # run the read-only gauntlet")
    print()


def interactive_loop(client: AlRamzArgusClient):
    while True:
        try:
            query = input("ramz> ").strip()

            if not query:
                continue

            parts = query.split(None, 1)
            cmd = parts[0].lower()
            rest = parts[1] if len(parts) > 1 else ""

            if cmd in ['quit', 'exit', 'q']:
                print("Goodbye!")
                break
            elif cmd in ['help', 'h', '?']:
                print_help()
            elif cmd == 'clear':
                os.system('clear' if os.name == 'posix' else 'cls')
                print_banner(client.host, client.port)
            elif cmd == 'ping':
                try:
                    pong, dt = client.ping()
                    print(f"✓ Ping successful: {pong} ({dt*1000:.1f}ms)")
                except Exception as e:
                    print(f"✗ Ping failed: {e}")
            elif cmd == 'version':
                try:
                    data, dt = client.version()
                    print(format_version(data))
                    print(f"  ({dt*1000:.1f}ms)")
                except Exception as e:
                    print(f"✗ Failed to fetch version: {e}")
            elif cmd == 'catalog':
                try:
                    info, dt = client.products_version()
                    if client.p2_parser is None and isinstance(info.get('order_book_depth'), int):
                        client.order_book_depth = info['order_book_depth']
                        client.p2_parser = P2PacketParser(P2PacketParser.build_decoding_order(client.order_book_depth))
                    print(format_catalog(info))
                    print(f"  ({dt*1000:.1f}ms)")
                except Exception as e:
                    print(f"✗ Failed to fetch catalog status: {e}")
            elif cmd.startswith('search'):
                tokens = rest.split()
                if not tokens:
                    print("Usage: search <keyword> [limit]")
                else:
                    keyword = ' '.join(tokens[:-1]) if len(tokens) > 1 and tokens[-1].isdigit() else ' '.join(tokens)
                    limit = int(tokens[-1]) if len(tokens) > 1 and tokens[-1].isdigit() else 10
                    try:
                        symbols, dt = client.search_symbols(keyword, limit=limit)
                        print(f"✓ {len(symbols)} match(es) for '{keyword}' in {dt*1000:.1f}ms")
                        print(format_search_results(symbols))
                    except Exception as e:
                        print(f"✗ Search failed: {e}")
            elif cmd.startswith('symbols'):
                tokens = rest.split()
                offset = int(tokens[0]) if len(tokens) >= 1 and tokens[0].isdigit() else 0
                limit = int(tokens[1]) if len(tokens) >= 2 and tokens[1].isdigit() else 25
                try:
                    rows, dt = client.iterate_symbols(offset=offset, limit=limit)
                    print(f"✓ {len(rows)} row(s) from offset {offset} in {dt*1000:.1f}ms")
                    print(format_symbol_page(rows, offset))
                except Exception as e:
                    print(f"✗ iterate_symbols failed: {e}")
            elif cmd == 'subs':
                try:
                    subs, dt = client.get_subscriptions()
                    print(f"✓ Fetched in {dt*1000:.1f}ms")
                    for key in ('symbols', 'depth', 'indices'):
                        items = subs[key]
                        if not items:
                            print(f"  {key}: (none)")
                        for i, s in enumerate(items):
                            print(f"  {i + 1:>2}. [{key}] {s}")
                except Exception as e:
                    print(f"✗ Failed to fetch subscriptions: {e}")
            elif cmd.startswith('subd '):
                symbols = _parse_symbols(query[5:])
                if not symbols:
                    print("✗ Please provide at least one symbol. Usage: subd <EXCHANGE,ISIN> [more...]")
                else:
                    subscribe_book_mode(client, symbols, depth_mode=True)
            elif cmd.startswith('sub '):
                symbols = _parse_symbols(query[4:])
                if not symbols:
                    print("✗ Please provide at least one symbol. Usage: sub <EXCHANGE,ISIN> [more...]")
                else:
                    subscribe_book_mode(client, symbols, depth_mode=False)
            elif cmd.startswith('unsub '):
                symbols = _parse_symbols(query[6:])
                if not symbols:
                    print("✗ Please provide at least one symbol. Usage: unsub <EXCHANGE,ISIN> [more...]")
                else:
                    try:
                        result, dt = client.unsubscribe(symbols)
                        print(f"✓ Unsubscribed in {dt*1000:.1f}ms")
                        print(f"  Unsubscribed: {result.get('unsubscribed', [])}")
                        if result.get('failed'):
                            print(f"  Failed: {result.get('failed', [])}")
                    except Exception as e:
                        print(f"✗ Unsubscribe failed: {e}")
            elif cmd.startswith('subi '):
                indices = _parse_symbols(query[5:])
                if not indices:
                    print("✗ Please provide at least one index. Usage: subi <EXCHANGE,CODE> [more...]")
                else:
                    try:
                        result, dt = client.subscribe_index(indices)
                        print(f"✓ Subscribed to indices in {dt*1000:.1f}ms")
                        print(f"  Subscribed: {result.get('subscribed', [])}")
                        if result.get('failed'):
                            print(f"  Failed: {result.get('failed', [])}")
                    except Exception as e:
                        print(f"✗ Index subscription failed: {e}")
            elif cmd.startswith('snap '):
                symbols = _parse_symbols(query[5:])
                if len(symbols) != 1:
                    print("✗ Please provide exactly one symbol. Usage: snap <EXCHANGE,ISIN>")
                else:
                    book_snapshot_mode(client, symbols[0])
            elif cmd in ('test', 'gauntlet'):
                run_gauntlet(client)
            elif cmd.startswith('teststream'):
                symbols = _parse_symbols(rest)
                if not symbols:
                    print(f"Usage: teststream <EXCHANGE,ISIN>   (default {DEFAULT_STREAM_SYMBOL})")
                else:
                    run_gauntlet(client, stream_symbol=symbols[0])
            else:
                print(f"Unknown command: '{cmd}'. Type 'help' for a list of commands.")

        except KeyboardInterrupt:
            print("\nType 'quit' to exit.")
        except EOFError:
            print("\nGoodbye!")
            break


def main():
    import argparse

    parser = argparse.ArgumentParser(description='Argus Al Ramz Interactive CLI Client')
    parser.add_argument('--host', default='localhost', help='Argus server host (default: localhost)')
    parser.add_argument('--port', type=int, default=DEFAULT_PORT, help=f'Argus server port (default: {DEFAULT_PORT})')
    parser.add_argument('--test', action='store_true',
                        help='Run the read-only gauntlet against a live dispatcher and exit (no interactive prompt)')
    parser.add_argument('--test-stream', default=None, metavar='SYMBOL',
                        help='Gauntlet + live P2 order-book lifecycle check for SYMBOL '
                             f'(default: {DEFAULT_STREAM_SYMBOL}; requires session hours)')
    parser.add_argument('--test-timeout', type=float, default=15.0,
                        help='Per-check timeout in seconds for --test (default: 15)')

    args = parser.parse_args()

    client = AlRamzArgusClient(args.host, args.port)

    try:
        print(f"Connecting to Argus Al Ramz dispatcher at {args.host}:{args.port}...")
        client.connect()

        # Test connection and arm the P2 decoder (needs order_book_depth from products_version).
        pong, rtt = client.ping()
        info, _ = client.products_version()
        if isinstance(info.get('order_book_depth'), int):
            client.order_book_depth = info['order_book_depth']
            client.p2_parser = P2PacketParser(P2PacketParser.build_decoding_order(client.order_book_depth))
        catalog = info.get('catalog') or {}
        print(f"✓ Connected (ping: {pong}, alramz_dispatcher: {info.get('alramz_dispatcher')}, "
              f"catalog: {catalog.get('instruments', 0)} instruments, {rtt*1000:.1f}ms)")

        if args.test or args.test_stream:
            ok = run_gauntlet(client, timeout=args.test_timeout, stream_symbol=args.test_stream)
            sys.exit(0 if ok else 1)

        print_banner(args.host, args.port)
        interactive_loop(client)

    except ConnectionError as e:
        print(f"Connection error: {e}")
        print("Make sure the Argus Al Ramz dispatcher is running.")
        sys.exit(1)
    except KeyboardInterrupt:
        print("\nOperation cancelled.")
        sys.exit(0)
    except Exception as e:
        print(f"Error: {e}")
        sys.exit(1)
    finally:
        client.disconnect()


if __name__ == '__main__':
    main()
