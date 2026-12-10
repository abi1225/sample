"""Live Level 2 for COMEX gold futures (GC) via Databento.

Spot XAUUSD has no order book of its own; CME's GC contract is the deepest, most
transparent gold book that a retail developer can subscribe to. This adapter streams
``mbp-10`` (market-by-price, ten levels) and republishes it as a :class:`BookSnapshot`
so the strategy can score it while MT5 executes spot XAUUSD.

Prices are futures prices. The strategy only uses *relative* book shape (imbalance,
queue changes, spread in ticks), so the futures/spot basis cancels out; ``price_shift``
is available if you want the logged prices to line up with your MT5 quotes.

Requires ``pip install databento`` and ``DATABENTO_API_KEY`` in the environment.
"""

from __future__ import annotations

import os
import queue
from datetime import datetime, timezone
from typing import Iterator

from bot.models import BookLevel, BookSnapshot

from .base import FeedError

_MBP10_RTYPE = 10


class DatabentoLiveFeed:
    def __init__(
        self,
        symbol: str = "XAUUSD",
        dataset: str = "GLBX.MDP3",
        schema: str = "mbp-10",
        symbols: tuple[str, ...] | list[str] = ("GC.c.0",),
        stype_in: str = "continuous",
        api_key_env: str = "DATABENTO_API_KEY",
        depth: int = 10,
        price_shift: float = 0.0,
        reconnect_policy: str = "reconnect",
    ) -> None:
        self.symbol = symbol
        self.dataset = dataset
        self.schema = schema
        self.symbols = list(symbols)
        self.stype_in = stype_in
        self.api_key_env = api_key_env
        self.depth = depth
        self.price_shift = price_shift
        self.reconnect_policy = reconnect_policy
        self._client = None

    def stream(self) -> Iterator[BookSnapshot]:
        try:
            import databento as db  # type: ignore[import-not-found]
        except ImportError as exc:  # pragma: no cover - optional dependency
            raise FeedError(
                "databento is not installed (pip install -r requirements-optional.txt)"
            ) from exc

        api_key = os.environ.get(self.api_key_env)
        if not api_key:
            raise FeedError(f"{self.api_key_env} is not set in the environment")

        snapshots: "queue.Queue[BookSnapshot]" = queue.Queue(maxsize=20_000)

        def on_record(record) -> None:
            snapshot = self._to_snapshot(record)
            if snapshot is None:
                return
            try:
                snapshots.put_nowait(snapshot)
            except queue.Full:
                # Drop the oldest book rather than blocking the gateway reader.
                try:
                    snapshots.get_nowait()
                    snapshots.put_nowait(snapshot)
                except queue.Empty:  # pragma: no cover - race, harmless
                    pass

        client = db.Live(key=api_key, reconnect_policy=self.reconnect_policy)
        self._client = client
        client.add_callback(on_record)
        client.subscribe(
            dataset=self.dataset,
            schema=self.schema,
            stype_in=self.stype_in,
            symbols=self.symbols,
        )
        client.start()
        try:
            while True:
                try:
                    yield snapshots.get(timeout=1.0)
                except queue.Empty:
                    continue
        finally:
            self.close()

    def _to_snapshot(self, record) -> BookSnapshot | None:
        if getattr(record, "rtype", None) != _MBP10_RTYPE:
            return None

        bids: list[BookLevel] = []
        asks: list[BookLevel] = []
        for i in range(self.depth):
            bid_px = _price(getattr(record, f"pretty_bid_{i:02d}", None))
            bid_sz = _size(getattr(record, f"bid_sz_{i:02d}", None))
            if bid_px and bid_sz:
                bids.append(BookLevel(bid_px + self.price_shift, bid_sz))
            ask_px = _price(getattr(record, f"pretty_ask_{i:02d}", None))
            ask_sz = _size(getattr(record, f"ask_sz_{i:02d}", None))
            if ask_px and ask_sz:
                asks.append(BookLevel(ask_px + self.price_shift, ask_sz))

        ts_ns = getattr(record, "ts_recv", None) or getattr(record, "ts_event", None)
        if ts_ns is None:
            ts = datetime.now(timezone.utc)
        else:
            ts = datetime.fromtimestamp(int(ts_ns) / 1e9, tz=timezone.utc)

        snapshot = BookSnapshot.build(self.symbol, ts, bids, asks)
        return snapshot if snapshot else None

    def close(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            try:
                client.stop()
            except Exception:  # pragma: no cover - best effort shutdown
                pass


def _price(value) -> float:
    """Databento uses ``UNDEF_PRICE`` / NaN for empty levels."""
    try:
        price = float(value)
    except (TypeError, ValueError):
        return 0.0
    if price != price or price <= 0 or price > 1e12:  # NaN or sentinel
        return 0.0
    return price


def _size(value) -> float:
    try:
        size = float(value)
    except (TypeError, ValueError):
        return 0.0
    return size if size > 0 else 0.0
