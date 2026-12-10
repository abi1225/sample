from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from bot.engine import build_risk_manager
from bot.config import Config, ConfigError
from bot.risk import RiskLimits, RiskManager

NOW = datetime(2026, 3, 3, 12, 0, tzinfo=timezone.utc)


def manager(**overrides):
    limits = RiskLimits(**overrides)
    return RiskManager(limits, value_per_price_unit=100.0, clock=lambda: NOW)


def test_lot_size_targets_configured_risk():
    risk = manager(risk_per_trade_pct=0.5)
    # $10,000 equity at 0.5% = $50 risk; $2.00 stop on 100oz = $200 per lot.
    assert risk.lot_size(10_000.0, 2.0) == pytest.approx(0.25)


def test_lot_size_respects_step_and_broker_minimum():
    risk = manager(risk_per_trade_pct=0.5, lot_step=0.01, min_lot=0.01)
    assert risk.lot_size(10_000.0, 3.3) == pytest.approx(0.15)  # 0.1515 -> 0.15
    # $50 of risk over a $500 stop is 0.001 lots: the ladder starts at the broker's
    # minimum instead of silently skipping the trade.
    assert risk.lot_size(10_000.0, 500.0) == pytest.approx(0.01)
    assert risk.lot_size(0.0, 1.0) == 0.0


def test_weekend_is_blocked():
    saturday = datetime(2026, 3, 7, 12, 0, tzinfo=timezone.utc)
    risk = manager(trade_days=(0, 1, 2, 3, 4))
    ok, reason = risk.can_open(now=saturday, equity=10_000, spread_ticks=1, open_positions=0)
    assert not ok and "session" in reason


def test_weekend_allowed_when_no_days_configured():
    saturday = datetime(2026, 3, 7, 12, 0, tzinfo=timezone.utc)
    risk = manager(trade_days=None)
    assert risk.can_open(now=saturday, equity=10_000, spread_ticks=1, open_positions=0)[0]


def test_apply_instrument_replaces_the_config_contract():
    risk = manager()
    assert risk.lot_size(10_000.0, 3.0) == pytest.approx(0.16)
    risk.apply_instrument(value_per_price_unit=10.0, min_lot=0.1, max_lot=2.0, lot_step=0.1)
    # $50 risk / ($3 * 10 per lot) = 1.66 -> 1.6 lots on the smaller contract
    assert risk.lot_size(10_000.0, 3.0) == pytest.approx(1.6)
    assert risk.risk_of(1.6, 3.0) == pytest.approx(48.0)


def test_lot_size_clamps_to_max():
    risk = manager(risk_per_trade_pct=50.0, max_lot=2.0)
    assert risk.lot_size(1_000_000.0, 0.1) == pytest.approx(2.0)


def test_fixed_lots_override_risk_sizing():
    risk = manager(risk_per_trade_pct=0.5, fixed_lots=0.05)
    # The stop distance and equity no longer matter: the user picked the size.
    assert risk.lot_size(10_000.0, 2.0) == pytest.approx(0.05)
    assert risk.lot_size(0.0, 0.0) == pytest.approx(0.05)


def test_fixed_lots_are_snapped_to_the_broker_ladder():
    assert manager(fixed_lots=0.015).lot_size(10_000.0, 2.0) == pytest.approx(0.01)
    assert manager(fixed_lots=0.001).lot_size(10_000.0, 2.0) == pytest.approx(0.01)
    assert manager(fixed_lots=99.0, max_lot=2.0).lot_size(10_000.0, 2.0) == pytest.approx(2.0)
    broker = manager(fixed_lots=0.2)
    broker.apply_instrument(value_per_price_unit=10.0, min_lot=0.1, max_lot=2.0, lot_step=0.1)
    assert broker.lot_size(10_000.0, 3.0) == pytest.approx(0.2)


def test_fixed_lots_reach_the_risk_manager_from_config():
    config = Config.load("config.example.toml")
    assert build_risk_manager(config).limits.fixed_lots == pytest.approx(0.0)
    config = replace(config, risk=replace(config.risk, fixed_lots=0.02))
    assert build_risk_manager(config).lot_size(10_000.0, 3.0) == pytest.approx(0.02)


def test_negative_fixed_lots_is_a_config_error():
    with pytest.raises(ConfigError, match="fixed_lots"):
        Config.from_dict({"risk": {"fixed_lots": -0.5}})


def test_negative_between_trade_cooldown_is_a_config_error():
    with pytest.raises(ConfigError, match="cooldown_after_trade_s"):
        Config.from_dict({"risk": {"cooldown_after_trade_s": -1}})


def test_between_trade_cooldown_reaches_the_risk_manager_from_config():
    config = Config.load("config.example.toml")
    assert build_risk_manager(config).limits.cooldown_after_trade_s == pytest.approx(600.0)
    config = replace(config, risk=replace(config.risk, cooldown_after_trade_s=0.0))
    assert build_risk_manager(config).limits.cooldown_after_trade_s == 0.0


def test_spread_and_position_limits_block_entry():
    risk = manager(max_spread_ticks=10.0, max_open_positions=1)
    ok, reason = risk.can_open(now=NOW, equity=10_000, spread_ticks=12.0, open_positions=0)
    assert not ok and "spread" in reason

    ok, reason = risk.can_open(now=NOW, equity=10_000, spread_ticks=1.0, open_positions=1)
    assert not ok and "max_open_positions" in reason


def test_daily_loss_limit_halts_trading():
    risk = manager(max_daily_loss_pct=2.0)
    assert risk.can_open(now=NOW, equity=10_000, spread_ticks=1, open_positions=0)[0]
    ok, reason = risk.can_open(
        now=NOW + timedelta(minutes=5), equity=9_700, spread_ticks=1, open_positions=0
    )
    assert not ok and "daily loss" in reason
    # Stays halted for the rest of the day.
    assert not risk.can_open(now=NOW + timedelta(hours=1), equity=10_000, spread_ticks=1, open_positions=0)[0]


def test_daily_loss_limit_can_be_disabled():
    risk = manager(max_daily_loss_pct=0.0)
    assert risk.can_open(now=NOW, equity=10_000, spread_ticks=1, open_positions=0)[0]
    # A 50% drawdown does not halt when the cap is off.
    assert risk.can_open(now=NOW + timedelta(minutes=5), equity=5_000, spread_ticks=1, open_positions=0)[0]
    risk.on_position_closed(-500.0, when=NOW)
    assert risk.halted_reason is None
    assert risk.can_open(now=NOW + timedelta(minutes=10), equity=5_000, spread_ticks=1, open_positions=0)[0]


def test_realised_losses_accumulate_to_halt():
    risk = manager(max_daily_loss_pct=1.0)
    risk.can_open(now=NOW, equity=10_000, spread_ticks=1, open_positions=0)
    risk.on_position_closed(-60.0, when=NOW)
    risk.on_position_closed(-50.0, when=NOW + timedelta(seconds=1))
    assert risk.trades_today == 2
    assert risk.halted_reason is not None
    assert not risk.can_open(now=NOW + timedelta(minutes=10), equity=9_890, spread_ticks=1, open_positions=0)[0]


def test_cooldown_after_loss():
    risk = manager(cooldown_after_loss_s=120.0)
    risk.on_position_closed(-10.0, when=NOW)
    ok, reason = risk.can_open(now=NOW + timedelta(seconds=30), equity=9_990, spread_ticks=1, open_positions=0)
    assert not ok and "cooldown" in reason
    assert risk.can_open(now=NOW + timedelta(seconds=200), equity=9_990, spread_ticks=1, open_positions=0)[0]


def test_cooldown_between_trades_after_a_win():
    risk = manager(cooldown_after_trade_s=600.0, cooldown_after_loss_s=0.0)
    risk.on_position_closed(25.0, when=NOW)
    ok, reason = risk.can_open(
        now=NOW + timedelta(seconds=60), equity=10_025, spread_ticks=1, open_positions=0
    )
    assert not ok and "between trades" in reason
    assert "540s left" in reason
    assert risk.can_open(
        now=NOW + timedelta(seconds=600), equity=10_025, spread_ticks=1, open_positions=0
    )[0]


def test_cooldown_between_trades_applies_after_a_loss_too():
    risk = manager(cooldown_after_trade_s=600.0)
    risk.on_position_closed(-10.0, when=NOW)
    # Past the 120s after-loss cooldown, still inside the 600s between trades.
    ok, reason = risk.can_open(
        now=NOW + timedelta(seconds=301), equity=9_990, spread_ticks=1, open_positions=0
    )
    assert not ok and "between trades" in reason


def test_cooldown_between_trades_survives_the_day_roll():
    late = datetime(2026, 3, 3, 23, 58, tzinfo=timezone.utc)
    risk = manager(cooldown_after_trade_s=600.0, cooldown_after_loss_s=0.0)
    risk.on_position_closed(5.0, when=late)
    # Midnight must not hand back the full allowance: the clock is about the trade.
    morning = datetime(2026, 3, 4, 0, 2, tzinfo=timezone.utc)
    ok, reason = risk.can_open(
        now=morning, equity=10_005, spread_ticks=1, open_positions=0
    )
    assert not ok and "between trades" in reason


def test_cooldown_between_trades_restarts_after_the_next_trade():
    risk = manager(cooldown_after_trade_s=600.0, cooldown_after_loss_s=0.0)
    risk.on_position_closed(5.0, when=NOW)
    later = NOW + timedelta(seconds=600)
    assert risk.can_open(now=later, equity=10_005, spread_ticks=1, open_positions=0)[0]
    risk.on_position_closed(-4.0, when=later)
    assert not risk.can_open(
        now=later + timedelta(seconds=1), equity=10_001, spread_ticks=1, open_positions=0
    )[0]


def test_cooldown_between_trades_can_be_disabled():
    risk = manager(cooldown_after_trade_s=0.0, cooldown_after_loss_s=0.0)
    risk.on_position_closed(5.0, when=NOW)
    assert risk.can_open(now=NOW, equity=10_005, spread_ticks=1, open_positions=0)[0]


def test_session_window_and_overnight_wrap():
    day = manager(session_start_utc="07:00", session_end_utc="20:00")
    assert day.can_open(now=NOW, equity=10_000, spread_ticks=1, open_positions=0)[0]
    assert not day.can_open(now=NOW.replace(hour=21), equity=10_000, spread_ticks=1, open_positions=0)[0]

    overnight = manager(session_start_utc="22:00", session_end_utc="06:00")
    assert overnight.can_open(now=NOW.replace(hour=23), equity=10_000, spread_ticks=1, open_positions=0)[0]
    assert overnight.can_open(now=NOW.replace(hour=2), equity=10_000, spread_ticks=1, open_positions=0)[0]
    assert not overnight.can_open(now=NOW.replace(hour=12), equity=10_000, spread_ticks=1, open_positions=0)[0]


def test_new_day_resets_limits():
    risk = manager(max_daily_loss_pct=2.0)
    risk.can_open(now=NOW, equity=10_000, spread_ticks=1, open_positions=0)
    risk.can_open(now=NOW, equity=9_000, spread_ticks=1, open_positions=0)  # halts
    tomorrow = NOW + timedelta(days=1)
    assert risk.can_open(now=tomorrow, equity=9_000, spread_ticks=1, open_positions=0)[0]
    assert risk.halted_reason is None


def test_risk_manager_built_from_config_uses_signal_spread_limit(tmp_path):
    config = Config.load("config.example.toml")
    risk = build_risk_manager(config)
    assert risk.limits.max_spread_ticks == config.signal.max_spread_ticks
    assert risk.value_per_price_unit == pytest.approx(
        config.symbol.tick_value / config.symbol.tick_size
    )


def test_zero_caps_mean_unlimited():
    risk = manager(max_daily_trades=0, max_open_positions=0, cooldown_after_loss_s=0.0)
    for _ in range(50):
        risk.on_position_closed(-1.0, when=NOW)
    allowed, reason = risk.can_open(now=NOW, equity=10_000, spread_ticks=1, open_positions=9)
    assert allowed, reason


def test_martingale_scales_with_the_loss_streak():
    risk = manager(
        fixed_lots=0.10,
        martingale_enabled=True,
        martingale_multiplier=2.0,
        martingale_max_steps=2,
        cooldown_after_loss_s=0.0,
    )
    assert risk.lot_size(10_000, 3.0) == pytest.approx(0.10)
    risk.on_position_closed(-5.0, when=NOW)
    assert risk.lot_size(10_000, 3.0) == pytest.approx(0.20)
    risk.on_position_closed(-5.0, when=NOW)
    assert risk.lot_size(10_000, 3.0) == pytest.approx(0.40)
    risk.on_position_closed(-5.0, when=NOW)  # past max_steps: stays at the cap
    assert risk.lot_size(10_000, 3.0) == pytest.approx(0.40)
    risk.on_position_closed(9.0, when=NOW)  # a win resets the ladder
    assert risk.loss_streak == 0
    assert risk.lot_size(10_000, 3.0) == pytest.approx(0.10)


def test_martingale_is_clamped_to_the_broker_maximum():
    risk = manager(
        fixed_lots=2.0,
        max_lot=5.0,
        martingale_enabled=True,
        martingale_multiplier=3.0,
        martingale_max_steps=3,
        cooldown_after_loss_s=0.0,
    )
    risk.on_position_closed(-5.0, when=NOW)
    assert risk.lot_size(10_000, 3.0) == pytest.approx(5.0)


def test_martingale_off_ignores_losses():
    risk = manager(fixed_lots=0.10)
    risk.on_position_closed(-5.0, when=NOW)
    assert risk.loss_streak == 1
    assert risk.martingale_steps == 0
    assert risk.lot_size(10_000, 3.0) == pytest.approx(0.10)


def test_update_limits_keeps_counters():
    risk = manager(max_daily_trades=5, cooldown_after_loss_s=0.0)
    risk.on_position_closed(-5.0, when=NOW)
    risk.update_limits(replace(risk.limits, max_daily_trades=0))
    assert risk.trades_today == 1
    assert risk.realised_pnl == pytest.approx(-5.0)
    assert risk.can_open(now=NOW, equity=10_000, spread_ticks=1, open_positions=0)[0]


def test_day_start_equity_is_seeded_before_the_first_entry():
    # The dashboard's loss budget is day_start_equity x max_daily_loss_pct; it used
    # to stay 0 (an em dash in the risk card) until the first entry attempt.
    risk = manager()
    risk.start_day(10_000.0, when=NOW)
    assert risk.day_start_equity == pytest.approx(10_000.0)


def test_history_keeps_the_daily_trade_cap_across_a_restart():
    # A restarted engine builds a fresh manager: without the log it handed back the
    # day's allowance, so a 3-trade day could spend 3 trades per restart.
    history = [
        (NOW - timedelta(minutes=30), -40.0),
        (NOW - timedelta(minutes=20), -35.0),
        (NOW - timedelta(minutes=10), 15.0),
    ]
    risk = manager(max_daily_trades=3, cooldown_after_loss_s=0.0, cooldown_after_trade_s=0.0)
    risk.seed_history(history)
    risk.start_day(9_900.0, when=NOW)
    assert risk.trades_today == 3
    assert risk.realised_pnl == pytest.approx(-60.0)
    ok, reason = risk.can_open(now=NOW, equity=9_900, spread_ticks=1, open_positions=0)
    assert not ok and "max_daily_trades (3)" in reason


def test_history_only_counts_the_current_day():
    yesterday = NOW - timedelta(days=1)
    risk = manager(max_daily_trades=2, cooldown_after_loss_s=0.0, cooldown_after_trade_s=0.0)
    risk.seed_history([(yesterday, -50.0), (NOW - timedelta(minutes=5), -5.0)])
    risk.start_day(10_000.0, when=NOW)
    assert risk.trades_today == 1
    assert risk.realised_pnl == pytest.approx(-5.0)


def test_the_daily_loss_halt_survives_a_restart():
    risk = manager(max_daily_loss_pct=2.0, cooldown_after_loss_s=0.0)
    risk.seed_history([(NOW - timedelta(minutes=5), -250.0)])
    risk.start_day(9_800.0, when=NOW)
    assert risk.day_start_equity == pytest.approx(10_050.0)
    assert risk.halted_reason is not None
    assert not risk.can_open(now=NOW, equity=9_800, spread_ticks=1, open_positions=0)[0]


def test_a_new_day_forgets_the_previous_days_history():
    risk = manager(max_daily_trades=5, cooldown_after_loss_s=0.0, cooldown_after_trade_s=0.0)
    risk.seed_history([(NOW - timedelta(minutes=5), -10.0)])
    risk.start_day(10_000.0, when=NOW)
    assert risk.trades_today == 1
    tomorrow = NOW + timedelta(days=1)
    assert risk.can_open(now=tomorrow, equity=9_990, spread_ticks=1, open_positions=0)[0]
    assert risk.trades_today == 0


def test_martingale_streak_survives_a_restart():
    risk = manager(
        fixed_lots=0.10,
        martingale_enabled=True,
        martingale_multiplier=2.0,
        martingale_max_steps=3,
        cooldown_after_loss_s=0.0,
        cooldown_after_trade_s=0.0,
    )
    risk.seed_history([(NOW - timedelta(minutes=2), -5.0), (NOW - timedelta(minutes=1), -5.0)])
    risk.start_day(10_000.0, when=NOW)
    assert risk.loss_streak == 2
    assert risk.lot_size(10_000, 3.0) == pytest.approx(0.40)


def test_a_win_in_the_history_breaks_the_restored_streak():
    risk = manager(
        martingale_enabled=True,
        cooldown_after_loss_s=0.0,
        cooldown_after_trade_s=0.0,
    )
    risk.seed_history([
        (NOW - timedelta(minutes=3), -5.0),
        (NOW - timedelta(minutes=2), 6.0),
        (NOW - timedelta(minutes=1), -5.0),
    ])
    risk.start_day(10_000.0, when=NOW)
    assert risk.loss_streak == 1
