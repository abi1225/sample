"""Read-only MetaTrader 5 price quote, usable in paper mode.

The dashboard's "MT5 price" card needs the *broker's* quote, not the signal
venue's book. In live mode the :class:`MT5Broker` already provides it through
``current_price()``; in paper mode there is no broker connection at all, so
the card used to fall back to the feed mid (Binance) and looked like a $280
mismatch. This helper opens a read-only MT5 connection in paper mode and
returns the terminal's own tick, falling back to ``None`` when MT5 is not
available so the caller can use the feed mid instead.
"""

from __future__ import annotations

import logging
from typing import Any

from bot.config import Config
from bot.feeds.mt5_dom import import_mt5
from bot.symbols import resolve_gold_symbol

log = logging.getLogger("bot.mt5_price")

__all__ = ["Mt5PriceReader"]


class Mt5PriceReader:
    """Lazy, best-effort MT5 quote reader for paper mode."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self._mt5: Any | None = None
        self._symbol: str | None = None
        self._tried = False
        self._ok = False

    def _connect(self) -> bool:
        if self._tried:
            return self._ok
        self._tried = True
        try:
            mt5 = import_mt5()
        except Exception as exc:  # pragma: no cover - platform without MT5
            log.debug("mt5 unavailable: %s", exc)
            return False
        try:
            if not mt5.initialize():
                log.debug("mt5.initialize() failed: %s", mt5.last_error())
                return False
        except Exception as exc:
            log.debug("mt5.initialize() raised: %s", exc)
            return False
        preferred = self.config.symbol.broker_symbol or self.config.symbol.name
        try:
            resolved, _ = resolve_gold_symbol(mt5, preferred)
        except Exception as exc:
            log.debug("symbol resolution failed: %s", exc)
            resolved = None
        if not resolved:
            try:
                mt5.shutdown()
            except Exception:
                pass
            return False
        try:
            if not mt5.symbol_select(resolved, True):
                log.debug("symbol_select(%r) failed: %s", resolved, mt5.last_error())
                return False
        except Exception as exc:
            log.debug("symbol_select raised: %s", exc)
            return False
        self._mt5 = mt5
        self._symbol = resolved
        self._ok = True
        log.info("mt5 price reader: connected, symbol %s", resolved)
        return True

    def current_price(self) -> float | None:
        if not self._connect():
            return None
        mt5 = self._mt5
        symbol = self._symbol
        if mt5 is None or not symbol:
            return None
        try:
            tick = mt5.symbol_info_tick(symbol)
        except Exception as exc:
            log.debug("symbol_info_tick raised: %s", exc)
            return None
        if tick is None:
            return None
        bid = float(getattr(tick, "bid", 0.0) or 0.0)
        ask = float(getattr(tick, "ask", 0.0) or 0.0)
        if bid > 0 and ask > 0:
            return (bid + ask) / 2.0
        last = float(getattr(tick, "last", 0.0) or 0.0)
        return last if last > 0 else None

    def shutdown(self) -> None:
        if self._mt5 is not None:
            try:
                self._mt5.shutdown()
            except Exception:
                pass
            self._mt5 = None
            self._ok = False
