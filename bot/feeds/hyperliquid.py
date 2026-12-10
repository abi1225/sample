"""Free Level 2 from Hyperliquid's gold perpetual (``xyz:GOLD``).

Spot XAUUSD has no public order book and COMEX depth is licensed, so the deepest
*keyless, tick-level* gold book available for free is the HIP-3 gold perpetual on
Hyperliquid's XYZ builder dex.

Measured when this adapter was written:

    spread 0.45 bps · 20 levels a side · top ten levels 258 oz bid / 234 oz ask

For scale, one XAUUSD lot is 100 oz, and the tokenized-spot books we surveyed
(PAXG/XAUT on Kraken, OKX, Bitfinex, Gate, KuCoin) carried only 2-28 oz across
their top ten levels.

It is a *perpetual*, not spot: it has funding, trades 24/7, and holds a basis to
XAUUSD that can widen while spot gold is closed. The strategy only uses relative
book shape (imbalance, order-flow at the touch, spread in ticks), so that basis
cancels out; ``price_shift`` exists only to make logged prices line up with MT5.

No API key. ``POST https://api.hyperliquid.xyz/info`` with
``{"type": "l2Book", "coin": "xyz:GOLD"}``; a WebSocket (``wss://api.hyperliquid.xyz/ws``,
subscription type ``l2Book``) is available if you later want push instead of polling.
"""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any, Iterator

from bot.models import BookLevel, BookSnapshot

from .base import FeedError

log = logging.getLogger("bot.feeds.hyperliquid")

DEFAULT_URL = "https://api.hyperliquid.xyz/info"


def parse_book(
    payload: dict[str, Any],
    symbol: str,
    depth: int = 20,
    price_shift: float = 0.0,
) -> BookSnapshot | None:
    """Convert one ``l2Book`` response into a snapshot (``None`` if unusable)."""
    if not isinstance(payload, dict):
        return None
    levels = payload.get("levels")
    if not isinstance(levels, list) or len(levels) != 2:
        return None

    def side(rows: Any) -> list[BookLevel]:
        out: list[BookLevel] = []
        for row in rows or ():
            try:
                price = float(row["px"])
                size = float(row["sz"])
            except (KeyError, TypeError, ValueError):
                continue
            if price > 0 and size > 0:
                out.append(BookLevel(price + price_shift, size))
        return out[:depth]

    bids = side(levels[0])
    asks = side(levels[1])

    raw_ts = payload.get("time")
    if isinstance(raw_ts, (int, float)) and raw_ts > 0:
        ts = datetime.fromtimestamp(float(raw_ts) / 1000.0, tz=timezone.utc)
    else:
        ts = datetime.now(timezone.utc)

    snapshot = BookSnapshot.build(symbol, ts, bids, asks)
    return snapshot if snapshot else None


class HyperliquidL2Feed:
    """Polls the public ``l2Book`` endpoint and yields snapshots."""

    def __init__(
        self,
        symbol: str = "XAUUSD",
        coin: str = "xyz:GOLD",
        poll_interval_ms: int = 250,
        depth: int = 20,
        url: str = DEFAULT_URL,
        timeout_s: float = 5.0,
        price_shift: float = 0.0,
        max_errors: int = 20,
    ) -> None:
        self.symbol = symbol
        self.coin = coin
        self.poll_interval_s = max(poll_interval_ms, 50) / 1000.0
        self.depth = depth
        self.url = url
        self.timeout_s = timeout_s
        self.price_shift = price_shift
        self.max_errors = max_errors
        self._errors = 0

    # -- transport -----------------------------------------------------------------
    def fetch(self) -> BookSnapshot | None:
        body = json.dumps({"type": "l2Book", "coin": self.coin}).encode()
        request = urllib.request.Request(
            self.url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "xauusd-l2-bot/0.1",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
            payload = json.loads(response.read().decode("utf-8"))
        return parse_book(payload, self.symbol, self.depth, self.price_shift)

    def stream(self) -> Iterator[BookSnapshot]:
        last = None
        while True:
            try:
                snapshot = self.fetch()
            except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
                self._errors += 1
                if self._errors == 1:
                    log.warning("hyperliquid l2Book unavailable (%s); retrying", exc)
                if self._errors >= self.max_errors:
                    raise FeedError(
                        f"hyperliquid l2Book failed {self._errors} times in a row: {exc}"
                    ) from exc
                time.sleep(min(2.0, self.poll_interval_s * 4))
                continue

            if snapshot is not None:
                self._errors = 0
                key = (snapshot.ts, snapshot.best_bid, snapshot.best_ask)
                if key != last:  # skip identical polls
                    last = key
                    yield snapshot
            time.sleep(self.poll_interval_s)
            continue

    def close(self) -> None:
        return None
