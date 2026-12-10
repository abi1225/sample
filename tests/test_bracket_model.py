"""Brackets are σ of the stream, not an ATR of bars - there is no timeframe here.

A trade opens and closes inside a minute, so a 1-minute bar's range measures a
horizon the trade never lives on. The model tested here:

* **σ** - mean absolute mid change between ``vol_sample_s`` samples, scaled to a
  Gaussian σ, then to ``vol_horizon_s`` by √(horizon/sample).
* **target** - ``tp_sigma_mult`` × σ, vetoed when it cannot clear
  ``tp_cost_mult`` × the round trip: a target that cannot pay the spread is not
  a trade.
* **stop** - the widest of ``sl_sigma_mult`` × σ, ``sl_spread_mult`` × spread and
  the distance that eats ``depth_mult`` touch-sizes of adverse depth, and it must
  stay inside the target: a stop wider than the target risks more than the trade
  can pay, so there is no trade.
"""

from datetime import datetime, timedelta, timezone
from math import sqrt

import pytest

from bot.config import Config, ConfigError, SignalConfig
from bot.models import BookLevel, BookSnapshot
from bot.strategy.imbalance import ImbalanceStrategy

START = datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc)
TICK = 0.01
#: sqrt(pi/2): mean absolute deviation of a Gaussian, expressed as its σ.
MAD = 1.2533141373155003


def book(
    seconds: float,
    mid: float,
    step: float = TICK,
    bid_size: float = 100.0,
    ask_size: float = 5.0,
) -> BookSnapshot:
    bids = [BookLevel(mid - (i + 1) * step, bid_size) for i in range(5)]
    asks = [BookLevel(mid + (i + 1) * step, ask_size) for i in range(5)]
    return BookSnapshot.build("XAUUSD", START + timedelta(seconds=seconds), bids, asks)


def strategy(**overrides) -> ImbalanceStrategy:
    base = {
        "min_book_events": 0,
        "entry_score": 0.2,
        "cooldown_s": 0.0,
        "entry_momentum_s": 0.0,
        "require_trend_alignment": False,
        "vol_sample_s": 1.0,
        "vol_window_s": 60.0,
        "vol_min_buckets": 5,
        "vol_horizon_s": 1.0,
        "tp_sigma_mult": 2.0,
        "sl_sigma_mult": 1.5,
        "sl_spread_mult": 2.0,
        "depth_mult": 3.0,
        "tp_cost_mult": 0.0,  # tests of the geometry are not tests of the cost gate
        "cost_extra_ticks": 0.0,
    }
    base.update(overrides)
    return ImbalanceStrategy(SignalConfig(**base), tick_size=TICK)


def feed(strat: ImbalanceStrategy, *points: tuple[float, float]) -> None:
    for seconds, mid in points:
        strat.on_book(book(seconds, mid))


def alternating(count: int, base: float = 4000.00, step: float = 0.10):
    """One book per second, mid stepping +-``step``: |change| is constant."""
    return [(float(i), base + (step if i % 2 else 0.0)) for i in range(count)]


def test_sigma_is_the_mean_absolute_change_scaled_to_a_gaussian():
    strat = strategy()
    feed(strat, *alternating(10))
    # Every 1s change is 0.10, so σ of a 1s horizon is 0.10 x sqrt(pi/2).
    assert strat.volatility == pytest.approx(0.10 * MAD)


def test_sigma_scales_with_the_holding_horizon_not_with_a_bar():
    short = strategy(vol_horizon_s=1.0)
    long = strategy(vol_horizon_s=4.0)
    feed(short, *alternating(10))
    feed(long, *alternating(10))
    # sqrt(4/1) = 2: twice the time in the trade, twice the expected move.
    assert long.volatility == pytest.approx(2.0 * short.volatility)


def test_a_monotone_tape_still_has_volatility():
    """One-way ticks are movement, not a riskless market: the estimator must answer."""
    strat = strategy()
    feed(strat, *[(float(i), 4000.00 + 0.01 * i) for i in range(10)])
    assert strat.volatility == pytest.approx(0.01 * MAD)


def test_only_the_last_mid_in_a_sample_bucket_counts():
    quiet = strategy()
    feed(quiet, *[(float(i), 4000.00 + (0.10 if i % 2 else 0.0)) for i in range(10)])
    noisy = strategy()
    for i in range(10):
        level = 4000.00 + (0.10 if i % 2 else 0.0)
        noisy.on_book(book(i + 0.0, level))
        noisy.on_book(book(i + 0.4, level + 5.00))  # inside the same bucket
        noisy.on_book(book(i + 0.9, level))
    assert noisy.volatility == pytest.approx(quiet.volatility)


def test_sigma_only_answers_after_enough_samples():
    strat = strategy(vol_min_buckets=5)
    feed(strat, *alternating(4))
    assert strat.vol_buckets == 4
    assert strat.volatility == 0.0
    # Another book inside the fourth bucket adds no sample, so it still warms up.
    assert strat.on_book(book(3.5, 4000.10)) is None
    assert strat.blocked_code == "volatility"
    assert "warming up" in strat.blocked_reason
    feed(strat, *alternating(10)[5:])
    assert strat.volatility > 0
    assert strat.on_book(book(12.0, 4000.00)) is not None


def test_bracket_is_two_sigma_of_target_and_a_tighter_sigma_of_stop():
    strat = strategy()
    feed(strat, *alternating(10))
    signal = strat.on_book(book(10.0, 4000.00))
    sigma = strat.volatility
    assert signal is not None
    assert signal.tp_distance == pytest.approx(2.0 * sigma)
    # 1.5σ is still far wider than 2 spreads (0.04) or 3 touch-sizes of depth (0.03).
    assert signal.sl_distance == pytest.approx(1.5 * sigma)
    assert signal.tp_distance > 0 and signal.tp_distance > signal.sl_distance


def test_target_below_the_round_trip_cost_is_never_traded():
    """σ says the move is 1 tick while the round trip costs 3: stand aside."""
    strat = strategy(tp_cost_mult=3.0, cost_extra_ticks=2.0)
    feed(strat, *alternating(10, step=0.01))
    assert strat.on_book(book(10.0, 4000.00)) is None
    assert strat.blocked_code == "cost"
    assert "round-trip cost" in strat.blocked_reason
    # The same tape with a σ that can pay for the trip does trade.
    other = strategy(tp_cost_mult=3.0, cost_extra_ticks=2.0, tp_sigma_mult=20.0)
    feed(other, *alternating(10, step=0.01))
    assert other.on_book(book(10.0, 4000.00)) is not None


def test_stop_is_never_inside_the_spread():
    """A 20-tick spread with a 1-tick σ: the stop sits outside the bounce."""
    strat = strategy(vol_horizon_s=1.0, tp_sigma_mult=40.0)  # target has to cover it
    feed(strat, *[(float(i), 4000.00 + (0.01 if i % 2 else 0.0)) for i in range(10)])
    signal = strat.on_book(book(10.0, 4000.00, step=10 * TICK))
    assert signal is not None
    assert signal.sl_distance == pytest.approx(2.0 * 20 * TICK)


def test_stop_sits_beyond_the_adverse_depth_it_would_have_to_eat():
    """A thin book 50 ticks a level: 3 touch-sizes is 1.50 away, wider than σ."""
    strat = strategy(max_spread_ticks=300.0, sl_spread_mult=0.1, tp_sigma_mult=200.0)
    feed(strat, *alternating(10))
    signal = strat.on_book(book(10.0, 4000.00, step=50 * TICK))
    assert signal is not None
    # 1.5σ is 0.19 and a tenth of the spread is 0.10, so the book decides: 3 levels.
    assert signal.sl_distance == pytest.approx(3.0 * 50 * TICK)


def test_a_stop_floor_wider_than_the_target_is_never_traded():
    """A 20-tick spread needs a 0.40 stop while σ says the move is 0.25: no trade."""
    strat = strategy()
    feed(strat, *alternating(10))
    assert strat.on_book(book(10.0, 4000.00, step=10 * TICK)) is None
    assert strat.blocked_code == "risk"
    assert "wider than target" in strat.blocked_reason


def test_bracket_settings_are_validated():
    with pytest.raises(ConfigError, match="vol_horizon_s"):
        Config.from_dict({"signal": {"vol_horizon_s": 0}}).signal
    with pytest.raises(ConfigError, match="vol_min_buckets"):
        Config.from_dict({"signal": {"vol_min_buckets": 1}}).signal
    with pytest.raises(ConfigError, match="tp_sigma_mult"):
        Config.from_dict({"signal": {"tp_sigma_mult": 0}}).signal
    with pytest.raises(ConfigError, match="tp_cost_mult"):
        Config.from_dict({"signal": {"tp_cost_mult": -1}}).signal
