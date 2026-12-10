from dataclasses import replace

import pytest

from bot import settings
from bot.config import Config


def make_config(**risk_overrides):
    cfg = Config.from_dict({})
    if risk_overrides:
        cfg = replace(cfg, risk=replace(cfg.risk, **risk_overrides))
    return cfg


def test_schema_lists_every_setting_with_its_current_value():
    rows = settings.schema(make_config(max_daily_trades=7))
    assert len(rows) == len(settings.SETTINGS)
    by_key = {row["key"]: row for row in rows}
    assert by_key["risk.max_daily_trades"]["value"] == 7
    assert by_key["risk.max_daily_trades"]["unlimited"] is True
    assert by_key["risk.max_daily_trades"]["live"] is True
    # Switching the cap off then on restores this run's own number, not a constant.
    assert by_key["risk.max_daily_trades"]["fallback"] == 7
    assert by_key["martingale.enabled"]["kind"] == "bool"
    assert by_key["signal.entry_score"]["live"] is False


def test_trade_cooldown_is_switched_on_and_off_from_settings():
    row = {r["key"]: r for r in settings.schema(make_config())}["risk.cooldown_after_trade_s"]
    assert row["unlimited"] is True  # the Settings tab draws an on/off switch
    assert row["fallback"] == pytest.approx(600.0)
    assert row["live"] is True

    # Switch off: the tab sends 0 and the gate is disabled; on: it sends the number.
    off = settings.apply_overrides(make_config(), settings.normalise({"risk.cooldown_after_trade_s": 0}))
    assert off.risk.cooldown_after_trade_s == 0.0
    on = settings.apply_overrides(make_config(), settings.normalise({"risk.cooldown_after_trade_s": 600}))
    assert on.risk.cooldown_after_trade_s == pytest.approx(600.0)
    with pytest.raises(ValueError, match="Cooldown between trades"):
        settings.normalise({"risk.cooldown_after_trade_s": -30})


def test_normalise_rejects_unknown_keys_and_bad_values():
    with pytest.raises(ValueError, match="unknown setting"):
        settings.normalise({"risk.not_a_key": 1})
    with pytest.raises(ValueError, match="Max trades per day"):
        settings.normalise({"risk.max_daily_trades": 5_000})
    with pytest.raises(ValueError, match="Multiplier"):
        settings.normalise({"martingale.multiplier": 0.5})
    with pytest.raises(ValueError, match="Trading days"):
        settings.normalise({"risk.trade_days": "Funday"})
    with pytest.raises(ValueError, match="Session start"):
        settings.normalise({"risk.session_start_utc": "25:99"})


def test_normalise_coerces_switches_numbers_and_text():
    cleaned = settings.normalise(
        {
            "martingale.enabled": "on",
            "risk.session_start_utc": "01:30",
            "risk.max_daily_trades": "0",
            "signal.entry_score": "0.6",
            "signal.exit_on_flip": 0,
        }
    )
    assert cleaned == {
        "martingale.enabled": True,
        "risk.session_start_utc": "01:30",
        "risk.max_daily_trades": 0,
        "signal.entry_score": 0.6,
        "signal.exit_on_flip": False,
    }


def test_apply_overrides_only_touches_named_fields():
    cfg = make_config(max_daily_trades=5)
    out = settings.apply_overrides(cfg, {"risk.max_daily_trades": 0, "martingale.enabled": True})
    assert out.risk.max_daily_trades == 0
    assert out.martingale.enabled is True
    assert out.signal.entry_score == cfg.signal.entry_score
    assert cfg.risk.max_daily_trades == 5  # frozen configs are not mutated


def test_save_and_load_roundtrip_drops_stale_or_invalid_keys(tmp_path):
    path = tmp_path / "config.settings.json"
    settings.save(path, {"risk.max_daily_trades": 3})
    assert settings.load(path) == {"risk.max_daily_trades": 3}

    path.write_text(
        '{"risk.max_daily_trades": 3, "risk.removed": 1, "martingale.multiplier": "not-a-number"}',
        encoding="utf-8",
    )
    assert settings.load(path) == {"risk.max_daily_trades": 3}


def test_missing_or_unwritable_settings_files_are_harmless(tmp_path):
    assert settings.load(tmp_path / "nope.json") == {}
    assert settings.load(None) == {}
    settings.save(None, {"risk.max_daily_trades": 1})  # no path: nothing to write


def test_describe_overrides_names_only_the_keys_that_beat_the_toml():
    cfg = make_config(max_daily_trades=5)
    assert settings.describe_overrides(cfg, {"risk.max_daily_trades": 5}) == []
    notes = settings.describe_overrides(
        cfg, {"risk.max_daily_trades": 0, "signal.require_vacuum": True}
    )
    assert "risk.max_daily_trades=0 overrides toml 5" in notes
    assert "signal.require_vacuum=True overrides toml False" in notes
