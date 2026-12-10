"""Dashboard-editable configuration.

The TOML file stays the source of truth for the *defaults*; anything changed in the
Settings tab is written to a sibling JSON file (``config.toml`` ->
``config.settings.json``) and layered on top on every start, so an edit survives a
restart without rewriting the user's hand-written config.

Only the keys listed in :data:`SETTINGS` can be changed from the browser. Each one is
typed, range-checked and coerced here, so the HTTP layer never has to trust the
client beyond "these are JSON scalars".
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, fields, replace
from pathlib import Path
from typing import Any

from bot.config import Config, MartingaleConfig, RiskConfig, SignalConfig, ExecutionConfig
from bot.risk import _parse_time, parse_trade_days


@dataclass(frozen=True)
class Setting:
    key: str  # "risk.max_daily_trades"
    label: str
    group: str
    kind: str  # bool | int | float | text
    help: str = ""
    min: float | None = None
    max: float | None = None
    step: float | None = None
    live: bool = False  # pushed to a running engine straight away
    unlimited: bool = False  # 0 disables the cap; the UI shows a switch
    fallback: float | None = None  # value the switch restores when there is no cap


RISK, MARTINGALE, SIGNAL, EXECUTION, EXITS = "Risk", "Martingale", "Signal", "Execution", "Exits"

SETTINGS: tuple[Setting, ...] = (
    Setting(
        "risk.max_daily_trades",
        "Max trades per day",
        RISK,
        "int",
        "Entries allowed per day. Switch it off for no cap.",
        min=0,
        max=1000,
        step=1,
        live=True,
        unlimited=True,
        fallback=20,
    ),
    Setting(
        "risk.max_open_positions",
        "Max open positions",
        RISK,
        "int",
        "One at a time when enabled; higher values stack entries in the same direction.",
        min=0,
        max=100,
        step=1,
        live=True,
        unlimited=True,
        fallback=1,
    ),
    Setting(
        "risk.risk_per_trade_pct",
        "Risk per trade (%)",
        RISK,
        "float",
        "Share of equity risked to the stop when the lot size is auto.",
        min=0.01,
        max=100.0,
        step=0.05,
        live=True,
    ),
    Setting(
        "risk.max_daily_loss_pct",
        "Max daily loss (%)",
        RISK,
        "float",
        "Trading halts for the day once this drawdown is reached. Switch it off for no cap.",
        min=0.0,
        max=100.0,
        step=0.1,
        live=True,
        unlimited=True,
        fallback=2.0,
    ),
    Setting(
        "risk.cooldown_after_loss_s",
        "Cooldown after a loss (s)",
        RISK,
        "float",
        "Wait this long before the next entry after a losing trade.",
        min=0.0,
        max=86_400.0,
        step=5.0,
        live=True,
    ),
    Setting(
        "risk.cooldown_after_trade_s",
        "Cooldown between trades (s)",
        RISK,
        "float",
        "Wait this long after any trade closes before the next entry. Switch it off for no cooldown.",
        min=0.0,
        max=86_400.0,
        step=30.0,
        live=True,
        unlimited=True,
        fallback=600.0,
    ),
    Setting(
        "risk.trade_days",
        "Trading days",
        RISK,
        "text",
        "Comma separated, e.g. Mon,Tue,Wed,Thu,Fri. Empty = every day.",
        live=True,
    ),
    Setting(
        "risk.session_start_utc",
        "Session start (UTC)",
        RISK,
        "text",
        "HH:MM, empty for no window.",
        live=True,
    ),
    Setting(
        "risk.session_end_utc",
        "Session end (UTC)",
        RISK,
        "text",
        "HH:MM, empty for no window.",
        live=True,
    ),
    Setting(
        "martingale.enabled",
        "Enable martingale",
        MARTINGALE,
        "bool",
        "Multiply the lot size after each consecutive loss.",
        live=True,
    ),
    Setting(
        "martingale.multiplier",
        "Multiplier",
        MARTINGALE,
        "float",
        "Size on the next trade = base size x multiplier ^ losses.",
        min=1.0,
        max=10.0,
        step=0.1,
        live=True,
    ),
    Setting(
        "martingale.max_steps",
        "Max steps",
        MARTINGALE,
        "int",
        "Stop growing after this many losses in a row.",
        min=0,
        max=10,
        step=1,
        live=True,
    ),
    Setting(
        "signal.entry_score",
        "Entry score",
        SIGNAL,
        "float",
        "Imbalance score needed to open a trade.",
        min=0.0,
        max=1.0,
        step=0.01,
    ),
    Setting(
        "signal.exit_score",
        "Exit-on-flip score",
        SIGNAL,
        "float",
        "Score against the position needed before a flip can close it. Keep it above the "
        "entry score: a book that would not open a trade should not close one.",
        min=-1.0,
        max=1.0,
        step=0.01,
    ),
    # -- layer 2 confirmation: liquidity vacuum + sweep detection ----------------
    Setting(
        "signal.require_vacuum",
        "Require liquidity vacuum",
        SIGNAL,
        "bool",
        "Entry needs the side being traded into to be thin (a vacuum).",
    ),
    Setting(
        "signal.vacuum_ratio",
        "Vacuum ratio",
        SIGNAL,
        "float",
        "Thin side must be under this share of the other side's depth.",
        min=0.0,
        max=1.0,
        step=0.05,
    ),
    Setting(
        "signal.require_sweep",
        "Require sweep",
        SIGNAL,
        "bool",
        "Entry needs a recent multi-tick sweep in the trade direction.",
    ),
    Setting(
        "signal.sweep_window_s",
        "Sweep window (s)",
        SIGNAL,
        "float",
        "Seconds over which the sweep is measured.",
        min=0.0,
        max=60.0,
        step=1.0,
    ),
    Setting(
        "signal.sweep_min_ticks",
        "Sweep distance (ticks)",
        SIGNAL,
        "float",
        "Ticks the touch must move in the trade direction over the window.",
        min=0.0,
        max=100.0,
        step=1.0,
    ),
    Setting(
        "signal.layer2_min_score",
        "Layer-2 minimum score",
        SIGNAL,
        "float",
        "0.5 = at least one of vacuum/sweep confirms; 1.0 = both.",
        min=0.0,
        max=1.0,
        step=0.1,
    ),
    Setting(
        "signal.exit_on_flip",
        "Exit when the book flips",
        EXITS,
        "bool",
        "Safety net for running without a stop. Only acts on a trade that is already "
        "down `exit_min_loss_r`, so a pullback never triggers it.",
    ),
    Setting(
        "signal.exit_on_trend_reversal",
        "Exit on trend reversal",
        EXITS,
        "bool",
        "Close when the trend lookback has turned against the position.",
    ),
    Setting(
        "signal.max_loss_r",
        "Max loss (R)",
        EXITS,
        "float",
        "0 = off. Backstop that closes once this far underwater.",
        min=0.0,
        max=10.0,
        step=0.25,
    ),
    Setting(
        "signal.use_sl",
        "Place a stop loss",
        SIGNAL,
        "bool",
        "Off = no stop is sent with the order; the position exits on a book flip "
        "(and the time stop, if set). Lot size still uses the stop distance.",
    ),
    Setting(
        "signal.use_tp",
        "Place a take profit",
        SIGNAL,
        "bool",
        "Off = no target is sent; a book flip closes the winner.",
    ),
    Setting(
        "signal.min_hold_s",
        "Minimum hold (s)",
        SIGNAL,
        "float",
        "Ignore flip exits for this long after entry.",
        min=0.0,
        max=3600.0,
        step=5.0,
    ),
    Setting(
        "signal.max_hold_s",
        "Maximum hold (s)",
        SIGNAL,
        "float",
        "Time stop. 0 = hold until the exit rule fires.",
        min=0.0,
        max=86_400.0,
        step=30.0,
    ),
    Setting(
        "signal.cooldown_s",
        "Signal cooldown (s)",
        SIGNAL,
        "float",
        "Minimum time between two entries.",
        min=0.0,
        max=3600.0,
        step=1.0,
    ),
    Setting(
        "signal.max_spread_ticks",
        "Max spread (ticks)",
        SIGNAL,
        "float",
        "Skip entries while the execution spread is wider than this.",
        min=0.0,
        max=1000.0,
        step=1.0,
        live=True,
    ),
    Setting(
        "signal.levels",
        "Book levels used",
        SIGNAL,
        "int",
        "How many levels per side feed the imbalance score.",
        min=1,
        max=20,
        step=1,
    ),
    Setting(
        "signal.smoothing",
        "Score smoothing",
        SIGNAL,
        "float",
        "0 = raw every book, 1 = very slow.",
        min=0.0,
        max=1.0,
        step=0.01,
    ),
    Setting(
        "signal.min_book_events",
        "Warm-up books",
        SIGNAL,
        "int",
        "Books to observe before signals are allowed.",
        min=0,
        max=10_000,
        step=5,
    ),
    Setting(
        "signal.vol_horizon_s",
        "Holding horizon (s)",
        SIGNAL,
        "float",
        "Expected time in the trade: σ is scaled to this, so the target is the move the "
        "trade is actually trying to catch.",
        min=1.0,
        max=3600.0,
        step=5.0,
    ),
    Setting("signal.tp_sigma_mult", "Target = σ x", SIGNAL, "float", min=0.1, max=20.0, step=0.1),
    Setting(
        "signal.tp_cost_mult",
        "Target vs cost x",
        SIGNAL,
        "float",
        "The target must clear this multiple of the round trip (spread + commission), "
        "or the entry is skipped.",
        min=0.0,
        max=50.0,
        step=0.5,
    ),
    Setting("signal.sl_sigma_mult", "Stop = σ x", SIGNAL, "float", min=0.1, max=20.0, step=0.1),
    Setting("signal.sl_spread_mult", "Stop vs spread x", SIGNAL, "float", min=0.1, max=100.0, step=0.1),
    Setting(
        "signal.depth_mult",
        "Stop depth x touch",
        SIGNAL,
        "float",
        "How many touch-sizes of adverse depth the stop sits beyond: where the book's "
        "own liquidity runs out.",
        min=0.5,
        max=100.0,
        step=0.5,
    ),
    Setting(
        "signal.vol_sample_s",
        "σ sampling (s)",
        SIGNAL,
        "float",
        "Interval the mid is sampled at to measure σ.",
        min=0.1,
        max=60.0,
        step=0.1,
    ),
    Setting(
        "signal.vol_window_s",
        "σ window (s)",
        SIGNAL,
        "float",
        "How much stream history the σ estimate uses.",
        min=10.0,
        max=7200.0,
        step=10.0,
    ),
    Setting(
        "signal.cost_extra_ticks",
        "Commission (ticks)",
        SIGNAL,
        "float",
        "Round-trip friction on top of the quoted spread, in ticks.",
        min=0.0,
        max=500.0,
        step=0.5,
    ),
    Setting(
        "signal.trend_lookback_s",
        "Trend lookback (s)",
        SIGNAL,
        "float",
        "How many seconds of microprice the trend slope is measured over. Longer holds "
        "the session regime through pullbacks; shorter reacts faster but flips more.",
        min=5.0,
        max=3600.0,
        step=5.0,
    ),
    Setting(
        "signal.exit_min_loss_r",
        "Early exits need this loss (R)",
        SIGNAL,
        "float",
        "How far towards its stop a trade must already be before a book flip or momentum "
        "decay may close it, in risk units. 0 = any loser, 0.75 = only a trade that is "
        "almost at the stop. The stop is the brake; a pullback is not a failure.",
        min=0.0,
        max=2.0,
        step=0.05,
    ),
    Setting(
        "signal.trail_start_r",
        "Trail starts after (R)",
        SIGNAL,
        "float",
        "Once the trade has run this many risk units in its favour, start moving the exit "
        "floor up behind it. 0 = off.",
        min=0.0,
        max=10.0,
        step=0.05,
    ),
    Setting(
        "signal.trail_r",
        "Trail distance (R)",
        SIGNAL,
        "float",
        "How many risk units behind the best price the exit floor is kept once the trail "
        "has started. Keep it at or below the start so a trade that ran cannot close red.",
        min=0.0,
        max=10.0,
        step=0.05,
    ),
    Setting(
        "execution.slippage_ticks",
        "Paper slippage (ticks)",
        EXECUTION,
        "float",
        "Extra cost added to every paper fill.",
        min=0.0,
        max=100.0,
        step=0.5,
    ),
    Setting(
        "execution.deviation_points",
        "Live max deviation (points)",
        EXECUTION,
        "int",
        "How far MT5 may fill from the requested price.",
        min=0,
        max=5000,
        step=5,
    ),
    Setting("execution.retries", "Live order retries", EXECUTION, "int", min=0, max=10, step=1),
)

BY_KEY = {s.key: s for s in SETTINGS}
_SECTIONS: dict[str, type] = {
    "risk": RiskConfig,
    "martingale": MartingaleConfig,
    "signal": SignalConfig,
    "execution": ExecutionConfig,
}
_TRUE = {"true", "on", "yes", "1"}
_FALSE = {"false", "off", "no", "0", ""}
_GROUPS = (RISK, MARTINGALE, SIGNAL, EXITS, EXECUTION)


def _coerce(setting: Setting, raw: Any) -> Any:
    if setting.kind == "bool":
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, (int, float)):
            return bool(raw)
        token = str(raw).strip().lower()
        if token in _TRUE:
            return True
        if token in _FALSE:
            return False
        raise ValueError(f"{setting.label}: expected on/off, got {raw!r}")

    if setting.kind == "text":
        value = "" if raw is None else str(raw).strip()
        if setting.key == "risk.trade_days":
            try:
                parse_trade_days(value)
            except ValueError as exc:
                raise ValueError(f"{setting.label}: {exc}") from exc
        elif setting.key in ("risk.session_start_utc", "risk.session_end_utc"):
            try:
                _parse_time(value or None)
            except ValueError as exc:
                raise ValueError(f"{setting.label}: {exc}") from exc
        return value

    try:
        number = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{setting.label}: expected a number, got {raw!r}") from exc
    if not math.isfinite(number):
        raise ValueError(f"{setting.label}: expected a finite number, got {raw!r}")
    if setting.min is not None and number < setting.min:
        raise ValueError(f"{setting.label}: must be at least {setting.min:g}")
    if setting.max is not None and number > setting.max:
        raise ValueError(f"{setting.label}: must be at most {setting.max:g}")
    if setting.kind == "int":
        return int(round(number))
    return number


def normalise(values: dict[str, Any]) -> dict[str, Any]:
    """Validate a partial update and return only the keys we know."""
    if not isinstance(values, dict):
        raise ValueError("values must be an object")
    out: dict[str, Any] = {}
    for key, raw in values.items():
        setting = BY_KEY.get(key)
        if setting is None:
            raise ValueError(f"unknown setting {key!r}")
        out[key] = _coerce(setting, raw)
    return out


def current(config: Config) -> dict[str, Any]:
    """Every editable value as the running config holds it."""
    out: dict[str, Any] = {}
    for setting in SETTINGS:
        section, name = setting.key.split(".", 1)
        out[setting.key] = getattr(getattr(config, section), name)
    return out


def describe_overrides(config: Config, values: dict[str, Any]) -> list[str]:
    """Saved values that beat the TOML on start, e.g. ``key=0 overrides toml 5``.

    A value saved in the browser is re-applied on every start, so a later hand
    edit to the TOML is silently ignored. Startup logs this so the file being
    read and the settings actually in force cannot drift apart unnoticed.
    """
    base = current(config)
    out: list[str] = []
    for key in sorted(values):
        if key in base and base[key] != values[key]:
            out.append(f"{key}={values[key]!r} overrides toml {base[key]!r}")
    return out


def apply_overrides(config: Config, values: dict[str, Any]) -> Config:
    """Layer validated overrides on top of a config object."""
    grouped: dict[str, dict[str, Any]] = {}
    for key, value in values.items():
        section, name = key.split(".", 1)
        grouped.setdefault(section, {})[name] = value
    out = config
    for section, changes in grouped.items():
        cls = _SECTIONS.get(section)
        if cls is None or not changes:
            continue
        known = {f.name for f in fields(cls)}
        changes = {k: v for k, v in changes.items() if k in known}
        if changes:
            out = replace(out, **{section: replace(getattr(out, section), **changes)})
    return out


def load(path: Path | str | None) -> dict[str, Any]:
    """Read saved overrides, dropping anything unknown or no longer valid."""
    if path is None:
        return {}
    p = Path(path)
    if not p.is_file():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    saved: dict[str, Any] = {}
    for key, value in raw.items():
        setting = BY_KEY.get(key)
        if setting is None:
            continue
        try:
            saved[key] = _coerce(setting, value)
        except ValueError:
            continue
    return saved


def save(path: Path | str | None, values: dict[str, Any]) -> None:
    if path is None:
        return
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(values, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def schema(config: Config, path: Path | str | None = None) -> list[dict[str, Any]]:
    """Everything the Settings tab needs to draw itself."""
    values = current(config)
    out: list[dict[str, Any]] = []
    for setting in SETTINGS:
        value = values[setting.key]
        # With a cap switched off the tab shows the number the switch restores;
        # prefer the running config's own value over the constant so editing the
        # toml is not silently undone the next time someone flips the switch.
        fallback = setting.fallback
        if setting.unlimited and isinstance(value, (int, float)) and value > 0:
            fallback = value
        out.append(
            {
                "key": setting.key,
                "label": setting.label,
                "group": setting.group,
                "kind": setting.kind,
                "help": setting.help,
                "min": setting.min,
                "max": setting.max,
                "step": setting.step,
                "live": setting.live,
                "unlimited": setting.unlimited,
                "fallback": fallback,
                "value": value,
            }
        )
    return out


def groups() -> list[str]:
    return list(_GROUPS)
