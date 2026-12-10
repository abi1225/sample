from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from bot.config import SignalConfig
from bot.models import BookLevel, BookSnapshot, Side, TradeFlow
from bot.strategy.imbalance import ImbalanceStrategy

START = datetime(2026, 3, 3, 12, 0, tzinfo=timezone.utc)


def snap(step: int, mid: float, bid_size: float = 100.0, ask_size: float = 5.0, spread_ticks: int = 1, ts=None):
    moment = ts or START + timedelta(milliseconds=100 * step)
    tick = 0.01
    bids = [BookLevel(mid - i * tick, bid_size) for i in range(1, 6)]
    asks = [BookLevel(mid + (i + spread_ticks - 1) * tick, ask_size) for i in range(1, 6)]
    return BookSnapshot.build("XAUUSD", moment, bids, asks)


def strategy(**overrides):
    base = {
        "min_book_events": 5,
        "entry_score": 0.2,
        "cooldown_s": 0.0,
                "vol_sample_s": 0.1,
        "vol_min_buckets": 3,
        "vol_horizon_s": 1.0,
        "tp_sigma_mult": 10.0,  # a target the 2-spread stop has to fit inside
        "tp_cost_mult": 0.0,
        "cost_extra_ticks": 0.0,
        # One sample per book: σ answers from the third snapshot instead of
        # demanding a minute of tape.
    }
    base.update(overrides)
    return ImbalanceStrategy(SignalConfig(**base), tick_size=0.01)


def feed_buy_pressure(strat: ImbalanceStrategy, steps: int = 12):
    signal = None
    for i in range(steps):
        signal = strat.on_book(snap(i, 4000.00 + 0.01 * i)) or signal
    return signal


def test_bid_heavy_book_produces_buy_signal():
    strat = strategy()
    signal = feed_buy_pressure(strat)
    assert signal is not None
    assert signal.side is Side.BUY
    assert signal.score > 0
    assert signal.sl_distance > 0
    # The target is the move being caught; the stop is the tighter of the pair.
    assert signal.tp_distance > 0 and signal.tp_distance > signal.sl_distance
    assert "imb=" in signal.reason


def test_ask_heavy_book_produces_sell_signal():
    strat = strategy()
    signal = None
    for i in range(12):
        signal = strat.on_book(snap(i, 4000.00 - 0.01 * i, bid_size=5.0, ask_size=100.0)) or signal
    assert signal is not None
    assert signal.side is Side.SELL
    assert signal.score < 0


def test_no_signal_before_enough_book_events():
    strat = strategy(min_book_events=50)
    assert feed_buy_pressure(strat, steps=10) is None


def test_wide_spread_blocks_signals():
    strat = strategy(max_spread_ticks=5)
    signal = None
    for i in range(12):
        signal = strat.on_book(snap(i, 4000.00 + 0.01 * i, spread_ticks=20)) or signal
    assert signal is None


def test_flat_book_scores_near_zero():
    strat = strategy(entry_score=0.99)
    for i in range(20):
        strat.on_book(snap(i, 4000.00 + 0.01 * i, bid_size=10.0, ask_size=10.0))
    assert abs(strat.score) < 0.2


def test_signal_cooldown_suppresses_repeats():
    strat = strategy(cooldown_s=60.0, min_book_events=5)
    assert feed_buy_pressure(strat, steps=12) is not None
    assert strat.on_book(snap(12, 4000.12)) is None


def test_invalid_snapshot_is_ignored():
    strat = strategy()
    assert strat.on_book(BookSnapshot.build("XAUUSD", START, [], [])) is None


def trend_strategy(**overrides):
    base = {
        "min_book_events": 5,
        "entry_score": 0.2,
        "cooldown_s": 0.0,
        "vol_sample_s": 0.1,
        "vol_min_buckets": 3,
        "vol_horizon_s": 1.0,
        "tp_sigma_mult": 10.0,  # a target the 2-spread stop has to fit inside
        "tp_cost_mult": 0.0,
        "cost_extra_ticks": 0.0,
        "require_trend_alignment": True,
        "trend_lookback_s": 5.0,
    }
    base.update(overrides)
    return ImbalanceStrategy(SignalConfig(**base), tick_size=0.01)


def test_trend_alignment_blocks_selling_into_a_rising_mid():
    """Ask-heavy book in an uptrend: the counter-trend entry that keeps stopping out."""
    strat = trend_strategy()
    signals = [
        strat.on_book(snap(i, 4000.00 + 0.01 * i, bid_size=5.0, ask_size=100.0))
        for i in range(80)
    ]
    assert all(s is None for s in signals)


def test_trend_alignment_needs_the_lookback_before_it_will_trade():
    """A fresh start has no 60s trend to agree with: wait, don't assume it."""
    strat = trend_strategy(trend_lookback_s=5.0)
    assert strat.on_book(snap(0, 4000.00)) is None
    for i in range(1, 40):  # 4s: shorter than the lookback
        assert strat.on_book(snap(i, 4000.00 + 0.01 * i)) is None
    assert strat.trend_delta == 0.0


def test_trend_alignment_still_takes_with_trend_entries():
    strat = trend_strategy()
    signal = None
    for i in range(80):
        signal = strat.on_book(snap(i, 4000.00 + 0.01 * i)) or signal
    assert signal is not None
    assert signal.side is Side.BUY


def test_regime_status_reports_the_trend_gate():
    """The dashboard's regime badge mirrors the trend alignment gate."""
    assert strategy().regime_status["state"] == "off"

    warming = trend_strategy()
    warming.on_book(snap(0, 4000.00))
    assert warming.regime_status["state"] == "warmup"

    trending = trend_strategy()
    for i in range(80):
        trending.on_book(snap(i, 4000.00 + 0.01 * i))
    status = trending.regime_status
    assert status["state"] == "up"
    assert status["lookback_s"] == 5.0
    assert status["move_ticks"] > 0

    falling = trend_strategy()
    for i in range(80):
        falling.on_book(snap(i, 4000.00 - 0.01 * i))
    assert falling.regime_status["state"] == "down"
    assert falling.regime_status["move_ticks"] < 0

    flat = trend_strategy()
    for i in range(80):
        flat.on_book(snap(i, 4000.00))
    assert flat.regime_status["state"] == "flat"
    assert flat.regime_status["move_ticks"] == 0


def test_noisy_mid_is_flat_not_a_trend():
    """The old gate compared two single points, so alternating ticks looked like a trend."""
    strat = trend_strategy()
    for i in range(120):
        strat.on_book(snap(i, 4000.00 + (0.05 if i % 2 else 0.0)))
    status = strat.regime_status
    assert status["state"] == "flat"
    assert abs(status["t_stat"]) < 2.0
    assert strat.blocked_code == "trend"


def test_trend_requires_the_slope_to_beat_its_own_noise():
    strat = trend_strategy()
    for i in range(80):
        strat.on_book(snap(i, 4000.00 + 0.01 * i))
    status = strat.regime_status
    assert status["method"] == "slope"
    assert status["state"] == "up"
    assert status["t_stat"] >= 2.0
    assert status["slope_ticks_s"] > 0


def test_a_too_small_move_is_flat_even_when_it_fits_a_line():
    strat = trend_strategy(trend_min_ticks=100.0)
    for i in range(80):
        strat.on_book(snap(i, 4000.00 + 0.01 * i))
    assert strat.regime_status["state"] == "flat"


def test_taker_flow_against_the_signal_blocks_the_entry():
    strat = trend_strategy()
    reasons = []
    for i in range(80):
        book = replace(
            snap(i, 4000.00 + 0.01 * i),
            flow=TradeFlow(buy_volume=1.0, sell_volume=9.0, trades=10),
        )
        assert strat.on_book(book) is None
        if strat.blocked_code == "flow":
            reasons.append(strat.blocked_reason)
    assert reasons and "taker flow" in reasons[-1]


def test_taker_flow_with_the_signal_lets_the_entry_through():
    strat = trend_strategy()
    signal = None
    for i in range(80):
        book = replace(
            snap(i, 4000.00 + 0.01 * i),
            flow=TradeFlow(buy_volume=9.0, sell_volume=1.0, trades=10),
        )
        signal = strat.on_book(book) or signal
    assert signal is not None
    assert signal.side is Side.BUY
    assert "flow=+" in signal.reason


def test_missing_flow_never_blocks_an_entry():
    """A venue without trade prints must still trade: flow is optional."""
    strat = trend_strategy()
    signal = None
    for i in range(80):
        signal = strat.on_book(snap(i, 4000.00 + 0.01 * i)) or signal
    assert signal is not None and signal.side is Side.BUY
    assert strat.regime_status["flow_bias"] is None


def test_a_falling_fast_window_vetoes_a_rising_trend():
    strat = trend_strategy(trend_lookback_s=30.0, trend_fast_s=2.0)
    blocked = None
    for i in range(320):
        # 30s of steady rise, then the last 2s roll over hard.
        mid = 4000.00 + 0.01 * min(i, 300) - 0.05 * max(0, i - 300)
        strat.on_book(snap(i, mid))
        if strat.blocked_code == "trend" and "but down over" in (strat.blocked_reason or ""):
            blocked = strat.blocked_reason
    assert blocked is not None


def test_every_entry_filter_reports_why_it_blocked():
    """Each gate must set blocked_reason, so a silent filter cannot exist."""
    warmup = strategy(min_book_events=50)
    warmup.on_book(snap(0, 4000.00))
    assert warmup.blocked_reason and "warmup" in warmup.blocked_reason

    spread = strategy(max_spread_ticks=2)
    for i in range(12):
        spread.on_book(snap(i, 4000.00, spread_ticks=20))
    assert spread.blocked_reason and "spread" in spread.blocked_reason

    score = strategy(entry_score=0.99)
    for i in range(12):
        score.on_book(snap(i, 4000.00, bid_size=10.0, ask_size=10.0))
    assert score.blocked_reason and "score" in score.blocked_reason

    cooldown = strategy(cooldown_s=60.0)
    assert feed_buy_pressure(cooldown, steps=12) is not None
    cooldown.on_book(snap(12, 4000.12))
    assert cooldown.blocked_reason and "cooldown" in cooldown.blocked_reason
