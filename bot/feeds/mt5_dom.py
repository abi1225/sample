"""Level 2 from the broker's own MT5 Depth of Market.

``market_book_add`` / ``market_book_get`` are the only free way to see depth on the
instrument you actually trade. On OTC symbols such as XAUUSD most brokers either
publish nothing or publish a *synthetic* ladder (price levels derived from bid/ask
with no real size), so verify the feed with ``python -m bot doctor`` before you
trust it. See README.md for genuine depth sources.
"""

from __future__ import annotations

import time
from typing import Iterator

from bot.models import BookLevel, BookSnapshot, ensure_utc

from .base import FeedError

# ENUM_BOOK_TYPE: SELL = 1, BUY = 2, SELL_MARKET = 3, BUY_MARKET = 4
_SELL_TYPES = {1, 3}
_BUY_TYPES = {2, 4}


def import_mt5():
    """Import MetaTrader5 lazily so the rest of the bot runs on any OS."""
    try:
        import MetaTrader5 as mt5  # type: ignore[import-not-found]
    except ImportError as exc:  # pragma: no cover - platform dependent
        raise FeedError(
            "MetaTrader5 package is not installed for this Python. "
            "Use Python 3.12 (not 3.13/3.15) and run: "
            "python -m pip install MetaTrader5 (or pip install -r requirements.txt). "
            f"Original error: {exc}"
        ) from exc
    return mt5


class MT5DomFeed:
    """Polls the terminal's Depth of Market for one symbol."""

    def __init__(self, symbol: str, depth: int = 10, poll_interval_ms: int = 100) -> None:
        self.symbol = symbol
        self.depth = depth
        self.poll_interval_s = max(poll_interval_ms, 1) / 1000.0
        self._mt5 = None
        self._subscribed = False

    def stream(self) -> Iterator[BookSnapshot]:
        mt5 = import_mt5()
        self._mt5 = mt5
        if not mt5.market_book_add(self.symbol):
            raise FeedError(
                f"market_book_add({self.symbol!r}) failed: {mt5.last_error()}. "
                "This broker does not expose a Depth of Market for this symbol."
            )
        self._subscribed = True
        last_payload = None
        try:
            while True:
                items = mt5.market_book_get(self.symbol)
                if items:
                    payload = tuple((int(i.type), float(i.price), float(i.volume_real or i.volume)) for i in items)
                    if payload != last_payload:
                        last_payload = payload
                        snapshot = self._to_snapshot(items)
                        if snapshot:
                            yield snapshot
                time.sleep(self.poll_interval_s)
        finally:
            self.close()

    def _to_snapshot(self, items) -> BookSnapshot | None:
        bids: list[BookLevel] = []
        asks: list[BookLevel] = []
        for item in items:
            size = float(getattr(item, "volume_real", 0.0) or getattr(item, "volume", 0.0) or 0.0)
            price = float(item.price)
            kind = int(item.type)
            if kind in _BUY_TYPES:
                bids.append(BookLevel(price, size))
            elif kind in _SELL_TYPES:
                asks.append(BookLevel(price, size))
        bids = bids[: self.depth]
        asks = asks[: self.depth]
        from datetime import datetime, timezone

        return BookSnapshot.build(
            self.symbol, datetime.now(timezone.utc), bids, asks
        ) if bids and asks else None

    def close(self) -> None:
        if self._subscribed and self._mt5 is not None:
            try:
                self._mt5.market_book_release(self.symbol)
            finally:
                self._subscribed = False
