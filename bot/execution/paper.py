"""Paper broker: fills against the incoming Level 2 book.

Use it to run the full engine loop without a terminal (any OS), to validate the
strategy against replayed depth. Fills are deliberately pessimistic: market orders
pay the touch plus ``slippage_ticks``, exits are at the touch.

The broker holds a *list* of positions, so ``max_open_positions`` (0 = unlimited,
1 = one at a time) behaves the same here as it does against MT5.
"""

from __future__ import annotations

from datetime import datetime, timezone

from bot.config import SymbolConfig
from bot.models import BookSnapshot, Side

from .base import ClosedTrade, OpenPosition, OrderResult


def _bracket(price: float, distance: float, sign: int, digits: int) -> float:
    """Bracket price, or 0.0 when that level is disabled (distance 0)."""
    if distance <= 0:
        return 0.0
    return round(price + sign * distance, digits)


class PaperBroker:
    def __init__(
        self,
        symbol: SymbolConfig,
        starting_equity: float = 10_000.0,
        slippage_ticks: float = 1.0,
    ) -> None:
        self.spec = symbol
        self.symbol_name = symbol.name
        self.starting_equity = starting_equity
        self.slippage = slippage_ticks * symbol.tick_size
        self.value_per_price_unit = symbol.value_per_price_unit
        self._equity = starting_equity
        self._realised = 0.0
        self._positions: list[dict] = []
        self._closed_pnl: list[float] = []
        self._closed: list[ClosedTrade] = []
        self._last_book: BookSnapshot | None = None
        self._next_ticket = 1

    # -- connection ----------------------------------------------------------------
    def connect(self) -> None:
        return None

    def execution_spread_ticks(self, tick_size: float) -> float | None:
        """Paper fills at the book touch, so the book spread is what you pay."""
        book = self._last_book
        if book is None or not book or tick_size <= 0:
            return None
        return book.spread_ticks(tick_size)

    def is_tradable(self) -> tuple[bool, str]:
        return True, "ok"

    def shutdown(self) -> None:
        return None

    def equity(self) -> float:
        return self._equity + self._floating(self._last_book)

    def current_price(self) -> float | None:
        book = self._last_book
        if book is None or not book:
            return None
        try:
            return float(book.mid)
        except Exception:
            return None

    # -- positions -----------------------------------------------------------------
    def open_positions(self) -> list[OpenPosition]:
        book = self._last_book
        out: list[OpenPosition] = []
        for p in self._positions:
            out.append(
                OpenPosition(
                    ticket=p["ticket"],
                    side=p["side"],
                    lots=p["lots"],
                    entry_price=p["entry"],
                    sl=p["sl"],
                    tp=p["tp"],
                    profit=self._pnl(p, self._exit_price(book, p["side"])),
                    opened_ts=p["opened_ts"],
                )
            )
        return out

    def collect_closed_pnl(self) -> list[float]:
        pnl, self._closed_pnl = self._closed_pnl, []
        return pnl

    def collect_closed(self) -> list[ClosedTrade]:
        """Closures since the last call, with the fill price and the reason."""
        closed, self._closed = self._closed, []
        return closed

    # -- orders --------------------------------------------------------------------
    def market_order(
        self, side: Side, lots: float, sl_distance: float, tp_distance: float
    ) -> OrderResult:
        book = self._last_book
        if book is None or not book:
            return OrderResult(ok=False, message="no book to fill against")

        price = book.best_ask + self.slippage if side is Side.BUY else book.best_bid - self.slippage
        digits = self.spec.digits
        sign = -1 if side is Side.BUY else 1
        sl = _bracket(price, sl_distance, sign, digits)
        tp = _bracket(price, tp_distance, -sign, digits)
        ticket = self._next_ticket
        self._next_ticket += 1
        self._positions.append(
            {
                "ticket": ticket,
                "side": side,
                "lots": lots,
                "entry": price,
                "sl": sl,
                "tp": tp,
                "opened_ts": datetime.now(timezone.utc),
            }
        )
        return OrderResult(ok=True, ticket=ticket, price=price, lots=lots, sl=sl, tp=tp, message="filled")

    def close_all(self, reason: str = "") -> int:
        book = self._last_book
        closing, self._positions = self._positions, []
        for position in closing:
            self._close(position, self._exit_price(book, position["side"]), reason or "manual")
        return len(closing)

    # -- marking -------------------------------------------------------------------
    def on_book(self, snapshot: BookSnapshot) -> None:
        self._last_book = snapshot
        if not snapshot or not self._positions:
            return
        remaining: list[dict] = []
        for position in self._positions:
            hit = self._bracket_hit(snapshot, position)
            if hit is None:
                remaining.append(position)
            else:
                price, reason = hit
                self._close(position, price, reason)
        self._positions = remaining

    def _bracket_hit(self, snapshot: BookSnapshot, position: dict) -> tuple[float, str] | None:
        """Price and reason for a stop or target the snapshot touched, if any."""
        # A level of 0 is a disabled bracket (signal.use_sl / use_tp off).
        sl, tp = position["sl"], position["tp"]
        if position["side"] is Side.BUY:
            bid = snapshot.best_bid
            if sl > 0 and bid <= sl:
                return sl, "stop_loss"
            if tp > 0 and bid >= tp:
                return tp, "take_profit"
        else:
            ask = snapshot.best_ask
            if sl > 0 and ask >= sl:
                return sl, "stop_loss"
            if tp > 0 and ask <= tp:
                return tp, "take_profit"
        return None

    # -- internals -----------------------------------------------------------------
    def _exit_price(self, book: BookSnapshot | None, side: Side) -> float:
        if book is None or not book:
            return 0.0
        return book.best_bid if side is Side.BUY else book.best_ask

    def _pnl(self, position: dict, exit_price: float) -> float:
        move = (exit_price - position["entry"]) * position["side"].sign
        return move * position["lots"] * self.value_per_price_unit

    def _floating(self, book: BookSnapshot | None) -> float:
        return sum(self._pnl(p, self._exit_price(book, p["side"])) for p in self._positions)

    def _close(self, position: dict, exit_price: float, reason: str = "") -> None:
        pnl = self._pnl(position, exit_price)
        self._realised += pnl
        self._equity += pnl
        self._closed_pnl.append(pnl)
        self._closed.append(
            ClosedTrade(
                ticket=position["ticket"],
                side=position["side"],
                lots=position["lots"],
                entry_price=position["entry"],
                exit_price=exit_price,
                pnl=pnl,
                # The book's clock, not the wall clock: a CSV replay must produce
                # sensible holding times in the trade log.
                closed_ts=(self._last_book.ts if self._last_book else datetime.now(timezone.utc)),
                reason=reason,
            )
        )
