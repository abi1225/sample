"""Broker interface shared by the live MT5 adapter and the paper broker."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, runtime_checkable

from bot.config import SymbolConfig
from bot.models import BookSnapshot, Side


@dataclass(frozen=True)
class OpenPosition:
    ticket: int
    side: Side
    lots: float
    entry_price: float
    sl: float
    tp: float
    profit: float
    opened_ts: datetime | None = None


@dataclass(frozen=True)
class OrderResult:
    ok: bool
    ticket: int | None = None
    price: float | None = None
    lots: float | None = None
    sl: float | None = None
    tp: float | None = None
    message: str = ""
    retcode: int | None = None


@dataclass(frozen=True)
class ClosedTrade:
    """A position that came off, with where and why - what the trade log needs."""

    ticket: int | None
    side: Side
    lots: float
    entry_price: float
    exit_price: float
    pnl: float
    closed_ts: datetime | None = None
    reason: str = ""


@runtime_checkable
class Broker(Protocol):
    #: Contract spec in force. The live broker overwrites this from the terminal,
    #: so sizing and spread limits use the broker's numbers, not the config file.
    spec: SymbolConfig

    def connect(self) -> None: ...

    def execution_spread_ticks(self, tick_size: float) -> float | None:
        """Spread you would actually pay to fill, in ticks (None if unknown)."""
        ...

    def is_tradable(self) -> tuple[bool, str]:
        """Whether the venue will accept an order right now (market open)."""
        ...

    def equity(self) -> float: ...

    def current_price(self) -> float | None:
        """Latest broker/MT5 price (mid), or None if unavailable."""
        ...

    def open_positions(self) -> list[OpenPosition]: ...

    def market_order(
        self, side: Side, lots: float, sl_distance: float, tp_distance: float
    ) -> OrderResult: ...

    def close_all(self, reason: str = "") -> int: ...

    def collect_closed_pnl(self) -> list[float]:
        """PnL of positions closed since the last call (empty if none)."""
        ...

    def collect_closed(self) -> list[ClosedTrade]:
        """Same closures as :meth:`collect_closed_pnl`, with price and reason.

        Optional: a broker without it still works, the detail log is just thinner.
        """
        ...

    def on_book(self, snapshot: BookSnapshot) -> None:
        """Called on every snapshot; lets the paper broker mark and fill."""
        ...

    def shutdown(self) -> None: ...
