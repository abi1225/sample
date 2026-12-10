"""The profit trail: a run is protected instead of given back to the stop.

A 1.5σ target is one and a half risk units away. Brackets alone let a trade that
reached +1.4R come all the way back to -1R, which is precisely the loss that
undoes several wins, and the reason the old build tried to cut trades early. The
fix is not a faster exit: it is a floor that follows the trade once it has paid,
so the loser path is unchanged (the stop) and the winner path stops leaking.
"""

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from bot.config import Config, ConfigError
from bot.engine import Engine
from bot.execution.paper import PaperBroker
from bot.journal import Journal
from bot.models import BookLevel, BookSnapshot, Side, Signal
from bot.state import LiveState
from bot.tradelog import read_rows

TICK = 0.01
STEP = 300  # ms
#: One risk unit in this test: the stop is $1.00 away, so 1R = 0.1 lots x 100 x 1.0 = $10.
RISK = 1.0


class DummyFeed:
    def stream(self):
        return iter(())

    def close(self) -> None:
        return None


def make_book(ts: datetime, mid: float) -> BookSnapshot:
    """Bid = mid - 0.05, ask = mid + 0.05: a long fills at the ask + 1 tick."""
    return BookSnapshot.build(
        "XAUUSD",
        ts,
        [BookLevel(mid - 0.05, 5.0), BookLevel(mid - 0.10, 5.0)],
        [BookLevel(mid + 0.05, 5.0), BookLevel(mid + 0.10, 5.0)],
    )


def make_engine(tmp_path, **signal_overrides):
    cfg = Config.load("config.replay.toml")
    overrides = {
        "exit_on_flip": False,
        "max_hold_s": 0.0,
        "min_hold_s": 0.0,
        "trail_start_r": 0.75,
        "trail_r": 0.6,
    }
    overrides.update(signal_overrides)
    cfg = replace(cfg, signal=replace(cfg.signal, **overrides))
    # One trade per test: a close's cooldown keeps the forced signal from re-entering
    # so an assertion about the closed trade is about that trade.
    cfg = replace(
        cfg,
        risk=replace(cfg.risk, cooldown_after_trade_s=3600.0),
        logging=replace(cfg.logging, trade_log=str(tmp_path / "trades.csv")),
    )
    broker = PaperBroker(cfg.symbol, starting_equity=10_000.0)
    engine = Engine(
        cfg,
        DummyFeed(),
        broker,
        journal=Journal(tmp_path / "trades.csv"),
        state=LiveState(),
    )
    return engine, broker


def enter(engine, broker, now: datetime, side: Side = Side.BUY, sl: float = RISK, tp: float = 1.5):
    book = make_book(now, 3500.00)
    signal = Signal(
        ts=now,
        side=side,
        score=0.9 if side is Side.BUY else -0.9,
        mid=book.mid,
        spread=book.spread,
        sl_distance=sl,
        tp_distance=tp,
        reason="test",
    )
    engine.strategy.on_book = lambda snap: signal  # type: ignore[method-assign]
    engine._on_book(book)


def walk(engine, start: datetime, mid_from: float, mid_to: float, books: int = 20) -> None:
    for i in range(books):
        mid = mid_from + (mid_to - mid_from) * i / (books - 1)
        engine._on_book(make_book(start + timedelta(milliseconds=STEP * i), mid))


def closed(engine) -> dict:
    """The one round trip the engine wrote to its detail log."""
    rows = read_rows(engine.details.path)
    assert len(rows) == 1
    return rows[0]


# -- the floor -------------------------------------------------------------------
def test_a_run_that_turns_back_closes_near_the_floor_not_the_stop(tmp_path):
    """+0.9R then back: it exits around breakeven instead of handing it all back."""
    engine, broker = make_engine(tmp_path)
    now = datetime.now(timezone.utc)
    enter(engine, broker, now)  # long at 3500.06, stop 3500.06 - 1.00
    assert broker.open_positions()

    walk(engine, now + timedelta(seconds=1), 3500.00, 3501.00, books=20)
    position = broker.open_positions()[0]
    assert position.profit > 0

    walk(engine, now + timedelta(seconds=20), 3501.00, 3499.90, books=40)

    assert broker.open_positions() == []
    trade = closed(engine)
    assert trade["exit_reason"] == "trail"
    # The floor was 3500.95 - 0.6 = 3500.35, above the entry and far above the stop.
    assert trade["exit_price"] > 3500.20
    assert trade["pnl"] > 0


def test_a_bigger_run_locks_a_profit_in(tmp_path):
    """+1.4R then a pullback: the trade closes green, not at the stop."""
    engine, broker = make_engine(tmp_path)
    now = datetime.now(timezone.utc)
    enter(engine, broker, now)

    walk(engine, now + timedelta(seconds=1), 3500.00, 3501.50, books=30)
    walk(engine, now + timedelta(seconds=30), 3501.50, 3500.75, books=30)

    assert broker.open_positions() == []
    trade = closed(engine)
    assert trade["exit_reason"] == "trail"
    # 1.45R of run less the 0.75R trail: the floor sits above the entry.
    assert trade["pnl"] > 0


def test_profit_below_the_trail_start_is_left_alone(tmp_path):
    """+0.4R is not enough to arm the floor: the stop and target still decide."""
    engine, broker = make_engine(tmp_path)
    now = datetime.now(timezone.utc)
    enter(engine, broker, now)

    walk(engine, now + timedelta(seconds=1), 3500.00, 3500.50, books=20)
    walk(engine, now + timedelta(seconds=20), 3500.50, 3500.00, books=20)

    assert broker.open_positions()
    assert not any("trail" in text for text in flat_events(engine))


def test_the_trail_can_be_switched_off(tmp_path):
    """0 start = the brackets only: the run is given back to the stop."""
    engine, broker = make_engine(tmp_path, trail_start_r=0.0)
    now = datetime.now(timezone.utc)
    enter(engine, broker, now)

    walk(engine, now + timedelta(seconds=1), 3500.00, 3501.40, books=30)
    walk(engine, now + timedelta(seconds=30), 3501.40, 3500.00, books=30)

    assert broker.open_positions()


def test_the_trail_works_on_a_short(tmp_path):
    """A short's floor follows the price down: best ask, minus the trail."""
    engine, broker = make_engine(tmp_path)
    now = datetime.now(timezone.utc)
    enter(engine, broker, now, side=Side.SELL)  # short at 3499.94, stop 3500.94

    walk(engine, now + timedelta(seconds=1), 3500.00, 3499.00, books=20)
    assert broker.open_positions()[0].profit > 0

    walk(engine, now + timedelta(seconds=20), 3499.00, 3500.10, books=40)

    assert broker.open_positions() == []
    trade = closed(engine)
    assert trade["exit_reason"] == "trail"
    assert trade["exit_price"] < 3499.80
    assert trade["pnl"] > 0


def flat_events(engine) -> list[str]:
    return [e["text"] for e in engine.state.snapshot()["events"] if e["kind"] == "FLAT"]


# -- configuration ---------------------------------------------------------------
def test_trail_settings_default_on_and_are_validated():
    cfg = Config.load("config.gold-perp.toml")
    assert cfg.signal.trail_start_r > 0
    assert 0 < cfg.signal.trail_r <= cfg.signal.trail_start_r
    for name in ("trail_start_r", "trail_r", "exit_min_loss_r"):
        with pytest.raises(ConfigError, match=name):
            Config.from_dict({"signal": {name: -0.1}})
