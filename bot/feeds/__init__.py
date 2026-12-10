"""Level 2 feed adapters. Each one yields :class:`~bot.models.BookSnapshot` objects."""

from __future__ import annotations

from bot.config import FeedConfig, SymbolConfig

from .base import BookFeed, FeedError
from .csv_replay import CsvReplayFeed
from .databento_live import DatabentoLiveFeed
from .binance import BinanceL2Feed
from .hyperliquid import HyperliquidL2Feed
from .mt5_dom import MT5DomFeed

__all__ = [
    "BookFeed",
    "FeedError",
    "BinanceL2Feed",
    "CsvReplayFeed",
    "DatabentoLiveFeed",
    "HyperliquidL2Feed",
    "MT5DomFeed",
    "build_feed",
]


def build_feed(cfg: FeedConfig, symbol: SymbolConfig) -> BookFeed:
    if cfg.type == "mt5":
        return MT5DomFeed(
            symbol=symbol.name,
            depth=cfg.depth,
            poll_interval_ms=cfg.poll_interval_ms,
        )
    if cfg.type == "csv":
        if not cfg.csv_path:
            raise FeedError("feed.type = 'csv' requires feed.csv_path")
        return CsvReplayFeed(
            path=cfg.csv_path,
            symbol=symbol.name,
            replay_speed=cfg.replay_speed,
            loop=cfg.loop_replay,
            depth=cfg.depth,
        )
    if cfg.type in ("binance", "binance_futures", "binance_xauusdt"):
        return BinanceL2Feed(
            symbol=symbol.name,
            binance_symbol=cfg.binance_symbol,
            poll_interval_ms=cfg.poll_interval_ms,
            depth=cfg.depth,
            url=cfg.binance_url,
            timeout_s=cfg.binance_timeout_s,
            max_errors=cfg.binance_max_errors,
            price_shift=cfg.price_shift,
            flow=cfg.binance_flow,
            trades_url=cfg.binance_trades_url,
            flow_limit=cfg.binance_flow_limit,
            flow_history_s=cfg.binance_flow_history_s,
            flow_seed_only=cfg.binance_flow_seed_only,
            flow_poll_interval_s=cfg.binance_flow_poll_interval_s,
            record_path=cfg.binance_record_path,
            diag_path=cfg.binance_diag_path,
        )
    if cfg.type == "hyperliquid":
        return HyperliquidL2Feed(
            symbol=symbol.name,
            coin=cfg.hl_coin,
            poll_interval_ms=cfg.poll_interval_ms,
            depth=cfg.depth,
            url=cfg.hl_url,
            timeout_s=cfg.hl_timeout_s,
            price_shift=cfg.price_shift,
        )
    if cfg.type == "databento":
        return DatabentoLiveFeed(
            symbol=symbol.name,
            dataset=cfg.databento_dataset,
            schema=cfg.databento_schema,
            symbols=cfg.databento_symbols,
            stype_in=cfg.databento_stype,
            api_key_env=cfg.databento_api_key_env,
            depth=cfg.depth,
            price_shift=cfg.price_shift,
        )
    raise FeedError(
        f"unknown feed.type: {cfg.type!r} (expected mt5 | csv | databento | hyperliquid | binance)"
    )
