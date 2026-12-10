"""Market-data primitives shared by feeds, strategy and execution."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from math import exp, inf
from typing import Iterable


def ensure_utc(ts: datetime) -> datetime:
    """Return ``ts`` as a timezone-aware UTC datetime (naive input is assumed UTC)."""
    if ts.tzinfo is None:
        return ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc)


class Side(str, Enum):
    BUY = "BUY"
    SELL = "SELL"

    @property
    def sign(self) -> int:
        return 1 if self is Side.BUY else -1

    @property
    def opposite(self) -> "Side":
        return Side.SELL if self is Side.BUY else Side.BUY


@dataclass(frozen=True, slots=True)
class BookLevel:
    """One price level of the book. ``size`` is in whatever unit the venue quotes."""

    price: float
    size: float


@dataclass(frozen=True, slots=True)
class TradeFlow:
    """Taker volume traded between two snapshots (Binance ``aggTrades``).

    ``buy_volume`` is volume where the taker bought (the maker was resting on the
    bid); ``sell_volume`` is the reverse. Their difference is cumulative volume
    delta (CVD) for the interval.

    ``vwap`` is the volume-weighted price of this interval's prints (``None`` when
    the venue reports volume without prices). ``history`` is an optional backfilled
    series of per-second buckets ``(ts, cvd_total, volume_total, vwap)``: the feed
    pages back through the tape at startup so the flow and tape measurements are
    usable on the first book instead of after a lookback of waiting.
    """

    buy_volume: float = 0.0
    sell_volume: float = 0.0
    trades: int = 0
    span_s: float = 0.0
    vwap: float | None = None
    history: tuple[tuple[datetime, float, float, float], ...] = ()

    @property
    def total(self) -> float:
        return self.buy_volume + self.sell_volume

    @property
    def delta(self) -> float:
        return self.buy_volume - self.sell_volume

    @property
    def bias(self) -> float:
        """Signed share of taker volume in ``[-1, 1]``: ``+1`` is all buying."""
        total = self.total
        return 0.0 if total <= 0 else self.delta / total


@dataclass(frozen=True, slots=True)
class BookSnapshot:
    """An immutable order-book snapshot, bids sorted best-first, asks best-first."""

    symbol: str
    ts: datetime
    bids: tuple[BookLevel, ...]
    asks: tuple[BookLevel, ...]
    #: Taker volume since the previous snapshot, when the venue publishes trades.
    flow: TradeFlow | None = None

    @classmethod
    def build(
        cls,
        symbol: str,
        ts: datetime,
        bids: Iterable[BookLevel],
        asks: Iterable[BookLevel],
    ) -> "BookSnapshot":
        clean_bids = sorted(
            (lvl for lvl in bids if lvl.size > 0 and lvl.price > 0), key=lambda lvl: -lvl.price
        )
        clean_asks = sorted(
            (lvl for lvl in asks if lvl.size > 0 and lvl.price > 0), key=lambda lvl: lvl.price
        )
        return cls(symbol=symbol, ts=ensure_utc(ts), bids=tuple(clean_bids), asks=tuple(clean_asks))

    # -- validity -----------------------------------------------------------------
    def __bool__(self) -> bool:
        """True only for a usable two-sided book with a positive spread."""
        return bool(self.bids) and bool(self.asks) and self.bids[0].price < self.asks[0].price

    # -- top of book ---------------------------------------------------------------
    @property
    def best_bid(self) -> float:
        return self.bids[0].price

    @property
    def best_ask(self) -> float:
        return self.asks[0].price

    @property
    def mid(self) -> float:
        return (self.best_bid + self.best_ask) / 2.0

    @property
    def spread(self) -> float:
        return self.best_ask - self.best_bid

    def spread_ticks(self, tick_size: float) -> float:
        return self.spread / tick_size if tick_size > 0 else inf

    # -- depth metrics -------------------------------------------------------------
    def depth(self, levels: int) -> tuple[float, float]:
        """Total bid and ask size over the top ``levels`` levels."""
        return (
            sum(lvl.size for lvl in self.bids[:levels]),
            sum(lvl.size for lvl in self.asks[:levels]),
        )

    def imbalance(self, levels: int = 5, decay: float = 0.3) -> float:
        """Distance-weighted depth imbalance in ``[-1, 1]``.

        ``+1`` means all displayed size sits on the bid (buy pressure), ``-1`` all on
        the ask. Levels further from the touch are discounted by ``exp(-decay * i)``.
        """
        bid_size = ask_size = 0.0
        for i in range(min(levels, len(self.bids), len(self.asks))):
            weight = exp(-decay * i)
            bid_size += self.bids[i].size * weight
            ask_size += self.asks[i].size * weight
        total = bid_size + ask_size
        return 0.0 if total <= 0 else (bid_size - ask_size) / total

    def microprice(self, levels: int = 1) -> float:
        """Size-weighted mid. Leans toward the side with less resting liquidity."""
        bid_size, ask_size = self.depth(levels)
        total = bid_size + ask_size
        if total <= 0:
            return self.mid
        return (self.best_ask * bid_size + self.best_bid * ask_size) / total


@dataclass(frozen=True, slots=True)
class Signal:
    """A trade proposal produced by the strategy; the engine applies risk to it."""

    ts: datetime
    side: Side
    score: float
    mid: float
    spread: float
    sl_distance: float
    tp_distance: float
    reason: str
