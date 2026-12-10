"""The trend gate is the only regime filter, so it gets the harshest tests.

The tapes here are random walks with quantised ticks - what the live microprice
actually looks like - not clean ramps. Three filters have to hold:

1. the 60s regression slope must beat its own noise,
2. the short window must not contradict it,
3. taker flow (CVD) must not run against the entry.

No entry may ever contradict the measured trend, and a driftless tape must read
as ``flat`` instead of inventing a direction.
"""

from __future__ import annotations

import random
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from bot.config import Config, SignalConfig
from bot.engine import Engine
from bot.execution.paper import PaperBroker
from bot.journal import Journal
from bot.models import BookLevel, BookSnapshot, Side, TradeFlow
from bot.state import LiveState
from bot.strategy.imbalance import ImbalanceStrategy, _SPAN_COVERAGE

START = datetime(2026, 3, 3, 12, 0, tzinfo=timezone.utc)
TICK = 0.01
STEP_S = 0.3
SPREAD = 10  # the live XAUUSDT perp sits at ~10 ticks


def book(step: int, mid: float, bid_size: float = 100.0, ask_size: float = 5.0,
         spread_ticks: int = SPREAD, flow: TradeFlow | None = None) -> BookSnapshot:
    ts = START + timedelta(seconds=STEP_S * step)
    bids = [BookLevel(mid - i * TICK, bid_size) for i in range(1, 6)]
    asks = [BookLevel(mid + (i + spread_ticks - 1) * TICK, ask_size) for i in range(1, 6)]
    snap = BookSnapshot.build("XAUUSD", ts, bids, asks)
    return replace(snap, flow=flow) if flow is not None else snap


def substitute_ts(snap: BookSnapshot, seconds: float) -> BookSnapshot:
    """Re-stamp a snapshot, for tapes with irregular (live-like) spacing."""
    return replace(snap, ts=START + timedelta(seconds=seconds))


def gate(**over) -> ImbalanceStrategy:
    base = dict(
        min_book_events=0,
        entry_score=0.2,
        cooldown_s=0.0,
        vol_sample_s=0.1,
        vol_min_buckets=3,
        vol_horizon_s=1.0,
        # The target has to cover the 10-tick spread's stop floor, or the risk veto
        # answers before the gate this test is about ever runs.
        tp_sigma_mult=200.0,
        tp_cost_mult=0.0,
        cost_extra_ticks=0.0,
        require_trend_alignment=True,
        trend_lookback_s=9.0,
        trend_fast_s=3.0,
        max_spread_ticks=35.0,
    )
    base.update(over)
    return ImbalanceStrategy(SignalConfig(**base), tick_size=TICK)


def walk(seed: int, steps: int, drift_ticks: float = 0.0) -> list[float]:
    """Quantised random walk: ``drift_ticks`` per book, plus a +/-1 tick shock."""
    rng = random.Random(seed)
    price, out = 4000.0, []
    for _ in range(steps):
        price += TICK * (drift_ticks + rng.choice((-1.0, 0.0, 1.0)))
        out.append(round(price / TICK) * TICK)
    return out


# -- filter 1: the slope must beat its own noise ---------------------------------


def test_slope_filter_refuses_a_driftless_tape():
    """A random walk has no trend, so the gate must mostly say flat and stay out.

    The old residual standard error inflated the t-stat by ~sqrt(n) on a random
    walk: this same tape read 'up' or 'down' 86% of the time and fired on almost
    every book. A flat share above 0.7 is the regression this guards.
    """
    strat = gate()
    path = walk(seed=11, steps=600)
    states: dict[str, int] = {}
    signals = 0
    for i, mid in enumerate(path):
        signal = strat.on_book(book(i, mid))
        state = strat.regime_status["state"]
        states[state] = states.get(state, 0) + 1
        signals += signal is not None
    assert states.get("flat", 0) / len(path) > 0.7
    assert signals < 0.1 * len(path)
    assert strat.blocked_code == "trend"
    assert "no 9s slope above noise" in strat.blocked_reason


# -- filter 1: the long window must actually cover the lookback ----------------


def test_jittered_live_polling_still_leaves_warmup():
    """Live polling never spans the whole lookback, so the gate must allow slack.

    ``_trim`` drops samples older than the cutoff, so the oldest surviving book
    is up to one poll interval inside the window. Requiring the full span meant
    the regime read ``warmup`` forever on the live feed (only test tapes whose
    timestamps landed exactly on the cutoff ever passed) - which is exactly what
    the dashboard showed while no trade was ever taken.
    """
    rng = random.Random(11)
    strat = gate(trend_lookback_s=60.0, trend_fast_s=15.0)
    t = 0.0
    first_measured: float | None = None
    for i in range(300):  # ~100s at a jittered 300ms poll
        t += 0.30 + rng.uniform(-0.02, 0.08)
        snap = substitute_ts(book(0, 4000.0 + TICK * i), t)
        strat.on_book(snap)
        if first_measured is None and strat.regime_status["state"] != "warmup":
            first_measured = t
    assert first_measured is not None, "regime never left warmup on a jittered feed"
    assert first_measured <= 60.0 * _SPAN_COVERAGE + 1.0
    assert strat.regime_status["state"] == "up"


def test_slope_filter_still_takes_a_real_trend():
    strat = gate()
    signals = [strat.on_book(book(i, 4000.0 + TICK * i)) for i in range(200)]
    assert all(s is not None for s in signals[40:])
    assert signals[-1].side is Side.BUY
    assert strat.regime_status["state"] == "up"


def test_a_stale_sample_after_a_feed_gap_cannot_fake_a_trend():
    """A 3 minute outage used to leave an old point with huge leverage."""
    strat = gate(trend_lookback_s=9.0)
    for i in range(120):
        strat.on_book(book(i, 4000.0))
    assert strat.regime_status["state"] == "flat"

    # The feed dies for 200s, then comes back 40 ticks lower.
    gap_start = 120 * STEP_S
    for j in range(45):
        step_ts = gap_start + 200 + j * STEP_S
        snap = book(0, 3999.60 - TICK * j)
        snap = replace(snap, ts=START + timedelta(seconds=step_ts))
        strat.on_book(snap)
        if j * STEP_S < 9.0 * _SPAN_COVERAGE:
            # The old rule kept two pre-gap points alive, so 12 new samples were
            # enough to 'cover' a 9s lookback and call the 3s drop a trend.
            assert strat.regime_status["state"] == "warmup", f"book {j} cheekily trending"
    assert strat.regime_status["state"] == "down"
    assert strat.regime_status["move_ticks"] < 0


# -- filter 2: the short window can veto ----------------------------------------


def test_fast_window_vetoes_a_trend_that_just_rolled_over():
    """A 30s rise that has turned down in the last 3s must not be bought."""
    strat = gate(trend_lookback_s=30.0, trend_fast_s=3.0)
    blocked = None
    for i in range(430):
        # Steady rise, then a 3s/step-slide over the final ten books.
        mid = 4000.0 + TICK * (i if i <= 393 else 393 - 3 * (i - 393))
        strat.on_book(book(i, mid))
        if strat.blocked_code == "trend" and "but down over" in (strat.blocked_reason or ""):
            blocked = strat.blocked_reason
    assert blocked == "up over 30s but down over 3s"


def test_fast_window_is_not_confused_by_a_fresh_start():
    """Too few samples: the fast window abstains instead of vetoing."""
    strat = gate()
    strat.on_book(book(0, 4000.0))
    assert strat.regime_status["fast_state"] in ("off", "flat")


# -- filter 3: taker flow (CVD) must agree --------------------------------------


def test_flow_filter_blocks_an_up_trend_with_net_selling():
    strat = gate()
    selling = TradeFlow(buy_volume=1.0, sell_volume=9.0, trades=10)
    signals = 0
    for i in range(400):
        if strat.on_book(book(i, 4000.0 + TICK * i, flow=selling)) is not None:
            signals += 1
    assert signals == 0
    assert strat.blocked_code == "flow"
    assert "taker flow" in strat.blocked_reason
    assert strat.regime_status["state"] == "up"


def test_flow_filter_passes_when_the_tape_is_bought():
    strat = gate()
    buying = TradeFlow(buy_volume=9.0, sell_volume=1.0, trades=10)
    signal = None
    for i in range(400):
        signal = strat.on_book(book(i, 4000.0 + TICK * i, flow=buying)) or signal
    assert signal is not None and signal.side is Side.BUY
    assert "flow=+" in signal.reason


def test_a_feed_without_trades_skips_only_the_flow_check():
    """No prints is not the same as opposing prints: the other two still run."""
    strat = gate()
    signal = None
    for i in range(400):
        signal = strat.on_book(book(i, 4000.0 + TICK * i)) or signal
    assert signal is not None and signal.side is Side.BUY
    assert strat.regime_status["flow_bias"] is None


def test_all_three_filters_fire_and_are_told_apart():
    """Each veto must be identifiable from the journal, not just 'no signal'."""
    flat = gate()
    for i, mid in enumerate(walk(seed=11, steps=600)):
        flat.on_book(book(i, mid))
    assert flat.blocked_code == "trend"
    assert "flat" in flat.blocked_reason and "no 9s slope above noise" in flat.blocked_reason

    rolled = gate(trend_lookback_s=30.0, trend_fast_s=3.0)
    seen = None
    for i in range(430):
        mid = 4000.0 + TICK * (i if i <= 393 else 393 - 3 * (i - 393))
        rolled.on_book(book(i, mid))
        if rolled.blocked_code == "trend" and "but down over" in (rolled.blocked_reason or ""):
            seen = rolled.blocked_reason
    assert seen == "up over 30s but down over 3s"

    flow = gate()
    for i in range(400):
        flow.on_book(book(i, 4000.0 + TICK * i, flow=TradeFlow(1.0, 9.0, 10)))
    assert flow.blocked_code == "flow"
    assert "taker flow" in flow.blocked_reason

    # Three distinct messages, so a skip in the journal says which filter bit.
    assert len({flat.blocked_reason, seen, flow.blocked_reason}) == 3


# -- nothing may slip past all three --------------------------------------------


def test_no_signal_ever_contradicts_the_measured_trend():
    for seed in range(4):
        strat = gate()
        for i, mid in enumerate(walk(seed=seed, steps=800, drift_ticks=0.25)):
            signal = strat.on_book(book(i, mid))
            if signal is None:
                continue
            state = strat.regime_status["state"]
            want = "up" if signal.side is Side.BUY else "down"
            assert state == want, f"seed {seed} book {i}: {signal.side} into a {state} tape"
            if strat.regime_status["flow_bias"] is not None:
                assert strat.regime_status["flow_bias"] * signal.side.sign >= -0.10


def test_a_score_of_zero_never_trades():
    """entry_score 0.0 used to fall through and sell a perfectly balanced book."""
    strat = gate(require_trend_alignment=False, entry_score=0.0)
    for i in range(80):
        strat.on_book(book(i, 4000.0 + TICK * (i % 7), bid_size=10.0, ask_size=10.0))
    assert strat.score == 0.0
    assert strat.blocked_code == "score"
    assert "no direction" in strat.blocked_reason


# -- the engine must not have a second way in -----------------------------------


class DummyFeed:
    def stream(self):
        return iter(())

    def close(self) -> None:
        return None


def make_engine(tmp_path, journal="gate.csv"):
    cfg = Config.load("config.replay.toml")
    cfg = replace(
        cfg,
        signal=replace(
            cfg.signal,
            require_trend_alignment=True,
            min_book_events=0,
            entry_score=0.2,
            cooldown_s=0.0,
            trend_lookback_s=9.0,
            trend_fast_s=3.0,
            # A real distance, not one tick: the test is about the gate, and a
            # stop inside the 10-tick spread would stop out before it could fail.
            # The target is far enough out to leave that stop inside it.
            sl_spread_mult=2.0,
            tp_sigma_mult=200.0,
            tp_cost_mult=0.0,
            max_hold_s=0.0,
            exit_on_flip=False,
        ),
        risk=replace(
            cfg.risk,
            max_daily_trades=0,
            max_open_positions=1,
            cooldown_after_loss_s=0.0,
            trade_days="",
            session_start_utc=None,
            session_end_utc=None,
        ),
    )
    broker = PaperBroker(cfg.symbol, starting_equity=10_000.0)
    engine = Engine(
        cfg,
        DummyFeed(),
        broker,
        journal=Journal(tmp_path / journal),
        state=LiveState(),
    )
    return engine, broker


def test_engine_never_opens_a_counter_trend_position(tmp_path):
    """Bid-heavy book pulling BUY every book, into a falling mid: nothing opens."""
    engine, broker = make_engine(tmp_path)
    for i in range(250):
        engine._on_book(book(i, 4000.0 - TICK * i))
    assert broker.open_positions() == []
    assert engine._orders == 0
    assert not [e for e in engine.state.snapshot()["events"] if e["kind"] == "OPEN"]
    skips = [e for e in engine.state.snapshot()["events"] if e["kind"] == "SKIP"]
    # The warmup block and the measured veto must both land in the log.
    assert len(skips) >= 2
    assert "against a buy" in skips[0]["text"]  # newest event first


def test_engine_does_open_when_the_trend_agrees(tmp_path):
    engine, broker = make_engine(tmp_path, journal="trend.csv")
    for i in range(250):
        engine._on_book(book(i, 4000.0 + TICK * i))
    positions = broker.open_positions()
    assert positions, "a bid-heavy book in a rising trend must be allowed through"
    assert positions[0].side is Side.BUY
