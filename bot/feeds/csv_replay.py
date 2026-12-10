"""Replay Level 2 snapshots from a CSV export.

Two layouts are accepted, detected from the header row:

1. Price-level (LMAX / most vendor exports, one row per level per snapshot)::

       ts,symbol,level,bid_price,bid_size,ask_price,ask_size

   ``level`` starts at 1 for the touch.

2. Side-level (one row per price level of one side)::

       ts,side,price,size

Rows sharing a timestamp are merged into one snapshot. Use this feed to backtest or
to sanity-check a strategy against historical depth before going anywhere near a
live account.
"""

from __future__ import annotations

import csv
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from bot.models import BookLevel, BookSnapshot, ensure_utc

from .base import FeedError


def _parse_ts(raw: str) -> datetime:
    value = raw.strip().replace("Z", "+00:00")
    try:
        ts = datetime.fromisoformat(value)
    except ValueError as exc:
        raise FeedError(f"unparsable timestamp {raw!r} (expected ISO-8601)") from exc
    if isinstance(ts, datetime):
        return ensure_utc(ts)
    raise FeedError(f"unparsable timestamp {raw!r}")


class CsvReplayFeed:
    def __init__(
        self,
        path: str | Path,
        symbol: str = "XAUUSD",
        replay_speed: float = 0.0,
        loop: bool = False,
        depth: int = 10,
    ) -> None:
        self.path = Path(path)
        self.symbol = symbol
        self.replay_speed = replay_speed
        self.loop = loop
        self.depth = depth
        self._rows: list[BookSnapshot] | None = None

    # -- loading -------------------------------------------------------------------
    def load(self) -> list[BookSnapshot]:
        if not self.path.is_file():
            raise FeedError(f"csv not found: {self.path}")
        with self.path.open(newline="", encoding="utf-8") as handle:
            reader = csv.DictReader(handle)
            header = {name.strip().lower() for name in (reader.fieldnames or [])}
            if {"ts", "bid_price", "ask_price"}.issubset(header):
                snapshots = self._load_price_level(reader)
            elif {"ts", "side", "price", "size"}.issubset(header):
                snapshots = self._load_side_level(reader)
            else:
                raise FeedError(
                    "unrecognised CSV columns. Need either "
                    "ts,level,bid_price,bid_size,ask_price,ask_size or ts,side,price,size"
                )
        if not snapshots:
            raise FeedError(f"no book snapshots parsed from {self.path}")
        return snapshots

    def _load_price_level(self, reader: csv.DictReader) -> list[BookSnapshot]:
        grouped: dict[tuple[str, str], tuple[list[BookLevel], list[BookLevel]]] = {}
        for row in reader:
            ts_raw = (row.get("ts") or "").strip()
            if not ts_raw:
                continue
            key = (ts_raw, (row.get("symbol") or self.symbol).strip() or self.symbol)
            bids, asks = grouped.setdefault(key, ([], []))
            bid_px = _float(row.get("bid_price"))
            bid_sz = _float(row.get("bid_size"))
            ask_px = _float(row.get("ask_price"))
            ask_sz = _float(row.get("ask_size"))
            if bid_px and bid_sz:
                bids.append(BookLevel(bid_px, bid_sz))
            if ask_px and ask_sz:
                asks.append(BookLevel(ask_px, ask_sz))

        snapshots = []
        for (ts_raw, symbol), (bids, asks) in grouped.items():
            snap = BookSnapshot.build(symbol, _parse_ts(ts_raw), bids[: self.depth], asks[: self.depth])
            if snap:
                snapshots.append(snap)
        snapshots.sort(key=lambda s: s.ts)
        return snapshots

    def _load_side_level(self, reader: csv.DictReader) -> list[BookSnapshot]:
        grouped: dict[str, tuple[str, list[BookLevel], list[BookLevel]]] = {}
        for row in reader:
            ts_raw = (row.get("ts") or "").strip()
            side = (row.get("side") or "").strip().upper()
            price = _float(row.get("price"))
            size = _float(row.get("size"))
            if not ts_raw or price <= 0 or size <= 0:
                continue
            symbol = (row.get("symbol") or self.symbol).strip() or self.symbol
            _, bids, asks = grouped.setdefault(ts_raw, (symbol, [], []))
            (bids if side.startswith("B") else asks).append(BookLevel(price, size))

        snapshots = [
            BookSnapshot.build(symbol, _parse_ts(ts_raw), bids[: self.depth], asks[: self.depth])
            for ts_raw, (symbol, bids, asks) in grouped.items()
            if bids and asks
        ]
        snapshots.sort(key=lambda s: s.ts)
        return snapshots

    # -- streaming -----------------------------------------------------------------
    def stream(self) -> Iterator[BookSnapshot]:
        snapshots = self._rows if self._rows is not None else self.load()
        while True:
            previous = None
            for snap in snapshots:
                if previous is not None and self.replay_speed > 0:
                    delay = (snap.ts - previous.ts).total_seconds() / self.replay_speed
                    if delay > 0:
                        time.sleep(delay)
                previous = snap
                yield snap
            if not self.loop:
                return

    def close(self) -> None:
        self._rows = None


def _float(raw: str | None) -> float:
    if not raw:
        return 0.0
    try:
        return float(raw)
    except ValueError:
        return 0.0
