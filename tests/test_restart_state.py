"""A restarted engine must not restart the trading day.

The risk manager is in memory; the detail CSV is not. These cover the wiring that
seeds the day counters from the log and the day-start equity from the first book.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

import pytest

from bot.config import Config
from bot.engine import Engine
from bot.execution.paper import PaperBroker
from bot.journal import Journal
from bot.models import BookLevel, BookSnapshot
from bot.state import LiveState
from bot.tradelog import TradeLog, TradeRecord, closed_trade_history, details_path


class DummyFeed:
    def stream(self):
        return iter(())

    def close(self) -> None:
        return None


def book(ts: datetime, mid: float = 3500.0) -> BookSnapshot:
    return BookSnapshot.build(
        "XAUUSD",
        ts,
        [BookLevel(mid - 0.05, 5.0), BookLevel(mid - 0.10, 5.0)],
        [BookLevel(mid + 0.05, 5.0), BookLevel(mid + 0.10, 5.0)],
    )


def write_trade(trade_log, *, pnl: float, closed: datetime) -> None:
    log = TradeLog(details_path(trade_log))
    log.record(
        TradeRecord(
            entry_ts=(closed.replace(microsecond=0)).isoformat(),
            exit_ts=closed.isoformat(),
            side="BUY",
            lots=0.1,
            entry_price=3500.0,
            exit_price=3500.0 + pnl / 10.0,
            pnl=pnl,
        )
    )
    log.close()


def make_engine(tmp_path, **risk_overrides):
    cfg = Config.load("config.replay.toml")
    risk = {"cooldown_after_loss_s": 0.0, "cooldown_after_trade_s": 0.0, **risk_overrides}
    cfg = replace(
        cfg,
        logging=replace(cfg.logging, trade_log=str(tmp_path / "trades.csv")),
        risk=replace(cfg.risk, **risk),
    )
    engine = Engine(
        cfg,
        DummyFeed(),
        PaperBroker(cfg.symbol, starting_equity=10_000.0),
        journal=Journal(tmp_path / "events.csv"),
        state=LiveState(),
    )
    return engine


def test_closed_trade_history_reads_exit_times_and_pnl(tmp_path):
    trade_log = tmp_path / "trades.csv"
    closed = datetime.now(timezone.utc).replace(microsecond=0)
    write_trade(trade_log, pnl=-12.5, closed=closed)

    rows = closed_trade_history(details_path(trade_log))
    assert len(rows) == 1
    assert rows[0][0] == closed
    assert rows[0][1] == pytest.approx(-12.5)


def test_closed_trade_history_of_a_missing_log_is_empty(tmp_path):
    assert closed_trade_history(tmp_path / "nothing_details.csv") == []


def test_engine_seeds_todays_trades_from_the_detail_log(tmp_path):
    trade_log = tmp_path / "trades.csv"
    now = datetime.now(timezone.utc)
    write_trade(trade_log, pnl=-8.0, closed=now)
    write_trade(trade_log, pnl=4.0, closed=now)

    engine = make_engine(tmp_path, max_daily_trades=2)
    engine._seed_day()

    assert engine.risk.trades_today == 2
    assert engine.risk.realised_pnl == pytest.approx(-4.0)
    # ...and the cap counts them: a 2-trade day is already spent.
    allowed, reason = engine.risk.can_open(
        now=now, equity=10_000.0, spread_ticks=0.0, open_positions=0
    )
    assert not allowed and "max_daily_trades" in reason


def test_engine_without_a_log_starts_from_zero(tmp_path):
    engine = make_engine(tmp_path)
    engine._seed_day()
    assert engine.risk.trades_today == 0
    assert engine.risk.day_start_equity == 0.0


def test_first_book_seeds_the_day_start_equity(tmp_path):
    engine = make_engine(tmp_path)
    now = datetime.now(timezone.utc)

    engine._on_book(book(now))

    assert engine.risk.day_start_equity == pytest.approx(10_000.0)
    # The risk card's daily loss budget is drawn from this, so it is populated
    # from the first book rather than from the first entry attempt.
    assert engine.state.snapshot()["day_start_equity"] == pytest.approx(10_000.0)
