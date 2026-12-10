"""Broker adapters."""

from __future__ import annotations

from bot.config import ExecutionConfig, SymbolConfig
from bot.symbols import SymbolMap

from .base import Broker, OpenPosition, OrderResult
from .mt5_broker import MT5Broker
from .paper import PaperBroker

__all__ = ["Broker", "OpenPosition", "OrderResult", "MT5Broker", "PaperBroker", "build_broker"]


def build_broker(
    cfg: ExecutionConfig,
    symbol: SymbolConfig,
    mapping: SymbolMap | None = None,
    source: str = "",
) -> Broker:
    if cfg.mode == "live":
        return MT5Broker(
            symbol=symbol,
            magic=cfg.magic,
            deviation_points=cfg.deviation_points,
            comment=cfg.comment,
            retries=cfg.retries,
            mapping=mapping,
            source=source,
        )
    if cfg.mode == "paper":
        return PaperBroker(
            symbol=symbol,
            starting_equity=cfg.starting_equity,
            slippage_ticks=cfg.slippage_ticks,
        )
    raise ValueError(f"unknown execution.mode: {cfg.mode!r} (expected paper | live)")
