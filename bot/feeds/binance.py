"""Free Level 2 from Binance's XAUUSDT (gold) USD-M perpetual.

Binance's TradFi perpetuals include ``XAUUSDT`` (gold, USDT-settled), listed
2026-01-05. Its public depth endpoint needs no API key:

    GET https://fapi.binance.com/fapi/v1/depth?symbol=XAUUSDT&limit=20

Response shape::

    {"lastUpdateId": ..., "E": <ms>, "T": <ms>,
     "bids": [["4381.17", "11.397"], ...],
     "asks": [["4381.18", "31.320"], ...]}

Prices are in USDT per XAU, sizes in XAU (one contract = one XAU ounce), with a
0.01 price tick. Like the Hyperliquid perp it is a perpetual, not spot, so it
trades 24/7 and holds a basis to spot gold; the strategy only uses relative book
shape, so that basis cancels out. ``price_shift`` exists only to line logged
prices up with MT5.

Depth alone says nothing about who is *taking* liquidity, so the feed also polls
the public tape:

    GET https://fapi.binance.com/fapi/v1/aggTrades?symbol=XAUUSDT&limit=1000

Each print carries ``m``: ``true`` means the buyer was the maker, so the taker
sold. Splitting volume on that flag gives taker buy vs taker sell (CVD), which
is attached to the snapshot as :class:`~bot.models.TradeFlow`. The cursor is the
aggregate-trade id, so prints are counted exactly once even across retries.

Live streaming uses the Binance futures WebSocket (partial book depth at 100ms
plus the trade stream); REST is retained for one-shot fetches and history seed.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Iterator

from bot.models import BookLevel, BookSnapshot, TradeFlow

from .base import FeedError

try:
    from websockets.sync.client import connect as _ws_connect
    _WS_AVAILABLE = True
except Exception:  # pragma: no cover - optional dependency
    _ws_connect = None
    _WS_AVAILABLE = False

log = logging.getLogger("bot.feeds.binance")

DEFAULT_URL = "https://fapi.binance.com/fapi/v1/depth"
DEFAULT_TRADES_URL = "https://fapi.binance.com/fapi/v1/aggTrades"
DEFAULT_SYMBOL = "XAUUSDT"

#: How much tape the feed pages back through at startup, in seconds.
DEFAULT_HISTORY_S = 60.0
#: Backfilled prints are collapsed into buckets of this width (one point each).
HISTORY_BUCKET_S = 1.0
#: Requests the backfill may spend: the seed page plus two older ones (weight 20
#: each, so 60 against a 2400/min IP budget).
MAX_HISTORY_PAGES = 3


def payload_error(payload: Any) -> str | None:
    """Return Binance's error message when ``payload`` is an error body.

    Binance answers a rejected request with ``{"code": ..., "msg": ...}`` and no
    ``bids``/``asks``. Without this the feed would treat it as an empty book and
    poll forever in silence.
    """
    if not isinstance(payload, dict) or isinstance(payload.get("bids"), list):
        return None
    msg = payload.get("msg")
    if not msg:
        return None
    code = payload.get("code")
    return f"{code}: {msg}" if code is not None else str(msg)


def parse_book(
    payload: dict[str, Any],
    symbol: str,
    depth: int = 20,
    price_shift: float = 0.0,
) -> BookSnapshot | None:
    """Convert one Binance ``/fapi/v1/depth`` response into a snapshot.

    Returns ``None`` when the payload is unusable (missing sides, crossed book).
    """
    if not isinstance(payload, dict):
        return None
    bids_raw = payload.get("bids")
    asks_raw = payload.get("asks")
    if not isinstance(bids_raw, list) or not isinstance(asks_raw, list):
        return None

    def side(rows: Any) -> list[BookLevel]:
        out: list[BookLevel] = []
        for row in rows or ():
            if not isinstance(row, (list, tuple)) or len(row) < 2:
                continue
            try:
                price = float(row[0])
                size = float(row[1])
            except (TypeError, ValueError):
                continue
            if price > 0 and size > 0:
                out.append(BookLevel(price + price_shift, size))
        return out[:depth]

    bids = side(bids_raw)
    asks = side(asks_raw)

    raw_ts = payload.get("T", payload.get("E"))
    if isinstance(raw_ts, (int, float)) and raw_ts > 0:
        ts = datetime.fromtimestamp(float(raw_ts) / 1000.0, tz=timezone.utc)
    else:
        ts = datetime.now(timezone.utc)

    snapshot = BookSnapshot.build(symbol, ts, bids, asks)
    return snapshot if snapshot else None


def parse_trades(rows: Any, since_id: int | None = None) -> tuple[TradeFlow, int | None]:
    """Aggregate one ``aggTrades`` page into taker buy / sell volume.

    Returns ``(flow, last_id)``. Prints at or below ``since_id`` are skipped, so
    overlapping pages and retries cannot double count.
    """
    buy = sell = 0.0
    count = 0
    notional = 0.0
    priced = 0.0
    first_ts: float | None = None
    last_ts: float | None = None
    last_id = since_id
    if not isinstance(rows, list):
        return TradeFlow(), since_id
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            trade_id = int(row["a"])
            qty = float(row["q"])
            ts_ms = float(row["T"])
        except (KeyError, TypeError, ValueError):
            continue
        if since_id is not None and trade_id <= since_id:
            continue
        if qty <= 0:
            continue
        if row.get("m") is True:  # buyer was the maker, so the taker sold
            sell += qty
        else:
            buy += qty
        try:
            price = float(row["p"])
        except (KeyError, TypeError, ValueError):
            price = 0.0
        if price > 0:
            # The executed price is what the tape trend is built on, so keep its
            # volume-weighted average alongside the volume split.
            notional += price * qty
            priced += qty
        count += 1
        last_id = trade_id if last_id is None else max(last_id, trade_id)
        first_ts = ts_ms if first_ts is None else min(first_ts, ts_ms)
        last_ts = ts_ms if last_ts is None else max(last_ts, ts_ms)
    span = 0.0 if first_ts is None or last_ts is None else max(0.0, (last_ts - first_ts) / 1000.0)
    return (
        TradeFlow(
            buy_volume=buy,
            sell_volume=sell,
            trades=count,
            span_s=span,
            vwap=notional / priced if priced > 0 else None,
        ),
        last_id,
    )


def history_buckets(
    rows: list[dict[str, Any]], cutoff_ms: float
) -> list[tuple[datetime, float, float, float]]:
    """Collapse backfilled prints into per-second ``(ts, cvd, volume, vwap)`` buckets.

    Per-second buckets are the smallest series that is still a *price path*: raw
    prints can sit on the same price for minutes, and a regression over repeated
    prices has zero step variance, which my ``t`` statistic reports as infinite.
    """
    buckets: dict[int, list[float]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            ts_ms = float(row["T"])
            qty = float(row["q"])
            price = float(row["p"])
        except (KeyError, TypeError, ValueError):
            continue
        if qty <= 0 or price <= 0 or ts_ms < cutoff_ms:
            continue
        second = int(ts_ms // (HISTORY_BUCKET_S * 1000.0))
        acc = buckets.setdefault(second, [0.0, 0.0, 0.0, 0.0])
        acc[0 if row.get("m") is not True else 1] += qty
        acc[2] += price * qty
        acc[3] += qty
    out: list[tuple[datetime, float, float, float]] = []
    cvd = volume = 0.0
    for second in sorted(buckets):
        buy, sell, notional, qty = buckets[second]
        cvd += buy - sell
        volume += buy + sell
        out.append(
            (
                datetime.fromtimestamp(second, tz=timezone.utc),
                cvd,
                volume,
                notional / qty if qty > 0 else 0.0,
            )
        )
    return out


def merge_flow(first: TradeFlow | None, second: TradeFlow | None) -> TradeFlow | None:
    """Add two adjacent intervals' taker volume.

    ``stream`` drops polls whose book is identical to the previous one, but the
    trade cursor has already advanced by then: without this the prints of a
    skipped poll vanish from the CVD and the flow filter reads quieter than the
    tape really was.
    """
    if first is None:
        return second
    if second is None:
        return first
    priced = [(part.vwap, part.total) for part in (first, second) if part.vwap is not None]
    weight = sum(size for _, size in priced)
    return TradeFlow(
        buy_volume=first.buy_volume + second.buy_volume,
        sell_volume=first.sell_volume + second.sell_volume,
        trades=first.trades + second.trades,
        span_s=first.span_s + second.span_s,
        vwap=(
            sum(price * size for price, size in priced) / weight if weight > 0 else None
        ),
        history=first.history or second.history,
    )


class BinanceL2Feed:
    """Polls the public Binance depth endpoint and yields snapshots."""

    def __init__(
        self,
        symbol: str = "XAUUSD",
        binance_symbol: str = DEFAULT_SYMBOL,
        poll_interval_ms: int = 250,
        depth: int = 20,
        url: str = DEFAULT_URL,
        timeout_s: float = 5.0,
        price_shift: float = 0.0,
        max_errors: int = 20,
        flow: bool = True,
        trades_url: str = DEFAULT_TRADES_URL,
        flow_limit: int = 1000,
        flow_history_s: float = DEFAULT_HISTORY_S,
        flow_seed_only: bool = False,
        flow_poll_interval_s: float = 0.0,
        record_path: str = "",
        diag_path: str = "",
    ) -> None:
        self.symbol = symbol
        self.binance_symbol = binance_symbol
        self.poll_interval_s = max(poll_interval_ms, 50) / 1000.0
        self.depth = depth
        self.url = url
        self.timeout_s = timeout_s
        self.price_shift = price_shift
        self.max_errors = max_errors
        self.flow = flow
        self.trades_url = trades_url
        self.flow_limit = max(1, flow_limit)
        self.flow_history_s = max(0.0, flow_history_s)
        self.flow_seed_only = flow_seed_only
        # 0 (or unset) means "as fast as possible" -> use the depth poll interval.
        if not flow:
            self.flow_poll_interval_s = 0.0
        elif flow_poll_interval_s and flow_poll_interval_s > 0:
            self.flow_poll_interval_s = flow_poll_interval_s
        else:
            self.flow_poll_interval_s = self.poll_interval_s
        self.record_path = record_path
        self.diag_path = diag_path
        self._diag_file = None
        self._last_yielded_ts: float | None = None
        # Background flow thread state.
        self._flow_lock = threading.Lock()
        self._pending_flow: TradeFlow | None = None
        self._flow_stop = threading.Event()
        self._flow_thread: threading.Thread | None = None
        self._errors = 0
        self._outage_started: float | None = None
        self._last_trade_id: int | None = None
        self._flow_errors = 0
        self._record_file = None

    # -- transport --------------------------------------------------------------
    def fetch(self) -> BookSnapshot | None:
        params = urllib.parse.urlencode(
            {"symbol": self.binance_symbol, "limit": self.depth}
        )
        request = urllib.request.Request(
            f"{self.url}?{params}",
            headers={"User-Agent": "xauusd-l2-bot/0.1"},
            method="GET",
        )
        with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
            payload = json.loads(response.read().decode("utf-8"))
        error = payload_error(payload)
        if error is not None:
            raise ValueError(f"binance refused the depth request ({error})")
        snapshot = parse_book(payload, self.symbol, self.depth, self.price_shift)
        if snapshot is None:
            return None
        # Flow is polled by a background thread when streaming; when fetch() is
        # called directly (tests, one-shot) fall back to a synchronous poll.
        if self._flow_thread is None:
            flow = self._fetch_flow()
        else:
            flow = self._consume_flow()
        return replace(snapshot, flow=flow) if flow is not None else snapshot

    def _trades_page(self, from_id: int | None = None) -> list[dict[str, Any]]:
        """One ``aggTrades`` page.

        With no ``from_id`` this follows the live cursor (one print past the last
        one counted); with an explicit id it reads from that id forward, which is
        how the startup backfill walks backwards through the tape.
        """
        params: dict[str, Any] = {
            "symbol": self.binance_symbol,
            "limit": self.flow_limit,
        }
        if from_id is not None:
            params["fromId"] = max(1, int(from_id))
        elif self._last_trade_id is not None:
            params["fromId"] = self._last_trade_id + 1
        request = urllib.request.Request(
            f"{self.trades_url}?{urllib.parse.urlencode(params)}",
            headers={"User-Agent": "xauusd-l2-bot/0.1"},
            method="GET",
        )
        with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
            payload = json.loads(response.read().decode("utf-8"))
        if not isinstance(payload, list):
            error = payload_error(payload)
            raise ValueError(
                f"binance refused the aggTrades request ({error or 'unexpected body'})"
            )
        return payload

    def _seed_flow(self) -> TradeFlow:
        """Read the recent tape, page back over the history window, seed the cursor.

        The backfilled prints travel in ``TradeFlow.history`` as per-second buckets
        so the strategy can warm its CVD (flow veto) and its tape trend on the very
        first book, instead of blocking for a full lookback after every restart.
        They are *history*: the returned interval volume is zero and the cursor is
        left at the newest print, so nothing is counted twice.
        """
        rows = self._trades_page()
        if not rows:
            return TradeFlow()
        cutoff_ms = (time.time() - self.flow_history_s) * 1000.0
        collected: list[dict[str, Any]] = [row for row in rows if isinstance(row, dict)]
        seen = {int(row["a"]) for row in collected if "a" in row}
        pages = 1
        while self.flow_history_s > 0 and pages < MAX_HISTORY_PAGES:
            ids = [int(row["a"]) for row in rows if isinstance(row, dict) and "a" in row]
            stamps = [float(row["T"]) for row in rows if isinstance(row, dict) and "T" in row]
            if not ids or not stamps or min(stamps) <= cutoff_ms or min(ids) <= 1:
                break
            older = self._trades_page(min(ids) - self.flow_limit)
            fresh = [
                row
                for row in older
                if isinstance(row, dict) and int(row.get("a", -1)) not in seen
            ]
            if not fresh:
                break
            collected.extend(fresh)
            seen.update(int(row["a"]) for row in fresh if "a" in row)
            rows = fresh
            pages += 1
        if seen:
            self._last_trade_id = max(seen)
        if self.flow_history_s <= 0:
            return TradeFlow()
        return TradeFlow(history=tuple(history_buckets(collected, cutoff_ms)))

    def _fetch_flow(self) -> TradeFlow | None:
        """Taker volume since the previous call, or ``None`` when unavailable."""
        if not self.flow:
            return None
        try:
            if self._last_trade_id is None:
                # First call: seed the cursor from the newest page, page backwards
                # to fill the history window, and count nothing as this interval's
                # volume - old prints must not arrive as one giant delta.
                self._last_flow_poll = time.monotonic()
                return self._seed_flow()
            buy = sell = 0.0
            count = 0
            span = 0.0
            notional = 0.0
            priced = 0.0
            for _ in range(3):  # catch up when a burst filled a whole page
                rows = self._trades_page()
                batch, self._last_trade_id = parse_trades(rows, self._last_trade_id)
                buy += batch.buy_volume
                sell += batch.sell_volume
                count += batch.trades
                span = max(span, batch.span_s)
                if batch.vwap is not None and batch.total > 0:
                    notional += batch.vwap * batch.total
                    priced += batch.total
                if len(rows) < self.flow_limit:
                    break
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
            self._flow_errors += 1
            reason = self._describe_error(exc)
            if self._flow_errors == 1 or self._flow_errors % 10 == 0:
                log.warning(
                    "binance aggTrades unavailable (attempt %d): %s; "
                    "trend runs without taker flow",
                    self._flow_errors,
                    reason,
                )
            return None
        self._flow_errors = 0
        return TradeFlow(
            buy_volume=buy,
            sell_volume=sell,
            trades=count,
            span_s=span,
            vwap=notional / priced if priced > 0 else None,
        )

    def _log_depth(self, snapshot: BookSnapshot) -> None:
        """Say once what the venue actually sent, so a thin book is not a mystery."""
        bids, asks = len(snapshot.bids), len(snapshot.asks)
        bid_size, ask_size = snapshot.depth(5)
        log.info(
            "binance %s depth: %d/%d bid, %d/%d ask levels; best %.2f/%.2f; "
            "top-5 size %.3f/%.3f",
            self.binance_symbol,
            bids,
            self.depth,
            asks,
            self.depth,
            snapshot.best_bid,
            snapshot.best_ask,
            bid_size,
            ask_size,
        )
        if bids < self.depth or asks < self.depth:
            log.warning(
                "binance %s sent a partial book (%d bid / %d ask of %d levels): "
                "the venue is thin at this depth, not the feed",
                self.binance_symbol,
                bids,
                asks,
                self.depth,
            )

    @staticmethod
    def _describe_error(exc: BaseException) -> str:
        """Render the exact failure reason, including HTTP status/body when present."""
        import urllib.error as _ue
        if isinstance(exc, _ue.HTTPError):
            body = ""
            try:
                raw = exc.read()
                body = raw.decode("utf-8", errors="replace")[:500]
            except Exception:
                body = "<unreadable body>"
            return f"HTTP {exc.code} {exc.reason}: {body}"
        if isinstance(exc, _ue.URLError):
            return f"URLError: {exc.reason!r}"
        return f"{type(exc).__name__}: {exc}"

    def _consume_flow(self) -> TradeFlow | None:
        """Take the flow accumulated by the background thread (if any)."""
        with self._flow_lock:
            flow = self._pending_flow
            self._pending_flow = None
        return flow

    def _merge_pending(self, flow: TradeFlow | None) -> None:
        if flow is None:
            return
        with self._flow_lock:
            self._pending_flow = merge_flow(self._pending_flow, flow)

    def _flow_loop(self) -> None:
        """Background thread: seed flow history, then poll aggTrades on its own cadence."""
        try:
            flow = self._fetch_flow()
            self._merge_pending(flow)
            if self.flow_seed_only:
                return
            while not self._flow_stop.is_set():
                # Wait for the interval, but wake promptly on stop.
                if self._flow_stop.wait(timeout=self.flow_poll_interval_s):
                    break
                flow = self._fetch_flow()
                self._merge_pending(flow)
        except Exception as exc:  # never crash the main loop
            log.warning("binance flow thread stopped: %s", self._describe_error(exc))

    def _start_flow_thread(self) -> None:
        if not self.flow or self._flow_thread is not None:
            return
        self._flow_stop.clear()
        self._flow_thread = threading.Thread(
            target=self._flow_loop, name="binance-flow", daemon=True
        )
        self._flow_thread.start()

    def _stop_flow_thread(self) -> None:
        self._flow_stop.set()
        thread = self._flow_thread
        self._flow_thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=5.0)

    def stream(self) -> Iterator[BookSnapshot]:
        """Live stream.

        Prefers the Binance WebSocket (push, no rate limits, no polling stalls)
        when ``websockets`` is available; falls back to the REST poller otherwise.
        A REST seed still runs once at startup to backfill flow history.
        """
        if not _WS_AVAILABLE:
            log.warning(
                "websockets not installed; falling back to REST polling "
                "(pip install websockets to remove rate-limit risk)"
            )
            return self._stream_rest()
        return self._stream_ws()

    def _seed_flow_history(self) -> None:
        """One REST pass to backfill flow history; updates ``_last_trade_id``."""
        if not self.flow or self.flow_history_s <= 0:
            return
        try:
            flow = self._fetch_flow()
            self._seeded_history = getattr(flow, "history", ()) or ()
            self._history_pending = True
        except Exception as exc:
            log.warning("binance flow seed failed: %s", self._describe_error(exc))
            self._seeded_history = ()
            self._history_pending = False

    def _fetch_depth_raw(self, limit: int = 1000) -> dict[str, Any]:
        params = {"symbol": self.binance_symbol, "limit": limit}
        request = urllib.request.Request(
            f"{self.url}?{urllib.parse.urlencode(params)}",
            headers={"User-Agent": "xauusd-l2-bot/0.1"},
            method="GET",
        )
        with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
            payload = json.loads(response.read().decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("binance depth: unexpected body")
        err = payload_error(payload)
        if err is not None:
            raise ValueError(f"binance refused the depth request ({err})")
        return payload

    def _stream_ws(self) -> Iterator[BookSnapshot]:
        symbol = self.binance_symbol.lower()
        uri = (
            f"wss://fstream.binance.com/stream?streams="
            f"{symbol}@depth20@100ms/{symbol}@trade"
        )
        last = None
        logged = False
        pending: TradeFlow | None = None
        self._seeded_history = getattr(self, "_seeded_history", ())
        self._history_pending = getattr(self, "_history_pending", False)
        self._seed_flow_history()
        self._ws_flow_rows: list[dict[str, Any]] = []
        backoff = 1.0
        try:
            while True:
                try:
                    with _ws_connect(uri, open_timeout=self.timeout_s) as ws:
                        log.info("binance websocket connected: %s", uri)
                        backoff = 1.0
                        for raw in ws:
                            _msg_started = time.monotonic()
                            try:
                                msg = json.loads(raw)
                            except (TypeError, ValueError):
                                continue
                            data = msg.get("data") if isinstance(msg, dict) else None
                            if not isinstance(data, dict):
                                data = msg if isinstance(msg, dict) else None
                            if not isinstance(data, dict):
                                continue
                            # aggTrade -> accumulate.
                            if data.get("e") in ("aggTrade", "trade"):
                                d = dict(data)
                                if "a" not in d and "t" in d:
                                    d["a"] = d["t"]
                                self._ws_flow_rows.append(d)
                                continue
                            # partial book depth (full top-20 snapshot)
                            if "b" not in data and "bids" not in data:
                                continue
                            # normalize b/a -> bids/asks
                            payload = dict(data)
                            if "bids" not in payload and "b" in payload:
                                payload["bids"] = payload.get("b") or []
                            if "asks" not in payload and "a" in payload:
                                payload["asks"] = payload.get("a") or []
                            snapshot = parse_book(
                                payload, self.symbol, depth=self.depth,
                                price_shift=self.price_shift,
                            )
                            if snapshot is None:
                                continue
                            if not logged:
                                self._log_depth(snapshot)
                                logged = True
                            # flow
                            flow: TradeFlow | None = None
                            if self.flow:
                                rows = self._ws_flow_rows
                                self._ws_flow_rows = []
                                f, new_id = parse_trades(rows, since_id=self._last_trade_id)
                                if new_id is not None:
                                    self._last_trade_id = new_id
                                if self._history_pending:
                                    f = replace(f, history=self._seeded_history)
                                    self._history_pending = False
                                flow = f
                            snapshot = replace(snapshot, flow=flow)
                            gap_s = None
                            if self._last_yielded_ts is not None:
                                gap_s = snapshot.ts.timestamp() - self._last_yielded_ts
                            self._write_diag(
                                ok=True,
                                fetch_elapsed=time.monotonic() - _msg_started,
                                snapshot=snapshot,
                                error=None,
                                gap_s=gap_s,
                            )
                            key = (snapshot.ts, snapshot.best_bid, snapshot.best_ask)
                            if key != last:
                                if pending is not None:
                                    snapshot = replace(
                                        snapshot, flow=merge_flow(pending, snapshot.flow)
                                    )
                                    pending = None
                                if self.record_path:
                                    self._record(snapshot)
                                self._last_yielded_ts = snapshot.ts.timestamp()
                                last = key
                                yield snapshot
                            else:
                                pending = merge_flow(pending, snapshot.flow)
                except Exception as exc:
                    reason = self._describe_error(exc)
                    log.warning("binance websocket error: %s; reconnecting in %.1fs", reason, backoff)
                    self._write_diag(ok=False, fetch_elapsed=0.0, snapshot=None,
                                     error=reason, gap_s=None)
                    time.sleep(backoff)
                    backoff = min(backoff * 2, 30.0)
                    continue
        finally:
            pass

    def _stream_rest(self) -> Iterator[BookSnapshot]:
        """Legacy REST poller (kept as fallback)."""
        last = None
        logged = False
        pending: TradeFlow | None = None
        self._start_flow_thread()
        try:
            while True:
                _fetch_started = time.monotonic()
                try:
                    snapshot = self.fetch()
                except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
                    self._errors += 1
                    if self._outage_started is None:
                        self._outage_started = time.monotonic()
                    reason = self._describe_error(exc)
                    if self._errors == 1 or self._errors % 10 == 0:
                        elapsed = (
                            time.monotonic() - self._outage_started
                            if self._outage_started is not None
                            else 0.0
                        )
                        log.warning(
                            "binance depth unavailable (attempt %d, %.0fs into outage): %s",
                            self._errors,
                            elapsed,
                            reason,
                        )
                    if self._errors >= self.max_errors:
                        log.error(
                            "binance depth giving up after %d consecutive failures: %s",
                            self._errors,
                            reason,
                        )
                        raise FeedError(
                            f"binance depth failed {self._errors} times in a row: {reason}"
                        ) from exc
                    self._write_diag(
                        ok=False,
                        fetch_elapsed=time.monotonic() - _fetch_started,
                        snapshot=None,
                        error=reason,
                        gap_s=None,
                    )
                    time.sleep(min(2.0, self.poll_interval_s * 4))
                    continue

                if self._errors:
                    elapsed = (
                        time.monotonic() - self._outage_started
                        if self._outage_started is not None
                        else 0.0
                    )
                    log.info(
                        "binance depth recovered after %d failed attempt(s) "
                        "(%.1fs outage)",
                        self._errors,
                        elapsed,
                    )
                    self._errors = 0
                    self._outage_started = None

                _fetch_elapsed = time.monotonic() - _fetch_started
                if _fetch_elapsed >= 2.0:
                    log.warning(
                        "binance depth slow fetch: %.2fs (timeout %.1fs)",
                        _fetch_elapsed,
                        self.timeout_s,
                    )

                if snapshot is not None:
                    if not logged:
                        self._log_depth(snapshot)
                        logged = True
                    self._errors = 0
                    gap_s = None
                    if self._last_yielded_ts is not None:
                        gap_s = snapshot.ts.timestamp() - self._last_yielded_ts
                    self._write_diag(
                        ok=True,
                        fetch_elapsed=_fetch_elapsed,
                        snapshot=snapshot,
                        error=None,
                        gap_s=gap_s,
                    )
                    key = (snapshot.ts, snapshot.best_bid, snapshot.best_ask)
                    if key != last:
                        if pending is not None:
                            snapshot = replace(snapshot, flow=merge_flow(pending, snapshot.flow))
                            pending = None
                        if self.record_path:
                            self._record(snapshot)
                        self._last_yielded_ts = snapshot.ts.timestamp()
                        last = key
                        yield snapshot
                    else:
                        pending = merge_flow(pending, snapshot.flow)
                time.sleep(self.poll_interval_s)
                continue
        finally:
            self._stop_flow_thread()

    def _record(self, snapshot: BookSnapshot) -> None:
        """Append one snapshot as a JSON line for replay / a day of L2 data."""
        import json as _json
        if self._record_file is None:
            try:
                self._record_file = open(self.record_path, "a", encoding="utf-8")
            except OSError as exc:
                log.warning("binance record: cannot open %s (%s)", self.record_path, exc)
                self.record_path = ""
                return
        try:
            row = {
                "ts": snapshot.ts.isoformat(),
                "best_bid": snapshot.best_bid,
                "best_ask": snapshot.best_ask,
                "mid": snapshot.mid,
                "bids": [[lvl.price, lvl.size] for lvl in snapshot.bids],
                "asks": [[lvl.price, lvl.size] for lvl in snapshot.asks],
            }
            if snapshot.flow is not None:
                row["flow"] = {
                    "buy": snapshot.flow.buy_volume,
                    "sell": snapshot.flow.sell_volume,
                    "trades": snapshot.flow.trades,
                }
            self._record_file.write(_json.dumps(row) + "\n")
            self._record_file.flush()
        except OSError as exc:
            log.warning("binance record: write failed (%s)", exc)

    def _write_diag(self, *, ok: bool, fetch_elapsed: float, snapshot, error: str | None, gap_s: float | None) -> None:
        if not self.diag_path:
            return
        import json as _json
        if self._diag_file is None:
            try:
                self._diag_file = open(self.diag_path, "a", encoding="utf-8")
            except OSError as exc:
                log.warning("binance diag: cannot open %s (%s)", self.diag_path, exc)
                self.diag_path = ""
                return
        try:
            top_bid = top_ask = None
            if snapshot is not None:
                if snapshot.bids:
                    top_bid = sum(lvl.size for lvl in snapshot.bids[:5])
                if snapshot.asks:
                    top_ask = sum(lvl.size for lvl in snapshot.asks[:5])
            flow_info = None
            if snapshot is not None and snapshot.flow is not None:
                flow_info = {
                    "trades": snapshot.flow.trades,
                    "buy": round(snapshot.flow.buy_volume, 4),
                    "sell": round(snapshot.flow.sell_volume, 4),
                    "vwap": (round(snapshot.flow.vwap, 4) if snapshot.flow.vwap is not None else None),
                }
            row = {
                "ts": (snapshot.ts.isoformat() if snapshot is not None else None),
                "ok": ok,
                "fetch_ms": round(fetch_elapsed * 1000.0, 1),
                "best_bid": (snapshot.best_bid if snapshot is not None else None),
                "best_ask": (snapshot.best_ask if snapshot is not None else None),
                "mid": (snapshot.mid if snapshot is not None else None),
                "top5_bid": (round(top_bid, 4) if top_bid is not None else None),
                "top5_ask": (round(top_ask, 4) if top_ask is not None else None),
                "levels": (len(snapshot.bids) if snapshot is not None else 0,
                           len(snapshot.asks) if snapshot is not None else 0),
                "flow": flow_info,
                "gap_s": (round(gap_s, 2) if gap_s is not None else None),
                "error": error,
            }
            self._diag_file.write(_json.dumps(row) + "\n")
            self._diag_file.flush()
        except OSError as exc:
            log.warning("binance diag: write failed (%s)", exc)

    def close(self) -> None:
        self._stop_flow_thread()
        if self._record_file is not None:
            try:
                self._record_file.close()
            except OSError:
                pass
            self._record_file = None
        if self._diag_file is not None:
            try:
                self._diag_file.close()
            except OSError:
                pass
            self._diag_file = None
        return None


# Aliases kept for callers that name the feed after the venue or instrument.
BinanceFuturesL2Feed = BinanceL2Feed
BinanceXAUUSDTFeed = BinanceL2Feed
BinanceFeed = BinanceL2Feed
