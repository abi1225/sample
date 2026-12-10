"""``signal.use_sl`` / ``signal.use_tp``: a disabled bracket is never placed.

The point of the switch is to exit on a book flip instead of waiting for a stop
that keeps getting hit, so a disabled level must not be sent to the broker, not
be filled by the paper broker, and must not leave the position without any exit
path at all.
"""

from __future__ import annotations

import tomllib
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from bot.config import Config, ConfigError, SignalConfig
from bot.engine import Engine
from bot.execution.mt5_broker import MT5Broker
from bot.execution.paper import PaperBroker
from bot.journal import Journal
from bot.models import BookLevel, BookSnapshot, Side, Signal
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


def raw_config(path: str = "config.replay.toml") -> dict:
    with open(path, "rb") as handle:
        return tomllib.load(handle)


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


def enter(engine, broker, book: BookSnapshot) -> None:
    """Feed one book through the engine with a forced BUY signal."""
    signal = Signal(
        ts=book.ts,
        side=Side.BUY,
        score=0.9,
        mid=book.mid,
        spread=book.spread,
        sl_distance=3.0,
        tp_distance=5.0,
        reason="test",
    )
    engine.strategy.on_book = lambda snap: signal  # type: ignore[method-assign]
    broker.on_book(book)
    engine._on_book(book)


# -- configuration ----------------------------------------------------------------
def test_brackets_default_on_and_the_live_config_runs_without_a_stop():
    """Defaults keep both brackets; gold-perp ships with the stop switched off.

    A 1.0σ stop landed inside gold's chop, so even a sell in a downtrend was taken
    out by a bounce. The live file therefore sends no broker stop for now. The stop
    distance still sets the risk unit: it sizes the lot, and every early exit and the
    trail measure their threshold in it. With nothing on the broker the engine-side
    max loss backstop has to be wider than the removed stop, or the change is only
    cosmetic, and a time stop is needed too. The book flip stays on as the safety
    net, but it is deliberately harder to hit than the entry and only acts on a trade
    that is already deep, so it cannot scratch a normal pullback. The decay exit is
    on, but it is gated by the same depth bar as the flip: at the fill it closes
    nothing.
    """
    assert SignalConfig().use_sl is True
    assert SignalConfig().use_tp is True
    cfg = Config.load("config.gold-perp.toml")
    assert cfg.signal.use_tp is True
    assert cfg.signal.use_sl is False
    # No broker stop: an engine-side brake wider than the removed stop, and a time stop.
    assert cfg.signal.max_loss_r > 1.0
    assert cfg.signal.max_hold_s > 0
    assert cfg.signal.tp_sigma_mult > cfg.signal.sl_sigma_mult
    # The flip is the no-stop safety net, not an order-flow scratch: it asks for a
    # stronger score than an entry does and for a trade that is most of the way to
    # its stop, and a five-second microprice wobble is not an exit at all.
    assert cfg.signal.exit_on_flip is True
    assert cfg.signal.exit_score > cfg.signal.entry_score
    assert 0.5 <= cfg.signal.exit_min_loss_r < 1.0
    assert cfg.signal.exit_min_loss_r > 0
    # The run is protected instead: a trade that ran cannot close red.
    assert cfg.signal.trail_start_r > 0
    assert 0 < cfg.signal.trail_r <= cfg.signal.trail_start_r
    # The entry bar has to stay below the exit bar, or a fresh entry would be a
    # strong enough signal to close the trade it just opened.
    assert cfg.signal.entry_score < cfg.signal.exit_score


def test_brackets_can_be_switched_off():
    raw = raw_config()
    raw["signal"].update({"use_sl": False, "use_tp": False})
    cfg = Config.from_dict(raw)
    assert cfg.signal.use_sl is False
    assert cfg.signal.use_tp is False


def test_stop_off_without_any_other_exit_is_rejected():
    """No stop, no flip exit and no time stop: the position could never close."""
    raw = raw_config()
    raw["signal"].update({"use_sl": False, "exit_on_flip": False, "max_hold_s": 0.0})
    with pytest.raises(ConfigError, match="leaves no exit"):
        Config.from_dict(raw)


def test_stop_off_is_allowed_with_a_flip_exit():
    raw = raw_config()
    raw["signal"].update({"use_sl": False, "exit_on_flip": True})
    assert Config.from_dict(raw).signal.use_sl is False


# -- engine sends no level ---------------------------------------------------------
def test_engine_sends_no_bracket_when_both_are_off(tmp_path):
    engine, broker = make_engine(tmp_path, use_sl=False, use_tp=False)
    enter(engine, broker, make_book(datetime.now(timezone.utc)))

    position = broker.open_positions()[0]
    assert position.sl == 0.0
    assert position.tp == 0.0
    # The stop distance is still the risk unit the lot ladder was sized on.
    assert engine._entry["sl_distance"] == pytest.approx(3.0)
    assert engine._entry["risk_amount"] > 0


def test_engine_sends_the_stop_but_no_target(tmp_path):
    engine, broker = make_engine(tmp_path, use_sl=True, use_tp=False)
    enter(engine, broker, make_book(datetime.now(timezone.utc)))

    position = broker.open_positions()[0]
    assert position.sl > 0
    assert position.tp == 0.0


def test_mt5_bracket_prices_keep_zero_for_a_disabled_level():
    cfg = Config.load("config.gold-perp.toml")
    broker = MT5Broker.__new__(MT5Broker)  # bracket_prices only needs the spec
    broker.spec = cfg.symbol

    assert broker.bracket_prices(3500.0, Side.BUY, 0.0, 0.0) == (0.0, 0.0)
    assert broker.bracket_prices(3500.0, Side.SELL, 0.0, 0.0) == (0.0, 0.0)
    sl, tp = broker.bracket_prices(3500.0, Side.BUY, 3.0, 0.0)
    assert sl == pytest.approx(3497.0) and tp == 0.0


# -- the paper broker obeys the disabled level -------------------------------------
def test_paper_position_survives_a_move_that_would_have_stopped_it(tmp_path):
    _engine, broker = make_engine(tmp_path, use_sl=False, use_tp=False)
    now = datetime.now(timezone.utc)
    broker.on_book(make_book(now))
    assert broker.market_order(Side.BUY, 0.1, 0.0, 0.0).ok

    broker.on_book(make_book(now, mid=3480.0))  # $20 against: any stop would be gone

    assert len(broker.open_positions()) == 1


def test_paper_stop_still_fires_when_the_target_is_off(tmp_path):
    cfg = Config.load("config.replay.toml")
    broker = PaperBroker(cfg.symbol, starting_equity=10_000.0)
    now = datetime.now(timezone.utc)
    broker.on_book(make_book(now))
    # fills at 3500.05 + 0.01 slippage; a $3 stop sits at 3497.06
    assert broker.market_order(Side.BUY, 0.1, 3.0, 0.0).ok

    broker.on_book(make_book(now, mid=3496.0))

    assert broker.open_positions() == []
    closed = broker.collect_closed()
    assert closed and closed[0].reason == "stop_loss"


def test_a_flip_does_not_close_a_winner(tmp_path):
    """The flip ends a trade that has not paid; a winner is left to its target."""
    engine, broker = make_engine(
        tmp_path, use_sl=False, use_tp=False, exit_on_flip=True, min_hold_s=0.0
    )
    now = datetime.now(timezone.utc)
    enter(engine, broker, make_book(now))  # filled near 3500.05
    engine.strategy.score = -0.9  # the book turned, but the position is up $2

    engine._maybe_flatten(make_book(now, mid=3502.0), broker.open_positions())
    assert len(broker.open_positions()) == 1

    engine._maybe_flatten(make_book(now, mid=3498.0), broker.open_positions())
    assert broker.open_positions() == []
    assert engine._exit_reason == "imbalance_flip"


def test_a_flip_does_not_close_a_pullback_but_does_close_a_deep_trade(tmp_path):
    """The live flip settings: a hard turn on a $0.40 pullback is not an exit.

    That pullback is ~0.13R of the 3.00 stop the trade was sized on, and it is the
    shape that used to end every trade at -$0.30. Three quarters of a risk unit
    down with the same hard turn against it is the wrong trade the flip exists for.
    """
    engine, broker = make_engine(
        tmp_path,
        use_sl=False,
        use_tp=False,
        exit_on_flip=True,
        exit_score=0.55,
        exit_min_loss_r=0.75,
        min_hold_s=0.0,
    )
    now = datetime.now(timezone.utc)
    enter(engine, broker, make_book(now))  # filled near 3500.05
    engine.strategy.score = -0.9

    engine._maybe_flatten(make_book(now, mid=3499.65), broker.open_positions())
    assert len(broker.open_positions()) == 1
    assert engine._exit_reason is None

    engine._maybe_flatten(make_book(now, mid=3497.60), broker.open_positions())
    assert broker.open_positions() == []
    assert engine._exit_reason == "imbalance_flip"


def test_a_deep_trade_is_not_closed_by_a_weak_flip(tmp_path):
    """Depth alone is not a reason to exit: the book has to have actually turned."""
    engine, broker = make_engine(
        tmp_path,
        use_sl=False,
        use_tp=False,
        exit_on_flip=True,
        exit_score=0.55,
        exit_min_loss_r=0.75,
        min_hold_s=0.0,
    )
    now = datetime.now(timezone.utc)
    enter(engine, broker, make_book(now))
    engine.strategy.score = -0.40  # above an entry's bar, below the flip's

    engine._maybe_flatten(make_book(now, mid=3497.60), broker.open_positions())
    assert len(broker.open_positions()) == 1


def test_flip_exit_closes_the_position_without_brackets(tmp_path):
    engine, broker = make_engine(
        tmp_path, use_sl=False, use_tp=False, exit_on_flip=True, min_hold_s=0.0
    )
    now = datetime.now(timezone.utc)
    enter(engine, broker, make_book(now))
    assert len(broker.open_positions()) == 1

    engine.strategy.score = -0.9  # the book turned against the long
    engine._maybe_flatten(make_book(now, mid=3498.0), broker.open_positions())

    assert broker.open_positions() == []
    assert engine._exit_reason == "imbalance_flip"
