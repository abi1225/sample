"""End-to-end: CSV book -> strategy -> risk -> paper broker -> journal."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from bot.config import Config
from bot.engine import Engine
from bot.execution.paper import PaperBroker
from bot.feeds.csv_replay import CsvReplayFeed
from bot.journal import Journal

HEADER = "ts,symbol,level,bid_price,bid_size,ask_price,ask_size"


def write_book(path, snapshots: int = 60):
    start = datetime(2026, 3, 3, 12, 0, tzinfo=timezone.utc)
    lines = [HEADER]
    for i in range(snapshots):
        ts = (start + timedelta(milliseconds=100 * i)).isoformat(timespec="milliseconds")
        mid = 4000.00 + 0.02 * (i % 5)
        for level in range(1, 6):
            lines.append(
                f"{ts},XAUUSD,{level},{mid - level * 0.01:.2f},100,"
                f"{mid + (level - 1) * 0.01 + 0.01:.2f},5"
            )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class _LiveLikeBroker:
    """Account reads fail once shutdown() ran, the way MT5 does after mt5.shutdown()."""

    spec = None
    symbol_name = "XAUUSD"

    def __init__(self):
        self.connected = True

    def connect(self):
        self.connected = True

    def shutdown(self):
        self.connected = False

    def _require(self):
        if not self.connected:
            raise RuntimeError("MT5 is not connected (already shut down)")

    def equity(self):
        self._require()
        return 10_000.0

    def open_positions(self):
        self._require()
        return []

    def collect_closed_pnl(self):
        self._require()
        return []

    def is_tradable(self):
        self._require()
        return True, "ok"

    def execution_spread_ticks(self, tick_size):
        self._require()
        return 0.0

    def close_all(self, reason=""):
        self._require()
        return 0

    def on_book(self, snapshot):
        return None


class _EmptyFeed:
    def stream(self):
        return iter(())

    def close(self):
        self.closed = True


def test_engine_stops_cleanly_when_the_terminal_is_already_gone(tmp_path):
    # stopping used to read equity after broker.shutdown(), so every live stop
    # crashed with AttributeError on None and hid why the engine ended
    config = Config.from_dict(
        {
            "symbol": {"name": "XAUUSD"},
            "feed": {"type": "csv", "csv_path": str(tmp_path / "unused.csv")},
            "execution": {"mode": "live"},
            "logging": {"level": "WARNING", "trade_log": str(tmp_path / "trades.csv")},
        }
    )
    broker = _LiveLikeBroker()
    feed = _EmptyFeed()
    engine = Engine(config, feed, broker, journal=Journal(tmp_path / "trades.csv"))

    engine.run()  # must return, not raise

    assert broker.connected is False
    assert feed.closed is True


def test_engine_trades_and_journals(tmp_path):
    csv_path = write_book(tmp_path / "book.csv")
    config = Config.from_dict(
        {
            "symbol": {"name": "XAUUSD"},
            "feed": {"type": "csv", "csv_path": str(csv_path)},
            "execution": {"mode": "paper", "starting_equity": 10000.0},
            "signal": {
                "min_book_events": 3,
                "entry_score": 0.2,
                "vol_sample_s": 0.1,
                "vol_min_buckets": 3,
                "vol_horizon_s": 1.0,
                "tp_cost_mult": 0.0,
                "cost_extra_ticks": 0.0,
                "cooldown_s": 0.0,
                "min_hold_s": 0.0,
                "exit_on_flip": False,
            },
            "logging": {"level": "WARNING", "trade_log": str(tmp_path / "trades.csv")},
        }
    )
    broker = PaperBroker(config.symbol, starting_equity=10_000.0, slippage_ticks=1.0)
    journal = Journal(tmp_path / "trades.csv")
    engine = Engine(config, CsvReplayFeed(csv_path, symbol="XAUUSD"), broker, journal=journal)
    engine.run()

    log_text = (tmp_path / "trades.csv").read_text(encoding="utf-8")
    assert "filled" in log_text
    assert engine._books == 60
