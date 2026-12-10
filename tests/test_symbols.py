from pathlib import Path

import pytest

from bot.config import Config, ConfigError
from bot.symbols import (
    BrokerInstrument,
    gold_score,
    mapped_broker,
    resolve_gold_symbol,
    resolve_instrument,
    validate_mapping,
)


class _Sym:
    def __init__(self, name: str, description: str = "Gold vs US Dollar") -> None:
        self.name = name
        self.description = description


class FakeMT5:
    """Minimal stand-in for the terminal's symbol API."""

    def __init__(self, names: list[str]) -> None:
        self._names = list(names)

    def symbols_get(self, group=None):
        return [_Sym(n) for n in self._names]

    def symbol_info(self, name: str):
        return _Sym(name) if name in self._names else None

    def symbol_select(self, name: str, enable: bool = True) -> bool:
        return name in self._names


def test_gold_score_rejects_other_metals_and_quotes():
    assert gold_score("XAUUSD") == 100
    assert gold_score("XAUUSDm") == 100
    assert gold_score("GOLD") == 90
    assert gold_score("XAGUSD") == 0      # silver
    assert gold_score("XPTUSD") == 0      # platinum
    assert gold_score("XAUEUR") == 0      # not USD
    assert gold_score("GOLDEUR") == 0
    assert gold_score("EURUSD") == 0


def test_prefers_the_configured_name_when_present():
    mt5 = FakeMT5(["GOLD", "XAUUSD"])
    assert resolve_gold_symbol(mt5, "GOLD")[0] == "GOLD"
    assert resolve_gold_symbol(mt5, "XAUUSD")[0] == "XAUUSD"


def test_resolves_suffixed_variant_of_configured_name():
    mt5 = FakeMT5(["XAUUSDm", "EURUSD", "XAGUSD"])
    assert resolve_gold_symbol(mt5, "XAUUSD")[0] == "XAUUSDm"


def test_falls_back_to_the_terminals_own_gold_symbol():
    mt5 = FakeMT5(["GOLD#", "EURUSD", "XAGUSD"])
    assert resolve_gold_symbol(mt5, "XAUUSD")[0] == "GOLD#"


def test_demo_and_live_spellings_both_work():
    demo = FakeMT5(["XAUUSD.a"])
    live = FakeMT5(["GOLD"])
    assert resolve_gold_symbol(demo, "XAUUSD")[0] == "XAUUSD.a"
    assert resolve_gold_symbol(live, "XAUUSD")[0] == "GOLD"


def test_returns_none_when_the_broker_has_no_gold():
    mt5 = FakeMT5(["EURUSD", "GBPJPY", "XAGUSD"])
    resolved, candidates = resolve_gold_symbol(mt5, "XAUUSD")
    assert resolved is None
    assert candidates == []


# -- manual mapping -----------------------------------------------------------
def test_validate_mapping_rejects_bad_entries():
    with pytest.raises(ValueError):
        validate_mapping({"xyz:GOLD": 123})  # not a string
    with pytest.raises(ValueError):
        validate_mapping({"  ": "GOLD"})
    assert validate_mapping({" xyz:GOLD ": " GOLD "}).accounts == {
        "default": {"xyz:GOLD": "GOLD"}
    }


def test_flat_form_is_the_default_block():
    mapping = validate_mapping({"xyz:GOLD": "GOLD"})
    assert mapping.block(server="Anything-Else") == ("default", {"xyz:GOLD": "GOLD"})


def test_block_lookup_is_case_insensitive_and_most_specific_wins():
    mapping = validate_mapping(
        {
            "default": {"xyz:GOLD": "A"},
            "Exness": {"xyz:GOLD": "B"},
            "Exness:12345678": {"xyz:GOLD": "C"},
            "87654321": {"xyz:GOLD": "D"},
        }
    )
    assert mapping.block(server="exness", login=12345678)[0] == "Exness:12345678"
    assert mapping.block(server="EXNESS", login=99999)[0] == "Exness"
    assert mapping.block(login=87654321)[0] == "87654321"
    assert mapping.block(server="other")[0] == "default"
    assert validate_mapping({}).block(server="x") == ("", {})


def test_mixing_account_blocks_with_flat_lines_is_rejected():
    with pytest.raises(ValueError, match="mixes"):
        validate_mapping({"xyz:GOLD": "GOLD", "Exness": {"xyz:GOLD": "XAUUSD"}})


def test_two_keys_naming_the_same_account_are_rejected():
    with pytest.raises(ValueError, match="same account"):
        validate_mapping({"XM": {"xyz:GOLD": "GOLD"}, "xm": {"xyz:GOLD": "GOLD"}})


def test_one_config_resolves_each_account_differently():
    mt5 = FakeMT5(["XAUUSD", "GOLD", "XAUUSDm"])
    mapping = validate_mapping(
        {
            "default": {"xyz:GOLD": "XAUUSDm"},
            "Exness-MT5Real8": {"xyz:GOLD": "XAUUSD"},
            "XMGlobal-MT5 5": {"xyz:GOLD": "GOLD"},
        }
    )
    exness = resolve_instrument(
        mt5, source="xyz:GOLD", mapping=mapping, server="Exness-MT5Real8"
    )
    xm = resolve_instrument(mt5, source="xyz:GOLD", mapping=mapping, server="XMGlobal-MT5 5")
    other = resolve_instrument(mt5, source="xyz:GOLD", mapping=mapping, server="RoboForex")
    assert (exness.broker_symbol, exness.origin) == ("XAUUSD", "mapping")
    assert (xm.broker_symbol, xm.origin) == ("GOLD", "mapping")
    assert (other.broker_symbol, other.origin) == ("XAUUSDm", "mapping")


def test_account_without_a_block_falls_back_to_detection():
    mt5 = FakeMT5(["XAUUSDm"])
    mapping = validate_mapping({"Exness": {"xyz:GOLD": "XAUUSD"}})
    instrument = resolve_instrument(mt5, source="xyz:GOLD", mapping=mapping, server="Other")
    assert (instrument.broker_symbol, instrument.origin) == ("XAUUSDm", "auto")


def test_mapping_lookup_ignores_case_and_spacing():
    mapping = {"xyz:GOLD": "GOLD"}
    assert mapped_broker(mapping, "XYZ:gold") == "GOLD"
    assert mapped_broker(mapping, " xyz:GOLD ") == "GOLD"
    assert mapped_broker(mapping, "xyz:SILVER") is None
    assert mapped_broker({}, "xyz:GOLD") is None


def test_manual_mapping_wins_over_everything():
    mt5 = FakeMT5(["XAUUSD", "GOLD"])
    instrument = resolve_instrument(
        mt5, source="xyz:GOLD", mapping={"xyz:GOLD": "GOLD"}, preferred="XAUUSD"
    )
    assert instrument == BrokerInstrument("xyz:GOLD", "GOLD", "mapping")


def test_broker_symbol_is_used_before_detection():
    mt5 = FakeMT5(["XAUUSD", "GOLD"])
    instrument = resolve_instrument(mt5, source="xyz:GOLD", preferred="GOLD")
    assert instrument.broker_symbol == "GOLD"
    assert instrument.origin == "config"


def test_detection_runs_when_nothing_is_declared():
    mt5 = FakeMT5(["XAUUSDm"])
    instrument = resolve_instrument(mt5, source="xyz:GOLD")
    assert instrument.broker_symbol == "XAUUSDm"
    assert instrument.origin == "auto"


def test_wrong_manual_mapping_fails_loudly():
    mt5 = FakeMT5(["XAUUSD"])
    with pytest.raises(LookupError, match="GOLDX"):
        resolve_instrument(
            mt5,
            source="xyz:GOLD",
            mapping={"Exness": {"xyz:GOLD": "GOLDX"}},
            server="Exness",
        )


def test_auto_detection_can_be_disabled():
    mt5 = FakeMT5(["XAUUSD"])
    with pytest.raises(LookupError):
        resolve_instrument(mt5, source="xyz:GOLD", allow_auto=False)


def test_config_loads_one_file_for_several_accounts(tmp_path):
    base = Path("config.gold-perp.toml").read_text()
    empty = Config.load("config.gold-perp.toml")
    assert empty.mapping.accounts == {}
    assert empty.signal_instrument() == "XAUUSDT"

    patched = base.replace(
        "[mapping]",
        '[mapping.default]\n"XAUUSDT" = "XAUUSDm"\n\n'
        '[mapping."Exness-MT5Real8"]\n"XAUUSDT" = "XAUUSD"\n\n'
        '[mapping."XMGlobal-MT5 5"]\n"XAUUSDT" = "GOLD"\n',
    )
    path = tmp_path / "multi-account.toml"
    path.write_text(patched)
    config = Config.load(path)

    assert config.mapping.block(server="Exness-MT5Real8")[1] == {"XAUUSDT": "XAUUSD"}
    assert config.mapping.block(server="XMGlobal-MT5 5")[1] == {"XAUUSDT": "GOLD"}
    assert config.mapping.block(server="Unknown Broker")[1] == {"XAUUSDT": "XAUUSDm"}
    assert mapped_broker(
        config.mapping.block(server="XMGlobal-MT5 5")[1], config.signal_instrument()
    ) == "GOLD"


def test_config_rejects_a_non_string_mapping(tmp_path):
    patched = Path("config.gold-perp.toml").read_text().replace(
        "[mapping]", '[mapping]\n"xyz:GOLD" = 5'
    )
    path = tmp_path / "bad.toml"
    path.write_text(patched)
    with pytest.raises(ConfigError, match="mapping"):
        Config.load(path)
