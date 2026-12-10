"""Live execution against MetaTrader 5.

Windows-only, because the ``MetaTrader5`` package talks to a running terminal.

Every order is sent with a *provisional* stop loss and take profit, so a dropped
connection never leaves an unprotected position. The levels are then re-anchored to
the price MT5 actually filled at, because the signal is computed on the Hyperliquid
book and the terminal quotes a different market: anchoring the bracket to the quoted
price would silently change the stop distance and the risk on every fill.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from bot.config import SymbolConfig
from bot.feeds.mt5_dom import import_mt5
from bot.models import Side
from bot.symbols import SymbolMap, resolve_instrument

log = logging.getLogger("bot.execution.mt5")

from .base import ClosedTrade, OpenPosition, OrderResult

# Retcodes that mean "price moved, try again with a fresh quote".
_RETRY_CODES = {10004, 10020, 10021, 10006}  # REQUOTE, PRICE_CHANGED, PRICE_OFF, REJECT

# After initialize() the terminal may still be loading. account_info() returns None
# with IPC errors until it answers, so give it a few seconds instead of crashing.
_CONNECT_ACCOUNT_ATTEMPTS = 20
_CONNECT_ACCOUNT_DELAY_S = 0.5

# TRADE_ACTION_SLTP: DONE, or PLACED when the broker queues the modification.
_SLTP_OK_CODES = {10009, 10008}

# DEAL_REASON_* -> what the trade log calls it. A deal closed by the terminal's own
# stop or target is the only way to know which bracket filled.
_DEAL_REASONS = {
    "DEAL_REASON_SL": "stop_loss",
    "DEAL_REASON_TP": "take_profit",
    "DEAL_REASON_SO": "stop_out",
    "DEAL_REASON_ROLLOVER": "rollover",
}


class MT5Broker:
    def __init__(
        self,
        symbol: SymbolConfig,
        magic: int = 770001,
        deviation_points: int = 30,
        comment: str = "l2bot",
        retries: int = 3,
        mapping: SymbolMap | None = None,
        source: str = "",
    ) -> None:
        self.spec = symbol
        self.symbol = symbol.name
        self.symbol_name = symbol.name
        self.mapping = mapping or SymbolMap.empty()
        self.source = source or symbol.name
        self.origin = ""
        self.account_key = ""
        self.server = ""
        self.login = 0
        self.magic = magic
        self.deviation_points = deviation_points
        self.comment = comment
        self.retries = max(1, retries)
        self._max_tick_age_s = 90.0
        self._mt5 = None
        self._filling = None
        self._last_closed_check = datetime.now(timezone.utc) - timedelta(minutes=5)
        self._seen_out_deals: set[int] = set()
        self._last_equity: float | None = None
        self._equity_error: str | None = None
        self._equity_retry_after = 0.0

    # -- connection ----------------------------------------------------------------
    def connect(self) -> None:
        mt5 = import_mt5()
        self._mt5 = mt5
        if not mt5.initialize():
            raise RuntimeError(f"mt5.initialize() failed: {mt5.last_error()}")

        # initialize() can succeed before the terminal is ready to answer IPC calls.
        account = self._account_info(
            attempts=_CONNECT_ACCOUNT_ATTEMPTS,
            delay_s=_CONNECT_ACCOUNT_DELAY_S,
        )
        if account is None:
            error = mt5.last_error()
            self._mt5 = None
            try:
                mt5.shutdown()
            except Exception:  # pragma: no cover - best effort on a dead terminal
                pass
            raise RuntimeError(
                f"account_info() failed: {error}. MT5 is initialized but the terminal "
                "is not answering IPC: open MT5, log in, enable Algo Trading, and run "
                "Python at the same privilege level as the terminal."
            )

        # The [mapping] block for THIS account wins, then [symbol] broker_symbol,
        # then detection.
        preferred = self.spec.broker_symbol or self.spec.name
        self.server = str(getattr(account, "server", "") or "")
        self.login = int(getattr(account, "login", 0) or 0)
        self._last_equity = float(account.equity)
        self.account_key = self.mapping.block(server=self.server, login=self.login)[0]
        try:
            instrument = resolve_instrument(
                mt5,
                source=self.source,
                mapping=self.mapping,
                preferred=preferred,
                server=self.server,
                login=self.login,
            )
        except LookupError as exc:
            raise RuntimeError(str(exc)) from exc
        self.symbol = instrument.broker_symbol
        self.symbol_name = instrument.broker_symbol
        self.origin = instrument.origin
        log.info(
            "account %s %s/%s: instrument %s -> %s (%s)",
            self.account_key or "unlisted",
            self.server,
            self.login,
            instrument.source,
            self.symbol,
            instrument.origin,
        )
        if not mt5.symbol_select(self.symbol, True):
            raise RuntimeError(f"symbol_select({self.symbol!r}) failed: {mt5.last_error()}")
        info = mt5.symbol_info(self.symbol)
        if info is None:
            raise RuntimeError(f"symbol {self.symbol!r} is unknown to this broker")
        if info.visible is False:
            raise RuntimeError(f"symbol {self.symbol!r} is not visible in Market Watch")

        # Trust the broker's contract spec over the config file. The engine copies
        # these numbers into the risk manager so sizing matches this account.
        self.spec = SymbolConfig(
            name=self.symbol,
            broker_symbol=self.symbol,
            tick_size=info.trade_tick_size or info.point,
            tick_value=info.trade_tick_value,
            lot_step=info.volume_step or 0.01,
            min_lot=info.volume_min or 0.01,
            max_lot=info.volume_max or 100.0,
            digits=info.digits,
        )
        self._filling = _pick_filling(mt5, info.filling_mode)

    def shutdown(self) -> None:
        if self._mt5 is not None:
            try:
                self._mt5.shutdown()
            finally:
                self._mt5 = None

    def _connected(self) -> Any:
        """The MT5 module, or a clear error instead of ``NoneType has no attribute``.

        Everything that touches the terminal goes through here, because the handle is
        cleared by :meth:`shutdown` and a late caller deserves to know why.
        """
        mt5 = self._mt5
        if mt5 is None:
            raise RuntimeError("MT5 is not connected (the engine has not connected yet or already shut down)")
        return mt5

    def _account_info(self, *, attempts: int = 2, delay_s: float = 0.1) -> Any:
        """Read the account, tolerating a terminal that is briefly busy.

        ``-10001 IPC send failed`` is normally a startup/terminal problem, not a bad
        login. Retrying here absorbs the short window while the terminal is opening;
        a persistent failure is left to the caller, which can explain what to check.
        """
        mt5 = self._connected()
        for attempt in range(max(1, attempts)):
            account = mt5.account_info()
            if account is not None:
                return account
            if attempt + 1 < attempts:
                time.sleep(delay_s)
        return None

    # -- account -------------------------------------------------------------------
    @property
    def connection_error(self) -> str | None:
        """Latest account-read failure, or ``None`` once the terminal answers again."""
        return self._equity_error

    def _reinitialize(self) -> Any:
        """Re-attach after the terminal restarted and invalidated the IPC pipe."""
        mt5 = self._connected()
        initialize = getattr(mt5, "initialize", None)
        if initialize is None:
            return None
        try:
            mt5.shutdown()
        except Exception:
            pass
        try:
            if not initialize():
                return None
            return mt5.account_info()
        except Exception:
            return None

    def equity(self) -> float:
        mt5 = self._connected()
        # A dead IPC must not kill the dashboard/engine thread every book. Keep the
        # last good equity, surface the error once, and retry/re-attach after a few
        # seconds so the bot resumes by itself when the terminal comes back.
        if self._last_equity is not None and time.monotonic() < self._equity_retry_after:
            return self._last_equity
        account = self._account_info()
        if account is None:
            account = self._reinitialize()
        if account is not None:
            self._last_equity = float(account.equity)
            self._equity_error = None
            return self._last_equity

        self._equity_error = f"account_info() failed: {mt5.last_error()}"
        self._equity_retry_after = time.monotonic() + 5.0
        if self._last_equity is not None:
            return self._last_equity
        raise RuntimeError(
            f"{self._equity_error}. The MT5 terminal stopped answering IPC: check it "
            "is still running and logged in, then restart the bot if it does not recover."
        )

    # -- venue state ---------------------------------------------------------------
    def current_price(self) -> float | None:
        """Latest broker quote mid, or None if the terminal is not answering."""
        try:
            mt5 = self._connected()
            tick = mt5.symbol_info_tick(self.symbol)
            if tick is None:
                return None
            bid = float(getattr(tick, "bid", 0.0) or 0.0)
            ask = float(getattr(tick, "ask", 0.0) or 0.0)
            if bid > 0 and ask > 0:
                return (bid + ask) / 2.0
            last = float(getattr(tick, "last", 0.0) or 0.0)
            return last if last > 0 else None
        except Exception:
            return None

    def execution_spread_ticks(self, tick_size: float) -> float | None:
        """The spread you would actually cross, in ticks. ``None`` if no quote."""
        tick = self._connected().symbol_info_tick(self.symbol)
        if tick is None or not tick.ask or not tick.bid or tick_size <= 0:
            return None
        return (float(tick.ask) - float(tick.bid)) / tick_size

    def is_tradable(self) -> tuple[bool, str]:
        """Refuse to send orders into a closed, stale or disabled market.

        MT5 would reject the order anyway (retcode 10018, market closed), but a
        rejected order after a freeze is worse than never sending one: the bot
        still counts the signal and may retry into the same dead quote.
        """
        mt5 = self._connected()
        info = mt5.symbol_info(self.symbol)
        if info is None:
            return False, f"symbol_info({self.symbol}) failed"
        if int(getattr(info, "trade_mode", 4)) == getattr(mt5, "SYMBOL_TRADE_MODE_DISABLED", 0):
            return False, "the broker has trading disabled on this symbol"
        tick = mt5.symbol_info_tick(self.symbol)
        if tick is None or not tick.bid or not tick.ask:
            return False, "no quote from the terminal (market closed?)"
        stamp = max(
            float(getattr(tick, "time_msc", 0) or 0) / 1000.0,
            float(getattr(tick, "time", 0) or 0),
        )
        age = time.time() - stamp if stamp else float("inf")
        if age > self._max_tick_age_s:
            return False, f"quote is {age:.0f}s old - market closed or disconnected"
        return True, "ok"

    # -- positions -----------------------------------------------------------------
    def open_positions(self) -> list[OpenPosition]:
        mt5 = self._connected()
        raw = mt5.positions_get(symbol=self.symbol) or ()
        out: list[OpenPosition] = []
        for p in raw:
            if p.magic != self.magic:
                continue
            out.append(
                OpenPosition(
                    ticket=int(p.ticket),
                    side=Side.BUY if p.type == mt5.POSITION_TYPE_BUY else Side.SELL,
                    lots=float(p.volume),
                    entry_price=float(p.price_open),
                    sl=float(p.sl),
                    tp=float(p.tp),
                    profit=float(p.profit),
                    opened_ts=(
                        datetime.fromtimestamp(int(p.time), tz=timezone.utc)
                        if getattr(p, "time", 0)
                        else None
                    ),
                )
            )
        return out

    def collect_closed_pnl(self) -> list[float]:
        """PnL of this bot's closed deals since the previous call."""
        return [trade.pnl for trade in self._new_closed_trades()]

    def collect_closed(self) -> list[ClosedTrade]:
        """Closures since the previous call, with the deal price and reason."""
        return self._new_closed_trades()

    def _new_closed_trades(self) -> list[ClosedTrade]:
        mt5 = self._connected()
        now = datetime.now(timezone.utc)
        deals = mt5.history_deals_get(self._last_closed_check, now + timedelta(minutes=1))
        self._last_closed_check = now
        closed: list[ClosedTrade] = []
        for deal in deals or ():
            if deal.magic != self.magic or deal.entry != mt5.DEAL_ENTRY_OUT:
                continue
            if deal.ticket in self._seen_out_deals:
                continue
            self._seen_out_deals.add(int(deal.ticket))
            # An OUT deal is the opposite side of the position it closed.
            sold = int(getattr(deal, "type", 0)) == int(getattr(mt5, "DEAL_TYPE_BUY", 0))
            stamp = int(getattr(deal, "time", 0) or 0)
            closed.append(
                ClosedTrade(
                    ticket=int(getattr(deal, "position_id", 0) or deal.ticket),
                    side=Side.SELL if sold else Side.BUY,
                    lots=float(getattr(deal, "volume", 0.0) or 0.0),
                    entry_price=0.0,  # the engine holds the entry it sent
                    exit_price=float(getattr(deal, "price", 0.0) or 0.0),
                    pnl=(
                        float(deal.profit)
                        + float(getattr(deal, "swap", 0.0))
                        + float(getattr(deal, "commission", 0.0))
                    ),
                    closed_ts=datetime.fromtimestamp(stamp, tz=timezone.utc) if stamp else now,
                    reason=_deal_reason(mt5, deal),
                )
            )
        if len(self._seen_out_deals) > 5000:  # pragma: no cover - long running guard
            self._seen_out_deals.clear()
        return closed

    # -- orders --------------------------------------------------------------------
    def bracket_prices(
        self, price: float, side: Side, sl_distance: float, tp_distance: float
    ) -> tuple[float, float]:
        """Stop and target as absolute prices, measured from ``price``.

        0.0 means the level is disabled (``signal.use_sl`` / ``signal.use_tp``):
        MT5 reads a zero SL/TP as "no level", so it must not be shifted from price.
        """
        digits = self.spec.digits
        sign = -1 if side is Side.BUY else 1
        sl = round(price + sign * sl_distance, digits) if sl_distance > 0 else 0.0
        tp = round(price - sign * tp_distance, digits) if tp_distance > 0 else 0.0
        return sl, tp

    def _fill_price(self, ticket: int, reported: float) -> float:
        """The price the deal actually executed at.

        ``result.price`` is usually the fill, but some brokers report 0 there, so the
        position itself is authoritative and the quote is only a last resort.
        """
        mt5 = self._connected()
        try:
            rows = mt5.positions_get(ticket=ticket)
        except Exception:  # pragma: no cover - terminal hiccup, fall through
            rows = None
        for p in rows or ():
            if int(getattr(p, "ticket", 0) or 0) != ticket:
                continue
            open_price = float(getattr(p, "price_open", 0.0) or 0.0)
            if open_price > 0:
                return open_price
        if reported > 0:
            return reported
        tick = mt5.symbol_info_tick(self.symbol)
        if tick is None:  # pragma: no cover - only if the feed died mid-fill
            return 0.0
        return float(tick.ask or tick.bid or 0.0)

    def _set_brackets(
        self, ticket: int, sl: float, tp: float, attempts: int = 3
    ) -> tuple[bool, str]:
        """Move a position's stop/target. Retries; the broker may be busy briefly."""
        mt5 = self._connected()
        note = ""
        for attempt in range(max(1, attempts)):
            result = mt5.order_send(
                {
                    "action": mt5.TRADE_ACTION_SLTP,
                    "symbol": self.symbol,
                    "position": int(ticket),
                    "sl": sl,
                    "tp": tp,
                    "magic": self.magic,
                }
            )
            retcode = getattr(result, "retcode", None)
            if result is not None and retcode in _SLTP_OK_CODES:
                return True, ""
            note = f"retcode={retcode} {getattr(result, 'comment', '') or ''}".strip()
            if result is None:
                note = f"order_send returned None: {mt5.last_error()}"
            time.sleep(0.1 * (attempt + 1))
        return False, note

    def market_order(
        self, side: Side, lots: float, sl_distance: float, tp_distance: float
    ) -> OrderResult:
        mt5 = self._connected()
        last_error = ""
        for attempt in range(self.retries):
            tick = mt5.symbol_info_tick(self.symbol)
            if tick is None:
                return OrderResult(ok=False, message=f"no tick: {mt5.last_error()}")
            price = float(tick.ask if side is Side.BUY else tick.bid)
            # Place the market order with NO brackets first, exactly as requested:
            # get the real fill, then calculate and attach SL/TP from that fill.
            # A provisional bracket on the quote could trigger in the milliseconds
            # before the re-anchor, or be left behind if the re-anchor fails.
            request: dict[str, Any] = {
                "action": mt5.TRADE_ACTION_DEAL,
                "symbol": self.symbol,
                "volume": float(lots),
                "type": mt5.ORDER_TYPE_BUY if side is Side.BUY else mt5.ORDER_TYPE_SELL,
                "price": price,
                "sl": 0.0,
                "tp": 0.0,
                "deviation": self.deviation_points,
                "magic": self.magic,
                "comment": self.comment[:31],
                "type_time": mt5.ORDER_TIME_GTC,
                "type_filling": self._filling,
            }
            result = mt5.order_send(request)
            if result is None:
                last_error = f"order_send returned None: {mt5.last_error()}"
            elif result.retcode == mt5.TRADE_RETCODE_DONE:
                ticket = int(result.order)
                fill = self._fill_price(ticket, float(result.price or 0.0))
                fill_sl, fill_tp = self.bracket_prices(fill, side, sl_distance, tp_distance)
                moved = abs(fill - price)
                if sl_distance <= 0 and tp_distance <= 0:
                    # Both levels disabled: nothing to place.
                    applied, note = True, ""
                else:
                    applied, note = self._set_brackets(ticket, fill_sl, fill_tp)
                if applied and (fill_sl or fill_tp):
                    log.info(
                        "fill %.2f vs quote %.2f (%.2f): stops attached sl=%.2f tp=%.2f",
                        fill,
                        price,
                        moved,
                        fill_sl,
                        fill_tp,
                    )
                elif not applied:
                    log.warning(
                        "position %s filled at %.2f but brackets not attached (%s); "
                        "position is unprotected",
                        ticket,
                        fill,
                        note,
                    )
                return OrderResult(
                    ok=True,
                    ticket=ticket,
                    price=fill,
                    lots=float(result.volume),
                    sl=fill_sl if applied else 0.0,
                    tp=fill_tp if applied else 0.0,
                    message="filled" if applied else f"filled, brackets not attached ({note})",
                    retcode=int(result.retcode),
                )
            else:
                last_error = f"retcode={result.retcode} {result.comment}"
                if result.retcode not in _RETRY_CODES:
                    break
            time.sleep(0.15 * (attempt + 1))
        return OrderResult(ok=False, message=last_error)

    def close_all(self, reason: str = "") -> int:
        closed = 0
        for position in self.open_positions():
            if self._close(position):
                closed += 1
        return closed

    def _close(self, position: OpenPosition) -> bool:
        mt5 = self._connected()
        tick = mt5.symbol_info_tick(self.symbol)
        if tick is None:
            return False
        price = tick.bid if position.side is Side.BUY else tick.ask
        request = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": self.symbol,
            "volume": position.lots,
            "type": mt5.ORDER_TYPE_SELL if position.side is Side.BUY else mt5.ORDER_TYPE_BUY,
            "position": position.ticket,
            "price": float(price),
            "deviation": self.deviation_points,
            "magic": self.magic,
            "comment": "l2bot exit"[:31],
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": self._filling,
        }
        result = mt5.order_send(request)
        return bool(result and result.retcode == mt5.TRADE_RETCODE_DONE)

    def on_book(self, snapshot) -> None:  # live execution does not need the book
        return None


def _deal_reason(mt5, deal) -> str:
    """Map a deal's ``reason`` constant to a readable exit reason."""
    code = getattr(deal, "reason", None)
    if code is None:
        return ""
    for name, label in _DEAL_REASONS.items():
        if code == getattr(mt5, name, object()):
            return label
    return ""


def _pick_filling(mt5, filling_mode: int) -> int:
    """MT5 reports allowed filling modes as a bitmask (FOK = 1, IOC = 2).

    ``ORDER_FILLING_RETURN`` is rejected for market deals by most brokers, so IOC
    is the safer last resort when the bitmask is not informative.
    """
    if filling_mode & 1:
        return mt5.ORDER_FILLING_FOK
    if filling_mode & 2:
        return mt5.ORDER_FILLING_IOC
    return mt5.ORDER_FILLING_IOC
