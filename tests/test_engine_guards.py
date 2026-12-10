from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from bot.config import Config
from bot.engine import Engine
from bot.execution.paper import PaperBroker
from bot.journal import Journal
from bot.models import BookLevel, BookSnapshot, Side
from bot.state import LiveState


class DummyFeed:
    def stream(self):
        return iter(())

    def close(self) -> None:
        return None


def make_book(ts: datetime, mid: float = 3500.0) -> BookSnapshot:
    return BookSnapshot.build(
        "XAUUSD",
        ts,
        [BookLevel(mid - 0.05, 5.0), BookLevel(mid - 0.10, 5.0)],
        [BookLevel(mid + 0.05, 5.0), BookLevel(mid + 0.10, 5.0)],
    )


def make_engine(tmp_path, **signal_overrides):
    cfg = Config.load("config.replay.toml")
    cfg = replace(cfg, signal=replace(cfg.signal, **signal_overrides))
    broker = PaperBroker(cfg.symbol, starting_equity=10_000.0)
    engine = Engine(
        cfg,
        DummyFeed(),
        broker,
        journal=Journal(tmp_path / "trades.csv"),
        state=LiveState(),
    )
    return engine, broker


def test_max_hold_closes_the_position(tmp_path):
    engine, broker = make_engine(tmp_path, max_hold_s=5.0, exit_on_flip=False, entry_score=1.1)
    now = datetime.now(timezone.utc)
    broker.on_book(make_book(now))
    assert broker.market_order(Side.BUY, 0.1, 3.0, 5.0).ok

    engine._on_book(make_book(now + timedelta(seconds=6)))
    assert broker.open_positions() == []


def test_manual_close_flattens_on_the_next_book(tmp_path):
    engine, broker = make_engine(tmp_path, max_hold_s=0.0, exit_on_flip=False, entry_score=1.1)
    now = datetime.now(timezone.utc)
    broker.on_book(make_book(now))
    assert broker.market_order(Side.BUY, 0.1, 3.0, 5.0).ok

    engine.request_close_all()
    engine._on_book(make_book(now + timedelta(seconds=1)))

    assert broker.open_positions() == []
    assert any(ev["kind"] == "CLOSE" for ev in engine.state.snapshot()["events"])


def test_set_fixed_lots_applies_without_a_restart(tmp_path):
    engine, _broker = make_engine(tmp_path)

    engine.set_fixed_lots(0.03)

    assert engine.risk.limits.fixed_lots == pytest.approx(0.03)
    assert engine.risk.lot_size(10_000.0, 3.0) == pytest.approx(0.03)
    assert engine.state.snapshot()["risk"]["fixed_lots"] == pytest.approx(0.03)


def test_position_survives_before_max_hold(tmp_path):
    engine, broker = make_engine(tmp_path, max_hold_s=60.0, exit_on_flip=False, entry_score=1.1)
    now = datetime.now(timezone.utc)
    broker.on_book(make_book(now))
    assert broker.market_order(Side.BUY, 0.1, 3.0, 5.0).ok

    engine._on_book(make_book(now + timedelta(seconds=6)))
    assert len(broker.open_positions()) == 1


def test_hold_clock_survives_a_restart(tmp_path):
    """No engine memory: the broker's open time must still drive min_hold."""
    engine, broker = make_engine(tmp_path, max_hold_s=0.0, exit_on_flip=True, min_hold_s=60.0)
    now = datetime.now(timezone.utc)
    broker.on_book(make_book(now))
    assert broker.market_order(Side.BUY, 0.1, 3.0, 5.0).ok
    engine._opened_at = None  # simulates a restart with a live position
    engine.strategy.score = -0.9  # a hard flip against the BUY

    engine._on_book(make_book(now + timedelta(seconds=5)))
    assert len(broker.open_positions()) == 1  # still inside min_hold


def test_spread_gate_uses_the_execution_venue(tmp_path):
    """Paper fills at the book touch, so a wide book must block entry."""
    engine, broker = make_engine(tmp_path, max_spread_ticks=2.0, entry_score=0.0, min_book_events=0)
    now = datetime.now(timezone.utc)
    book = BookSnapshot.build(
        "XAUUSD",
        now,
        [BookLevel(3499.00, 50.0)] * 5,
        [BookLevel(3501.00, 50.0)] * 5,  # $2.00 wide = 200 ticks
    )
    broker.on_book(book)
    allowed, reason = engine.risk.can_open(
        now=now, equity=10_000, spread_ticks=broker.execution_spread_ticks(0.01), open_positions=0
    )
    assert not allowed and "spread" in reason


def test_broker_spec_replaces_config_sizing(tmp_path):
    cfg = Config.load("config.gold-perp.toml")
    # Keep the detail log in tmp_path: an Engine also opens the trade log, and a
    # test must never migrate or append to the live logs/ file.
    cfg = replace(cfg, logging=replace(cfg.logging, trade_log=str(tmp_path / "trades.csv")))
    broker = PaperBroker(cfg.symbol, starting_equity=10_000.0)
    engine = Engine(cfg, DummyFeed(), broker, journal=Journal(tmp_path / "unused.csv"))
    before = engine.risk.value_per_price_unit
    assert before == pytest.approx(100.0)

    # Simulate the terminal reporting a different contract (e.g. a cent account).
    engine.broker.spec = replace(cfg.symbol, tick_value=0.1)
    engine._sync_instrument()
    assert engine.risk.value_per_price_unit == pytest.approx(10.0)
    assert engine.risk.min_lot == cfg.symbol.min_lot


def test_strategy_veto_is_journalled_once_per_gate(tmp_path):
    """A strategy filter that never fires must be indistinguishable from working,
    so every veto transition has to land in the journal and the event feed."""
    engine, _broker = make_engine(tmp_path, entry_score=1.1, min_book_events=0)
    now = datetime.now(timezone.utc)

    engine._on_book(make_book(now))
    engine._on_book(make_book(now + timedelta(seconds=1)))  # same gate: no duplicate

    events = engine.state.snapshot()["events"]
    skips = [ev for ev in events if ev["kind"] == "SKIP" and "score" in ev["detail"]]
    assert len(skips) == 1

    journal = (tmp_path / "trades.csv").read_text()
    assert journal.count("strategy: score") == 1
