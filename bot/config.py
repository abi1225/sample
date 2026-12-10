"""Typed configuration loaded from a TOML file.

Every section is validated strictly: a typo raises instead of being silently ignored.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

from bot.symbols import SymbolMap, validate_mapping

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    import tomli as tomllib  # type: ignore[no-redef]


class ConfigError(ValueError):
    """Raised when the configuration file is missing, unparsable or malformed."""


@dataclass(frozen=True)
class SymbolConfig:
    name: str = "XAUUSD"
    # Exact name at the broker ("GOLD", "XAUUSDm", ...). Empty = resolve from the
    # terminal, because live and demo servers spell the same instrument differently.
    broker_symbol: str = ""
    tick_size: float = 0.01
    tick_value: float = 1.0  # account currency per tick per 1.0 lot
    lot_step: float = 0.01
    min_lot: float = 0.01
    max_lot: float = 5.0
    digits: int = 2

    @property
    def value_per_price_unit(self) -> float:
        """Account-currency P&L of a 1.00 price move on 1.0 lot."""
        return self.tick_value / self.tick_size if self.tick_size > 0 else 0.0


@dataclass(frozen=True)
class FeedConfig:
    type: str = "mt5"  # mt5 | hyperliquid | csv | databento
    depth: int = 10
    poll_interval_ms: int = 100
    # csv replay
    csv_path: str = ""
    replay_speed: float = 0.0  # 0 = as fast as possible, 10 = 10x wall clock
    loop_replay: bool = False
    # databento live (COMEX gold futures as the L2 proxy)
    databento_dataset: str = "GLBX.MDP3"
    databento_schema: str = "mbp-10"
    databento_symbols: tuple[str, ...] = ("GC.c.0",)
    databento_stype: str = "continuous"
    databento_api_key_env: str = "DATABENTO_API_KEY"
    # hyperliquid (free keyless gold perpetual book)
    hl_coin: str = "xyz:GOLD"
    hl_url: str = "https://api.hyperliquid.xyz/info"
    hl_timeout_s: float = 5.0
    # binance (XAUUSDT USD-M gold perpetual, free keyless depth)
    binance_symbol: str = "XAUUSDT"
    binance_url: str = "https://fapi.binance.com/fapi/v1/depth"
    binance_timeout_s: float = 5.0
    #: Consecutive depth failures before the feed gives up and stops the engine.
    #: Higher = more tolerant of transient Binance/network outages.
    binance_max_errors: int = 50
    #: Also poll ``aggTrades`` for taker flow (CVD). One extra request per book.
    binance_flow: bool = True
    binance_trades_url: str = "https://fapi.binance.com/fapi/v1/aggTrades"
    binance_flow_limit: int = 1000
    #: Seconds of tape the feed pages back through at startup. The backfilled
    #: prints warm the CVD and the tape trend, so no lookback of waiting is needed.
    binance_flow_history_s: float = 60.0
    #: When True, aggTrades is fetched ONCE at startup (to seed flow history) and
    #: never polled again. Removes the second HTTP request per book (lower latency,
    #: fewer gaps) at the cost of flow/tape trend becoming stale after startup.
    binance_flow_seed_only: bool = False
    #: Seconds between aggTrades polls in the background flow thread.
    #: 0 (default) = as fast as possible, i.e. the usual per-book interval, so
    #: flow stays as fresh as it was when polled inline. Depth is polled on
    #: poll_interval_ms independently, so a slow aggTrades call can never stall
    #: the book stream.
    binance_flow_poll_interval_s: float = 0.0
    #: Optional path to append every yielded L2 snapshot as JSONL (for replay / a
    #: day of recorded L2 data). Empty = disabled.
    binance_record_path: str = ""
    #: Optional path to append a compact per-fetch diagnostic line (JSONL) for
    #: every depth attempt: latency, prices, sizes, flow, gaps, errors. Use this
    #: to diagnose Binance-side issues over a long run. Empty = disabled.
    binance_diag_path: str = ""
    price_shift: float = 0.0  # venue -> spot basis, only cosmetic for signals


@dataclass(frozen=True)
class ExecutionConfig:
    mode: str = "paper"  # paper | live
    magic: int = 770001
    deviation_points: int = 30
    slippage_ticks: float = 1.0  # paper fills
    comment: str = "l2bot"
    starting_equity: float = 10_000.0  # paper only
    retries: int = 3


@dataclass(frozen=True)
class RiskConfig:
    risk_per_trade_pct: float = 0.5
    max_daily_loss_pct: float = 2.0
    #: 0 = no cap on entries per day.
    max_daily_trades: int = 20
    #: 0 = hold as many positions as the broker allows; 1 = one at a time.
    max_open_positions: int = 1
    cooldown_after_loss_s: float = 120.0
    #: Seconds between a closed trade and the next entry, win or loss. 0 = no wait.
    cooldown_after_trade_s: float = 600.0
    trade_days: str = "Mon,Tue,Wed,Thu,Fri"  # empty = every day
    session_start_utc: str | None = None
    session_end_utc: str | None = None
    #: Trade this many lots on every order. 0 = size from ``risk_per_trade_pct``.
    #: ``--lots`` on the command line overrides it for one run.
    fixed_lots: float = 0.0


@dataclass(frozen=True)
class MartingaleConfig:
    """Multiply the lot size after consecutive losses. Off by default."""

    enabled: bool = False
    multiplier: float = 2.0  # applied once per loss, up to ``max_steps``
    max_steps: int = 3


@dataclass(frozen=True)
class SignalConfig:
    levels: int = 5
    level_decay: float = 0.3
    smoothing: float = 0.15
    min_book_events: int = 20
    entry_score: float = 0.35
    exit_score: float = 0.2
    exit_on_flip: bool = True
    #: Require the adverse book to persist this long before a flip closes the
    #: position. 0 = close on the first qualifying book. A few seconds removes
    #: single-snapshot wicks without giving a real turn time to run.
    exit_flip_confirm_s: float = 0.0
    #: Only flip when the executed tape (taker flow / 1s VWAP) does not contradict
    #: the turn. A book that says sell while taker prints are still buying is a
    #: likely spoof; holding is cheaper than exiting into it.
    exit_flip_require_tape: bool = False
    #: Exit when the *measured trend* (60s slope) has turned against the position,
    #: even if the instantaneous book score has not reached ``exit_score``. A real
    #: reversal of the trend is a stronger reason to leave than a single hard book.
    exit_on_trend_reversal: bool = True
    #: How deep a loss a trend-reversal exit needs before it fires, in risk units.
    #: Lower than ``exit_min_loss_r`` because a confirmed trend turn is a better
    #: signal than a lone book imbalance, but still not a small pullback.
    exit_trend_min_loss_r: float = 0.5
    #: Exit when the *fast* (15s) trend turns against the position while the macro
    #: (lookback) trend still supports it - a confirmed micro reversal. This is the
    #: hybrid's responsiveness layer: it only fires with flow/tape agreement and a
    #: small loss, so a normal pullback never qualifies.
    exit_on_micro_reversal: bool = False
    #: Exit when a rolling microprice reversal is detected: the recent window's
    #: path is moving against the position (high flip rate or negative rolling R)
    #: even though the macro trend may still look intact. Selectable: off by
    #: default because it can over-trigger on gold noise.
    exit_on_rolling_r: bool = False
    #: Window for the rolling reversal check, in seconds.
    exit_rolling_r_window_s: float = 15.0
    #: |rolling R| below this counts as coherence lost (0..1).
    exit_rolling_r_threshold: float = 0.3
    #: Fraction of steps in the window moving against the position above which
    #: the path counts as reversed (0..1).
    exit_rolling_r_flip_rate: float = 0.6
    #: Loss floor for a micro-reversal exit, in risk units. Smaller than the macro
    #: floor because a confirmed micro turn is caught earlier.
    exit_micro_min_loss_r: float = 0.25
    #: Soft loss cap in risk units, even with use_sl = false. A backstop that
    #: closes a position once it is this far underwater, independent of trend,
    #: flow or tape. 0 disables it.
    max_loss_r: float = 0.0
    #: Skip entries when the feed has gapped by more than this many seconds.
    #: Guards against trading on a stale or disconnected book. 0 disables it.
    max_book_gap_s: float = 0.0
    #: Send a stop loss with the order. Off = no stop at all: the position exits on
    #: a book flip (or the time stop). ``sl_distance`` still sizes the position.
    use_sl: bool = True
    #: Send a take profit with the order. Off = let a book flip close the winner.
    use_tp: bool = True
    min_hold_s: float = 3.0
    max_hold_s: float = 0.0  # 0 = no time stop
    cooldown_s: float = 5.0
    max_spread_ticks: float = 50.0
    # -- bracket model ---------------------------------------------------------
    # There is no chart timeframe here: a trade opens and closes inside a minute,
    # so the brackets are sized from the volatility of the stream measured over
    # the horizon the trade is expected to last, floored by what the book and the
    # spread cost. No bars are involved anywhere.
    #: Sampling interval of the realised-volatility estimate, in seconds.
    vol_sample_s: float = 1.0
    #: How much stream history the estimate uses, in seconds.
    vol_window_s: float = 300.0
    #: Sampled closes the window needs before σ is trusted (30 x 1s = 30s).
    vol_min_buckets: int = 30
    #: Expected holding time, seconds: σ is scaled to this from the samples.
    #: 60s because a flip/decay exit closes the median trade inside 40s.
    vol_horizon_s: float = 60.0
    #: Target = this many σ of the holding horizon. The expected move, not a hope.
    tp_sigma_mult: float = 2.0
    #: Target must clear this multiple of the round-trip cost or there is no entry.
    #: This is the cost filter: a target that cannot pay the spread is not a trade.
    tp_cost_mult: float = 3.0
    #: Stop = this many σ of the holding horizon: the brake, inside the target.
    #: It has to stay under ``tp_sigma_mult`` - a stop wider than the target risks
    #: more than the trade can pay - or the strategy refuses every entry.
    sl_sigma_mult: float = 1.2
    #: The stop is also never tighter than this many spreads (the bounce).
    sl_spread_mult: float = 2.0
    #: ... nor tighter than the distance that eats this many touch-sizes of
    #: adverse depth: where the book's own liquidity is exhausted.
    depth_mult: float = 3.0
    #: Round-trip friction beyond the quoted spread, in ticks (commission, slippage).
    cost_extra_ticks: float = 1.0
    #: Primary trend window: a least-squares slope of the microprice over this many
    #: seconds, gated on ``trend_min_t`` and ``trend_min_ticks``.
    trend_lookback_s: float = 60.0
    #: Short window whose slope may veto a turning tape. 0 disables the check.
    trend_fast_s: float = 15.0
    #: How many of the tape's own step-deviations the window's net move must clear
    #: (2 = ~95%). Measured against the increments, not the fit's residuals.
    trend_min_t: float = 2.0
    #: Net move over the window, in ticks, below which the trend counts as flat.
    trend_min_ticks: float = 2.0
    #: Smooth the microprice into this many seconds before measuring the trend.
    #: 0 = raw snapshots. Gold is noisy at 300ms, so 5s buckets remove tick
    #: chatter while keeping the move visible.
    trend_smooth_s: float = 0.0
    #: Samples the window needs before a slope is measured at all.
    trend_min_samples: int = 12
    #: Also require the *executed* price trend (1s VWAP buckets of taker prints) not
    #: to contradict the book's slope. The tape answers immediately when the feed
    #: backfills it; a venue without prints leaves it ``unknown`` and never vetoes.
    trend_use_tape: bool = True
    #: Distinct per-second VWAPs the tape window needs before it answers at all.
    #: Below this a quiet tape's regression has no step variance and is pure noise.
    trend_tape_min_prices: int = 8
    #: Require taker flow (CVD) not to oppose the entry. Needs a feed with trades.
    trend_use_flow: bool = True
    #: How strongly flow may oppose the entry before it vetoes (share of volume).
    trend_flow_min: float = 0.10
    #: Require taker flow to keep agreeing with the side over this short window,
    #: not just over the full lookback. 0 = off.
    trend_flow_persist_s: float = 0.0
    #: Minimum recent flow bias (share of volume) in the signal direction.
    trend_flow_persist_min: float = 0.10
    #: Short-horizon toxicity veto: if taker flow over the last few seconds runs
    #: strongly against the proposed side, treat the book as toxic and skip.
    toxicity_veto: bool = True
    toxicity_window_s: float = 5.0
    toxicity_flow_min: float = 0.35
    #: Trend alignment is the regime filter: buys need a significant rising slope,
    #: sells a significant falling one. A flat (noisy) tape is a veto on both sides.
    require_trend_alignment: bool = False
    #: Entry continuation check, in seconds. 0 = off. The score is a snapshot: a
    #: heavy side of the book lifts it and the same side being pulled a second
    #: later drops it again, which is the fade that fills at the touch and flips
    #: out 10s later. Above 0, an entry is only taken when the *microprice* has
    #: travelled ``entry_momentum_min_ticks`` in its own direction over this
    #: window and the score has not already faded over the same span.
    entry_momentum_s: float = 0.0
    #: Tick distance the microprice must cover over ``entry_momentum_s``, in the
    #: trade's direction, before the entry is taken.
    entry_momentum_min_ticks: float = 8.0
    #: How deep a loss the early exits (book flip) may close, in
    #: units of the trade's own risk (its stop distance). 0 lets them close any
    #: loser, which on a target of 1.5R means handing back a trade at -0.1R that
    #: was noise away from working. At 0.75 they can only cut what is already on
    #: its way to the stop, so a normal pullback is never turned into a loss.
    exit_min_loss_r: float = 0.5
    #: Protect the run: once the position has moved ``trail_start_r`` risk units
    #: in its favour, the floor follows the best price it has printed, kept
    #: ``trail_r`` risk units behind it. It only ratchets up, so with
    #: ``trail_r <= trail_start_r`` a trade that got that far cannot end as a loss.
    #: 0 in either switches the trail off and leaves the brackets alone.
    trail_start_r: float = 0.75
    trail_r: float = 0.6
    weight_imbalance: float = 0.5
    weight_ofi: float = 0.3
    weight_microprice: float = 0.2
    # Layer 2 confirmation: liquidity vacuum + sweep detection.
    require_vacuum: bool = False
    vacuum_ratio: float = 0.6
    require_sweep: bool = False
    sweep_window_s: float = 3.0
    sweep_min_ticks: float = 2.0
    layer2_min_score: float = 0.5


@dataclass(frozen=True)
class LoggingConfig:
    level: str = "INFO"
    trade_log: str = "logs/trades.csv"
    # Separate file for engine activity (skips, blocks, trend state, fills, exits).
    # Empty = derived next to trade_log as <trade_log stem>.log.
    log_file: str = ""
    # Separate file for feed diagnostics (fetches, outages, retries, gaps).
    # Empty = derived next to trade_log as <trade_log stem>_feed.log.
    feed_log: str = ""


@dataclass(frozen=True)
class Config:
    symbol: SymbolConfig
    feed: FeedConfig
    execution: ExecutionConfig
    risk: RiskConfig
    martingale: MartingaleConfig
    signal: SignalConfig
    logging: LoggingConfig
    #: ``[mapping]`` - per-account instrument -> broker symbol, set by hand.
    mapping: SymbolMap = field(default_factory=SymbolMap.empty)

    def signal_instrument(self) -> str:
        """The id the signal venue uses for this instrument (``xyz:GOLD``)."""
        if self.feed.type in ("binance", "binance_futures", "binance_xauusdt"):
            return self.feed.binance_symbol
        if self.feed.type == "hyperliquid":
            return self.feed.hl_coin
        if self.feed.type == "databento":
            return ",".join(self.feed.databento_symbols)
        return self.symbol.name

    @classmethod
    def load(cls, path: str | Path) -> "Config":
        p = Path(path)
        if not p.is_file():
            raise ConfigError(f"config file not found: {p}")
        try:
            raw = tomllib.loads(p.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"invalid TOML in {p}: {exc}") from exc
        return cls.from_dict(raw)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Config":
        known = {"symbol", "feed", "execution", "risk", "martingale", "signal", "logging", "mapping"}
        unknown = set(raw) - known
        if unknown:
            raise ConfigError(f"unknown top-level sections: {sorted(unknown)}")
        raw_mapping = raw.get("mapping", {})
        if not isinstance(raw_mapping, dict):
            raise ConfigError("[mapping] must be a table of instrument = \"broker symbol\"")
        try:
            mapping = validate_mapping(raw_mapping)
        except ValueError as exc:
            raise ConfigError(f"invalid [mapping]: {exc}") from exc
        risk = _section(RiskConfig, raw, "risk")
        if risk.max_daily_trades < 0:
            raise ConfigError(f"[risk] max_daily_trades must be 0 (unlimited) or more, got {risk.max_daily_trades!r}")
        if risk.max_open_positions < 0:
            raise ConfigError(f"[risk] max_open_positions must be 0 (unlimited) or more, got {risk.max_open_positions!r}")
        if risk.max_daily_loss_pct < 0:
            raise ConfigError(f"[risk] max_daily_loss_pct must be 0 (disabled) or more, got {risk.max_daily_loss_pct!r}")
        if not math.isfinite(risk.cooldown_after_trade_s) or risk.cooldown_after_trade_s < 0:
            raise ConfigError(
                f"[risk] cooldown_after_trade_s must be 0 (disabled) or more, "
                f"got {risk.cooldown_after_trade_s!r}"
            )
        if not math.isfinite(risk.fixed_lots) or risk.fixed_lots < 0:
            raise ConfigError(
                f"[risk] fixed_lots must be 0 (size from risk_per_trade_pct) or a "
                f"positive lot size, got {risk.fixed_lots!r}"
            )
        signal = _section(SignalConfig, raw, "signal")
        for name in ("vol_sample_s", "vol_window_s", "vol_horizon_s"):
            value = getattr(signal, name)
            if not math.isfinite(value) or value <= 0:
                raise ConfigError(f"[signal] {name} must be positive, got {value!r}")
        if signal.vol_min_buckets < 3:
            raise ConfigError(
                f"[signal] vol_min_buckets must be 3 or more samples, got {signal.vol_min_buckets!r}"
            )
        for name in ("tp_sigma_mult", "sl_sigma_mult", "sl_spread_mult", "depth_mult"):
            value = getattr(signal, name)
            if not math.isfinite(value) or value <= 0:
                raise ConfigError(f"[signal] {name} must be positive, got {value!r}")
        if not math.isfinite(signal.tp_cost_mult) or signal.tp_cost_mult < 0:
            raise ConfigError(
                "[signal] tp_cost_mult must be 0 (cost gate off) or more, "
                f"got {signal.tp_cost_mult!r}"
            )
        if not math.isfinite(signal.cost_extra_ticks) or signal.cost_extra_ticks < 0:
            raise ConfigError(
                "[signal] cost_extra_ticks must be 0 or more, "
                f"got {signal.cost_extra_ticks!r}"
            )
        if not math.isfinite(signal.entry_momentum_s) or signal.entry_momentum_s < 0:
            raise ConfigError(
                f"[signal] entry_momentum_s must be 0 (off) or more, got {signal.entry_momentum_s!r}"
            )
        if not math.isfinite(signal.entry_momentum_min_ticks) or signal.entry_momentum_min_ticks < 0:
            raise ConfigError(
                "[signal] entry_momentum_min_ticks must be 0 or more, "
                f"got {signal.entry_momentum_min_ticks!r}"
            )
        for name in ("exit_min_loss_r", "trail_start_r", "trail_r"):
            value = getattr(signal, name)
            if not math.isfinite(value) or value < 0:
                raise ConfigError(f"[signal] {name} must be 0 (off) or more, got {value!r}")
        if signal.exit_flip_confirm_s < 0 or not math.isfinite(signal.exit_flip_confirm_s):
            raise ConfigError(
                f"[signal] exit_flip_confirm_s must be 0 or more, got {signal.exit_flip_confirm_s!r}"
            )
        if signal.exit_trend_min_loss_r < 0 or not math.isfinite(signal.exit_trend_min_loss_r):
            raise ConfigError(
                f"[signal] exit_trend_min_loss_r must be 0 or more, got {signal.exit_trend_min_loss_r!r}"
            )
        if signal.exit_micro_min_loss_r < 0 or not math.isfinite(signal.exit_micro_min_loss_r):
            raise ConfigError(
                f"[signal] exit_micro_min_loss_r must be 0 or more, got {signal.exit_micro_min_loss_r!r}"
            )
        if signal.max_loss_r < 0 or not math.isfinite(signal.max_loss_r):
            raise ConfigError(
                f"[signal] max_loss_r must be 0 or more, got {signal.max_loss_r!r}"
            )
        if signal.max_book_gap_s < 0 or not math.isfinite(signal.max_book_gap_s):
            raise ConfigError(
                f"[signal] max_book_gap_s must be 0 or more, got {signal.max_book_gap_s!r}"
            )
        if not (0.0 <= signal.vacuum_ratio <= 1.0):
            raise ConfigError(f"[signal] vacuum_ratio must be between 0 and 1, got {signal.vacuum_ratio!r}")
        if signal.sweep_window_s < 0 or not math.isfinite(signal.sweep_window_s):
            raise ConfigError(f"[signal] sweep_window_s must be 0 or more, got {signal.sweep_window_s!r}")
        if signal.sweep_min_ticks < 0 or not math.isfinite(signal.sweep_min_ticks):
            raise ConfigError(f"[signal] sweep_min_ticks must be 0 or more, got {signal.sweep_min_ticks!r}")
        if not (0.0 <= signal.layer2_min_score <= 1.0):
            raise ConfigError(f"[signal] layer2_min_score must be between 0 and 1, got {signal.layer2_min_score!r}")
        if (
            not signal.use_sl
            and not signal.exit_on_flip
            and not signal.exit_on_micro_reversal
            and signal.max_hold_s <= 0
        ):
            raise ConfigError(
                "[signal] use_sl = false with exit_on_flip = false "
                "and max_hold_s = 0 leaves no exit: the position could only be closed by hand"
            )
        martingale = _section(MartingaleConfig, raw, "martingale")
        if not math.isfinite(martingale.multiplier) or martingale.multiplier < 1.0:
            raise ConfigError(
                f"[martingale] multiplier must be 1.0 or more, got {martingale.multiplier!r}"
            )
        if martingale.max_steps < 0:
            raise ConfigError(
                f"[martingale] max_steps must be 0 or more, got {martingale.max_steps!r}"
            )
        return cls(
            symbol=_section(SymbolConfig, raw, "symbol"),
            feed=_section(FeedConfig, raw, "feed"),
            execution=_section(ExecutionConfig, raw, "execution"),
            risk=risk,
            martingale=martingale,
            signal=signal,
            logging=_section(LoggingConfig, raw, "logging"),
            mapping=mapping,
        )


def _section(cls: type, raw: dict[str, Any], name: str):
    data = raw.get(name, {})
    if not isinstance(data, dict):
        raise ConfigError(f"[{name}] must be a table")
    known = {f.name: f for f in fields(cls)}
    unknown = set(data) - set(known)
    if unknown:
        raise ConfigError(f"unknown keys in [{name}]: {sorted(unknown)}")
    for key, value in data.items():
        if isinstance(value, list) and isinstance(known[key].default, tuple):
            data[key] = tuple(value)
    try:
        return cls(**data)
    except TypeError as exc:
        raise ConfigError(f"invalid values in [{name}]: {exc}") from exc
