"""Alias for :mod:`bot.feeds.binance` (Binance XAUUSDT depth feed)."""

from .binance import *  # noqa: F401,F403
from .binance import (  # noqa: F401
    BinanceL2Feed,
    BinanceFuturesL2Feed,
    BinanceXAUUSDTFeed,
    BinanceFeed,
    parse_book,
    DEFAULT_URL,
    DEFAULT_SYMBOL,
)
