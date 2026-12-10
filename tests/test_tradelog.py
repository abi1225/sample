"""The per-trade detail log: entry/exit conditions, reasons and session labels."""

from __future__ import annotations

import csv
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from bot.config import Config
from bot.engine import Engine
from bot.execution.paper import PaperBroker
from bot.journal import Journal
from bot.models import BookLevel, BookSnapshot, Side, Signal
from bot.tradelog import (
    TradeLog,
    TradeRecord,
    details_path,
    hour_ist,
    read_rows,
    session_label,
    summarise,
    weekday_ist,
)


class DummyFeed:
    def stream(self):
        return iter(())

    def close(self) -> None:
        return None


def book(ts: datetime, mid: float = 3500.0) -> BookSnapshot:
    return BookSnapshot.build(
        "XAUUSD",
        ts,
        [BookLevel(mid - 0.05, 5.0)],
        [BookLevel(mid + 0.05, 5.0)],
    )


def replay_engine(tmp_path):
    cfg = Config.load("config.replay.toml")
    cfg = replace(
        cfg,
        signal=replace(
            cfg.signal,
            entry_score=1.1,  # never let the strategy add trades of its own
            exit_on_flip=False,
            max_hold_s=5.0,
        ),
        logging=replace(cfg.logging, trade_log=str(tmp_path / "trades.csv")),
    )
    broker = PaperBroker(cfg.symbol, starting_equity=10_000.0)
    engine = Engine(cfg, DummyFeed(), broker, journal=Journal(tmp_path / "trades.csv"))
    return engine, broker


def test_sessions_follow_the_utc_clock():
    at = lambda hour: datetime(2026, 3, 3, hour, 30, tzinfo=timezone.utc)  # noqa: E731
    assert session_label(at(2)) == "asia"
    assert session_label(at(6)) == "asia"
    assert session_label(at(9)) == "london"
    assert session_label(at(13)) == "london_ny_overlap"
    assert session_label(at(18)) == "new_york"
    assert session_label(at(21)) == "off_hours"
    assert session_label(at(23)) == "asia"


def test_ist_helpers_add_the_five_thirty_offset():
    # 03:00 UTC is 08:30 IST, so the trading-day hour and weekday are the IST ones.
    ts = datetime(2026, 3, 3, 3, 0, tzinfo=timezone.utc)
    assert hour_ist(ts) == 8
    assert weekday_ist(ts) == "Tue"
    # 20:00 UTC Monday is already 01:30 IST Tuesday - the day rolls over.
    late = datetime(2026, 3, 2, 20, 0, tzinfo=timezone.utc)
    assert hour_ist(late) == 1
    assert weekday_ist(late) == "Tue"


def test_details_file_sits_next_to_the_event_journal():
    assert details_path("logs/gold-perp_trades.csv").name == "gold-perp_trades_details.csv"


def test_old_detail_csv_is_upgraded_without_shifting_columns(tmp_path):
    """A log written before the IST columns existed keeps its values on upgrade."""
    path = tmp_path / "old_details.csv"
    path.write_text(
        "entry_ts,exit_ts,side,pnl,trade_id\n"
        "2026-03-03T03:00:00+00:00,2026-03-03T03:05:00+00:00,BUY,12.5,1\n",
        encoding="utf-8",
    )

    log = TradeLog(path)  # opening migrates the header in place
    log.record(TradeRecord(side="SELL", pnl=-3.0, entry_hour_ist=17, exit_hour_ist=18))
    log.close()

    rows = read_rows(path)
    assert len(rows) == 2
    # Old row kept by name; the new columns read as their type defaults.
    assert rows[0]["side"] == "BUY"
    assert rows[0]["pnl"] == 12.5
    assert rows[0]["entry_hour_ist"] == 0  # blank -> 0 for an int column
    # New row carries the IST hour.
    assert rows[1]["side"] == "SELL"
    assert rows[1]["entry_hour_ist"] == 17
    assert rows[1]["exit_hour_ist"] == 18


def test_trade_ids_continue_across_a_restart(tmp_path):
    path = tmp_path / "trades_details.csv"
    first = TradeLog(path)
    first.record(TradeRecord(side="BUY", pnl=1.0))
    first.close()

    restarted = TradeLog(path)
    restarted.record(TradeRecord(side="SELL", pnl=-1.0))
    restarted.close()

    with path.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert [row["trade_id"] for row in rows] == ["1", "2"]


def test_history_rows_are_typed_and_summarised(tmp_path):
    path = tmp_path / "details.csv"
    log = TradeLog(path)
    log.record(TradeRecord(exit_ts="b", lots=0.5, pnl=10.0, r_multiple=0.5, hold_s=4.0))
    log.record(TradeRecord(exit_ts="c", lots=0.5, pnl=-4.0, r_multiple=-0.2, hold_s=6.0))
    log.close()

    rows = read_rows(path)
    assert [row["pnl"] for row in rows] == [10.0, -4.0]
    assert rows[0]["lots"] == 0.5
    assert isinstance(rows[0]["trade_id"], int)

    summary = summarise(rows)
    assert summary["trades"] == 2
    assert summary["net_pnl"] == 6.0
    assert summary["win_rate"] == 50.0
    assert summary["profit_factor"] == 2.5
    assert summary["avg_r"] == 0.15
    assert summary["total_lots"] == 1.0

    # No trades yet, and no losing trade: nothing to divide by.
    assert read_rows(tmp_path / "missing.csv") == []
    assert summarise([])["profit_factor"] is None


def test_paper_broker_reports_the_exit_price_and_reason():
    broker = PaperBroker(Config.from_dict({}).symbol, starting_equity=10_000.0)
    now = datetime(2026, 3, 3, 12, 0, tzinfo=timezone.utc)
    broker.on_book(book(now))
    order = broker.market_order(Side.BUY, 0.1, 3.0, 5.0)
    assert order.ok and order.tp

    broker.on_book(book(now + timedelta(seconds=2), order.tp + 0.10))

    closed = broker.collect_closed()
    assert len(closed) == 1
    assert closed[0].reason == "take_profit"
    assert closed[0].exit_price == pytest.approx(order.tp)
    assert closed[0].pnl > 0
    assert broker.collect_closed() == []


def test_engine_records_entry_conditions_exit_reason_and_session(tmp_path):
    engine, broker = replay_engine(tmp_path)
    # 03:00 UTC on a Tuesday: the Asian session that keeps losing money.
    now = datetime(2026, 3, 3, 3, 0, tzinfo=timezone.utc)

    snapshot = book(now)
    broker.on_book(snapshot)
    engine.strategy._ema_imbalance = 0.62
    engine.strategy.score = 0.71
    engine.strategy.trend_delta = 0.35
    signal = Signal(
        ts=now,
        side=Side.BUY,
        score=0.71,
        mid=3500.0,
        spread=0.10,
        sl_distance=3.0,
        tp_distance=5.0,
        reason="test entry",
    )
    engine._try_enter(snapshot, signal, [])
    assert broker.open_positions()

    engine._on_book(book(now + timedelta(seconds=6)))  # max hold closes it
    engine._on_book(book(now + timedelta(seconds=7)))  # closure is collected here

    with (tmp_path / "trades_details.csv").open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 1
    row = rows[0]

    assert row["session"] == "asia"
    assert row["weekday"] == "Tue"
    assert int(row["entry_hour_ist"]) == 8  # 03:00 UTC == 08:30 IST
    assert int(row["exit_hour_ist"]) == 8
    assert row["side"] == "BUY"
    assert row["exit_reason"] == "max_hold"
    assert row["entry_reason"] == "test entry"
    assert float(row["entry_score"]) == pytest.approx(0.71)
    assert float(row["entry_imbalance"]) == pytest.approx(0.62)
    assert float(row["trend_delta"]) == pytest.approx(0.35)
    assert float(row["hold_s"]) == pytest.approx(6.0, abs=0.2)
    risk_amount = float(row["lots"]) * 3.0 * 100.0  # lots x stop distance x $/point
    assert float(row["risk_amount"]) == pytest.approx(risk_amount)
    assert float(row["pnl"]) < 0
    assert float(row["r_multiple"]) == pytest.approx(float(row["pnl"]) / risk_amount, abs=0.001)
    assert float(row["mae_r"]) <= 0.0


def test_engine_marks_a_bracket_fill_as_stop_loss(tmp_path):
    engine, broker = replay_engine(tmp_path)
    now = datetime(2026, 3, 3, 3, 0, tzinfo=timezone.utc)
    snapshot = book(now)
    broker.on_book(snapshot)
    signal = Signal(
        ts=now,
        side=Side.BUY,
        score=0.72,
        mid=3500.0,
        spread=0.10,
        sl_distance=3.0,
        tp_distance=5.0,
        reason="test entry",
    )
    engine._try_enter(snapshot, signal, [])

    engine._on_book(book(now + timedelta(seconds=2), 3490.0))  # stop is crossed
    engine._on_book(book(now + timedelta(seconds=3), 3490.0))

    with (tmp_path / "trades_details.csv").open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert rows and rows[0]["exit_reason"] == "stop_loss"
    assert float(rows[0]["sl_price"]) > 0
