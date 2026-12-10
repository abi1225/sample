"""Order-book imbalance / order-flow strategy."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime
from math import inf, isfinite, sqrt, tanh
import math

from bot.config import SignalConfig
from bot.models import BookSnapshot, Side, Signal


#: How much of the lookback window a sample set must cover before a slope is
#: measured. It cannot be 100%: ``_trim`` keeps only samples at or after
#: ``now - lookback``, so the oldest surviving book is up to one poll interval
#: younger than the cutoff. Demanding the full span left the gate in warmup
#: forever on a live, jittered 300ms feed (it only passed on test tapes whose
#: timestamps landed exactly on the cutoff). 90% is 54s of a 60s window.
_SPAN_COVERAGE = 0.9

#: How much the score may fade over ``entry_momentum_s`` and still pass. The
#: score is smoothed, so a few hundredths of decay is noise; half of the entry
#: threshold is not.
_MOMENTUM_SCORE_SLACK = 0.05


def _t_text(t_stat: float) -> str:
    """Format a t-stat that may be infinite (a perfectly straight window)."""
    return f"{max(-99.9, min(99.9, t_stat)):+.1f}"


@dataclass(frozen=True)
class _Trend:
    """The measured trend.

    ``state`` comes from a least-squares slope of the microprice over
    ``trend_lookback_s``, gated on the slope beating its own standard error
    (``trend_min_t``) and on the net move being worth at least
    ``trend_min_ticks``. A single-point difference cannot do this: on a 0.01
    tick instrument with a 10 tick spread the mid jumps in 5 tick steps, so
    "mid now vs mid 60s ago" is decided by where the last tick landed.
    """

    state: str  # up | down | flat | warmup
    slope_ticks_s: float
    t_stat: float
    move_ticks: float | None
    fast_state: str  # up | down | flat | off
    flow_bias: float | None  # taker buy-sell share over the lookback, [-1, 1]


@dataclass(frozen=True)
class _Tape:
    """The trend of *executed* prices: a second opinion on the book's microprice.

    Points are 1s VWAP buckets of taker prints. ``unknown`` means the tape cannot
    answer yet (no prints, too few buckets, too few distinct prices) and must
    never veto: a venue that publishes no tape, or a very quiet minute, still
    trades on the book.
    """

    state: str  # up | down | flat | unknown
    t_stat: float | None
    move_ticks: float | None


class ImbalanceStrategy:
    """Scores the book and proposes entries when resting liquidity is one-sided.

    Three microstructure signals are blended into a score in ``[-1, 1]``:

    * **Depth imbalance** - distance-weighted bid vs ask size over the top ``levels``,
      exponentially smoothed. Positive means bids dominate.
    * **Order-flow imbalance (OFI)** - change in size at the touch between snapshots,
      signed and normalised by its own recent magnitude. Captures liquidity being
      added to / pulled from one side.
    * **Microprice edge** - size-weighted mid relative to the arithmetic mid, scaled
      by half-spread. A thin ask with a heavy bid pulls the microprice up.

    Stops and targets are sized the way an order-book desk sizes them, with no
    chart timeframe anywhere - a trade here opens and closes inside a minute, so
    a bar's ATR measures a horizon the trade never lives on:

    * **volatility** - realised σ of the mid sampled every ``vol_sample_s`` over
      ``vol_window_s``, scaled to ``vol_horizon_s`` (the expected holding time) by
      the square root of time. That is σ of the move the trade is trying to catch.
    * **target** - ``tp_sigma_mult`` × that σ, and it must clear
      ``tp_cost_mult`` × the round-trip cost (spread plus ``cost_extra_ticks``) or
      the entry is skipped: a target that cannot pay the spread is not a trade.
    * **stop** - the brake, never inside the noise: ``sl_sigma_mult`` × σ, and
      never tighter than ``sl_spread_mult`` spreads or the distance that eats
      ``depth_mult`` touch-sizes of adverse depth (where the book's own liquidity
      runs out).

    The trend gate is a separate measurement, not part of the score: a regression
    slope of the microprice over ``trend_lookback_s`` that must be statistically
    distinguishable from zero, must not be contradicted by the ``trend_fast_s``
    slope, and must not be contradicted by the taker flow (CVD) over the same
    window. Flow is optional: feeds that do not publish trade prints simply skip
    that confirmation.
    """

    def __init__(self, cfg: SignalConfig, tick_size: float) -> None:
        self.cfg = cfg
        self.tick_size = tick_size
        self.score = 0.0
        self._path: deque[tuple[datetime, float]] = deque()
        self._score_path: deque[tuple[datetime, float]] = deque()
        self._cvd: deque[tuple[datetime, float, float]] = deque()
        self._tape: deque[tuple[datetime, float]] = deque()
        self._cvd_total = 0.0
        self._volume_total = 0.0
        self._events = 0
        self._ema_imbalance = 0.0
        self._prev_bid_size = 0.0
        self._prev_ask_size = 0.0
        # Mid samples for the realised-volatility estimate (no bars anywhere).
        self._mids: deque[tuple[datetime, float]] = deque()
        self._vol_buckets = 0
        self._ema_ofi = 0.0
        self._ema_abs_ofi = 0.0
        self._micro_edge = 0.0
        self._last_signal_ts: datetime | None = None
        self._trend = _Trend("warmup", 0.0, 0.0, None, "off", None)
        self._tape_trend = _Tape("unknown", None, None)
        # Book history for the confirmation layer (liquidity vacuum + sweep).
        self._book_history: deque[tuple[datetime, float, float, float, float, float, float]] = deque()
        self._vacuum_ok = False
        self._sweep_ok = False
        self._layer2_score = 0.0
        self.trend_delta = 0.0
        #: Why the last book produced no signal (None when it did). Every veto in
        #: ``on_book`` sets it, so the engine can journal which gate is biting.
        self.blocked_reason: str | None = None
        #: Stable gate id for the current veto (warmup/spread/score/trend/...),
        #: so the engine can journal a transition instead of every book.
        self.blocked_code: str | None = None

    # -- lifecycle -----------------------------------------------------------------
    @property
    def metrics(self) -> dict[str, float]:
        """Component scores, for display and logging."""
        return {
            "imbalance": self._ema_imbalance,
            "ofi": self._normalised_ofi(),
            "microprice": tanh(self._micro_edge),
            "vacuum": 1.0 if self._vacuum_ok else 0.0,
            "sweep": 1.0 if self._sweep_ok else 0.0,
            "layer2": self._layer2_score,
        }

    @property
    def volatility(self) -> float:
        """σ of the mid over ``vol_horizon_s``, in price terms; 0.0 while warming up."""
        return self._volatility()

    @property
    def vol_buckets(self) -> int:
        """Sampled closes behind the σ estimate (``vol_min_buckets`` or more answers)."""
        return self._vol_buckets

    @property
    def regime_status(self) -> dict[str, object]:
        """Current trend regime, for the dashboard.

        ``state`` is ``up`` / ``down`` (a significant slope over
        ``trend_lookback_s``), ``flat`` (a slope indistinguishable from noise),
        ``warmup`` (not enough price history yet) or ``off`` when trend
        alignment is disabled. The entry gate uses the same direction: buys
        need ``up``, sells need ``down``.
        """
        view: dict[str, object] = {
            "enabled": bool(self.cfg.require_trend_alignment),
            "state": "off",
            "method": "slope",
            "lookback_s": self.cfg.trend_lookback_s,
            "fast_s": self.cfg.trend_fast_s,
            "fast_state": None,
            "move_ticks": None,
            "slope_ticks_s": None,
            "t_stat": None,
            "flow_bias": None,
            "tape_state": None,
            "tape_move_ticks": None,
            "tape_t_stat": None,
        }
        if not self.cfg.require_trend_alignment:
            return view
        trend = self._trend
        view["state"] = trend.state
        view["fast_state"] = trend.fast_state
        if trend.flow_bias is not None:
            view["flow_bias"] = round(trend.flow_bias, 3)
        if trend.move_ticks is not None:
            view["move_ticks"] = round(trend.move_ticks, 1)
            view["slope_ticks_s"] = round(trend.slope_ticks_s, 2)
            # ``inf`` is not valid JSON, so clamp before it reaches the dashboard.
            t_stat = trend.t_stat
            if isfinite(t_stat):
                view["t_stat"] = round(max(-99.9, min(99.9, t_stat)), 2)
            else:
                view["t_stat"] = 99.9 if t_stat > 0 else -99.9
        tape = self._tape_trend
        view["tape_state"] = tape.state
        if tape.move_ticks is not None:
            view["tape_move_ticks"] = round(tape.move_ticks, 1)
        if tape.t_stat is not None and isfinite(tape.t_stat):
            view["tape_t_stat"] = round(max(-99.9, min(99.9, tape.t_stat)), 2)
        return view

    def reset(self) -> None:
        self.__init__(self.cfg, self.tick_size)  # type: ignore[misc]

    def on_book(self, snapshot: BookSnapshot) -> Signal | None:
        if not snapshot:
            return None

        self._events += 1
        self._update_history(snapshot)
        self._update_flow(snapshot)
        self._update_scores(snapshot)
        self._trend = self._measure_trend(snapshot.ts)
        self._tape_trend = self._measure_tape(snapshot.ts)
        self.trend_delta = (
            0.0 if self._trend.move_ticks is None else self._trend.move_ticks * self.tick_size
        )

        if self._events < self.cfg.min_book_events:
            self.blocked_code = "warmup"
            self.blocked_reason = (
                f"warmup ({self._events}/{self.cfg.min_book_events} books seen)"
            )
            return None
        if snapshot.spread_ticks(self.tick_size) > self.cfg.max_spread_ticks:
            self.blocked_code = "spread"
            self.blocked_reason = (
                f"spread {snapshot.spread_ticks(self.tick_size):.1f}t > "
                f"{self.cfg.max_spread_ticks:.1f}t"
            )
            return None

        if abs(self.score) < self.cfg.entry_score or self.score == 0.0:
            # A zero score has no direction: without the second test, entry_score
            # 0.0 falls through and opens a SELL on a perfectly balanced book.
            self.blocked_code = "score"
            self.blocked_reason = (
                "score 0.000 has no direction"
                if self.score == 0.0
                else f"score {self.score:+.3f} below {self.cfg.entry_score:.2f}"
            )
            return None
        side = Side.BUY if self.score > 0 else Side.SELL
        if self.cfg.require_trend_alignment:
            veto = self._trend_veto(side, snapshot.ts)
            if veto is not None:
                self.blocked_code, self.blocked_reason = veto
                return None
        # Layer 2 confirmation: liquidity vacuum + sweep detection.
        self._vacuum_ok = self._liquidity_vacuum(side) if getattr(self.cfg, "require_vacuum", True) else True
        if getattr(self.cfg, "require_vacuum", True) and not self._vacuum_ok:
            self.blocked_code = "vacuum"
            self.blocked_reason = (
                f"no liquidity vacuum for a {side.value.lower()} "
                f"(need thin side under {self.cfg.vacuum_ratio:.2f}x)"
            )
            return None
        self._sweep_ok = self._sweep_detected(side, snapshot.ts) if getattr(self.cfg, "require_sweep", True) else True
        if getattr(self.cfg, "require_sweep", True) and not self._sweep_ok:
            self.blocked_code = "sweep"
            self.blocked_reason = (
                f"no sweep over {self.cfg.sweep_window_s:.0f}s "
                f"(need {self.cfg.sweep_min_ticks:.0f}t)"
            )
            return None
        self._layer2_score = (0.5 if self._vacuum_ok else 0.0) + (0.5 if self._sweep_ok else 0.0)
        # Layer-2 score gate (user: approve only when both layers are above threshold).
        if self._layer2_score < getattr(self.cfg, "layer2_min_score", 0.5):
            self.blocked_code = "layer2"
            self.blocked_reason = f"layer2 score {self._layer2_score:.2f} below {getattr(self.cfg, 'layer2_min_score', 0.5):.2f}"
            return None
        if getattr(self.cfg, "toxicity_veto", False):
            bias = self._recent_flow_bias(snapshot.ts, getattr(self.cfg, "toxicity_window_s", 5.0))
            if bias is not None and bias * side.sign < -getattr(self.cfg, "toxicity_flow_min", 0.35):
                self.blocked_code = "toxicity"
                self.blocked_reason = (
                    f"toxic flow {bias:+.2f} vs {side.value.lower()} "
                    f"(limit {getattr(self.cfg, 'toxicity_flow_min', 0.35):.2f})"
                )
                return None
        if self.cfg.entry_momentum_s > 0:
            veto = self._momentum_veto(side, snapshot.ts)
            if veto is not None:
                self.blocked_code, self.blocked_reason = veto
                return None
        if not self._cooldown_elapsed(snapshot.ts):
            self.blocked_code = "cooldown"
            self.blocked_reason = f"signal cooldown ({self.cfg.cooldown_s:.0f}s)"
            return None

        # Market quality, judged last so the journal says why a *signal* was not
        # taken: no σ means no bracket, and a target that cannot pay the round
        # trip is not worth the fill.
        sigma = self._volatility()
        if sigma <= 0:
            self.blocked_code = "volatility"
            self.blocked_reason = (
                f"σ warming up ({self._vol_buckets}/{max(3, int(self.cfg.vol_min_buckets))} "
                f"samples of {self.cfg.vol_sample_s:g}s)"
            )
            return None
        if self._cost_veto(snapshot, sigma):
            return None
        bracket = self._bracket(snapshot, side, sigma)
        if bracket is None:
            return None
        sl_distance, tp_distance = bracket
        self._last_signal_ts = snapshot.ts
        self.blocked_reason = None
        self.blocked_code = None
        return Signal(
            ts=snapshot.ts,
            side=side,
            score=self.score,
            mid=snapshot.mid,
            spread=snapshot.spread,
            sl_distance=sl_distance,
            tp_distance=tp_distance,
            reason=(
                f"score={self.score:+.3f} imb={self._ema_imbalance:+.3f} "
                f"ofi={self._normalised_ofi():+.3f} "
                f"spread={snapshot.spread_ticks(self.tick_size):.1f}t "
                f"trend={self.trend_delta / self.tick_size:+.0f}t "
                f"t={_t_text(self._trend.t_stat)}"
                + (
                    ""
                    if self._trend.flow_bias is None
                    else f" flow={self._trend.flow_bias:+.2f}"
                )
            ),
        )

    # -- internals -----------------------------------------------------------------
    @property
    def _horizon(self) -> float:
        """How much price history the measurements need, in seconds."""
        return max(
            self.cfg.vol_window_s,
            self.cfg.trend_lookback_s,
            self.cfg.trend_fast_s,
            self.cfg.entry_momentum_s,
        )

    def _update_history(self, snapshot: BookSnapshot) -> None:
        self._mids.append((snapshot.ts, snapshot.mid))
        self._trim(self._mids, snapshot.ts)
        self._path.append((snapshot.ts, snapshot.microprice()))
        self._trim(self._path, snapshot.ts)
        bid_depth = sum(l.size for l in snapshot.bids[: self.cfg.levels])
        ask_depth = sum(l.size for l in snapshot.asks[: self.cfg.levels])
        bid_px = snapshot.bids[0].price if snapshot.bids else snapshot.mid
        ask_px = snapshot.asks[0].price if snapshot.asks else snapshot.mid
        bid_sz = snapshot.bids[0].size if snapshot.bids else 0.0
        ask_sz = snapshot.asks[0].size if snapshot.asks else 0.0
        self._book_history.append(
            (snapshot.ts, bid_px, ask_px, bid_sz, ask_sz, bid_depth, ask_depth)
        )
        self._trim(self._book_history, snapshot.ts)

    def _trim(self, series: deque, now: datetime) -> None:
        """Drop samples older than the measurement horizon.

        Keeping the last two points forever (the old rule) left a stale sample
        with huge leverage in the regression after a feed gap, which is exactly
        how a three-minute outage turns into a confident 'trend'.
        """
        cutoff = now.timestamp() - self._horizon
        while series and series[0][0].timestamp() < cutoff:
            series.popleft()

    def _update_flow(self, snapshot: BookSnapshot) -> None:
        """Integrate the taker volume carried by the snapshot into a CVD series.

        A feed that backfilled its tape sends the history with the first book; it
        seeds the cumulative totals and the per-second VWAP path, so the flow veto
        and the tape trend are usable immediately instead of after a warmup.
        """
        flow = snapshot.flow
        if flow is None:
            return
        if flow.history and not self._cvd:
            for ts, cvd, volume, vwap in flow.history:
                self._cvd.append((ts, cvd, volume))
                if vwap > 0:
                    self._tape.append((ts, vwap))
            self._cvd_total = flow.history[-1][1]
            self._volume_total = flow.history[-1][2]
        self._cvd_total += flow.delta
        self._volume_total += flow.total
        self._cvd.append((snapshot.ts, self._cvd_total, self._volume_total))
        if flow.vwap is not None and flow.total > 0:
            self._tape.append((snapshot.ts, flow.vwap))
        self._trim(self._cvd, snapshot.ts)
        self._trim(self._tape, snapshot.ts)

    def _update_scores(self, snapshot: BookSnapshot) -> None:
        # Queue imbalance: (best bid size - best ask size) / (sum), in [-1, 1].
        bid_size = snapshot.bids[0].size if snapshot.bids else 0.0
        ask_size = snapshot.asks[0].size if snapshot.asks else 0.0
        denom = bid_size + ask_size
        imbalance = (bid_size - ask_size) / denom if denom > 0 else 0.0
        if self._events == 1:
            self._ema_imbalance = imbalance
        else:
            a = self.cfg.smoothing
            self._ema_imbalance = a * imbalance + (1.0 - a) * self._ema_imbalance

        bid_size = snapshot.bids[0].size
        ask_size = snapshot.asks[0].size
        if self._prev_bid_size > 0 and self._prev_ask_size > 0:
            ofi = (bid_size - self._prev_bid_size) - (ask_size - self._prev_ask_size)
            a = self.cfg.smoothing
            self._ema_ofi = a * ofi + (1.0 - a) * self._ema_ofi
            self._ema_abs_ofi = a * abs(ofi) + (1.0 - a) * self._ema_abs_ofi
        self._prev_bid_size, self._prev_ask_size = bid_size, ask_size

        half_spread = max(snapshot.spread / 2.0, self.tick_size)
        micro_edge = (snapshot.microprice() - snapshot.mid) / half_spread
        self._micro_edge = micro_edge
        raw = (
            self.cfg.weight_imbalance * self._ema_imbalance
            + self.cfg.weight_ofi * tanh(self._normalised_ofi())
            + self.cfg.weight_microprice * tanh(micro_edge)
        )
        self.score = max(-1.0, min(1.0, raw))
        self._score_path.append((snapshot.ts, self.score))
        self._trim(self._score_path, snapshot.ts)

    def _normalised_ofi(self) -> float:
        if self._ema_abs_ofi <= 0:
            return 0.0
        return self._ema_ofi / self._ema_abs_ofi

    def _volatility(self) -> float:
        """σ of the mid over ``vol_horizon_s``, from the stream itself.

        Changes are taken between successive ``vol_sample_s`` buckets and scaled
        to the holding horizon by √(horizon/sample): the standard random-walk
        scaling a book desk uses to ask "how far can this go while I hold it".
        A bar's high-low would answer a different question - how far it went in a
        minute the trade does not spend in the market.

        The magnitude is the mean absolute change, scaled to a Gaussian σ by
        √(π/2): a mean-absolute estimator, not a variance one, because it neither
        lets one 3-sigma tick dominate the next 60s of brackets nor collapses to
        zero on a tape that happens to walk one way in equal steps.
        """
        _MAD_TO_SIGMA = 1.2533141373155003  # sqrt(pi/2)
        step = self.cfg.vol_sample_s
        if step <= 0 or len(self._mids) < 3:
            self._vol_buckets = 0
            return 0.0
        closes: dict[int, float] = {}
        for ts, mid in self._mids:
            closes[int(ts.timestamp() // step)] = mid  # last mid in the bucket
        self._vol_buckets = len(closes)
        if self._vol_buckets < max(3, int(self.cfg.vol_min_buckets)):
            return 0.0
        ordered = [closes[key] for key in sorted(closes)]
        changes = [abs(b - a) for a, b in zip(ordered, ordered[1:])]
        mean_abs = sum(changes) / len(changes)
        return mean_abs * _MAD_TO_SIGMA * sqrt(self.cfg.vol_horizon_s / step)

    def _depth_distance(self, snapshot: BookSnapshot, side: Side) -> float:
        """Distance to eat ``depth_mult`` touch-sizes on the side that would hurt.

        This is the book's own answer to "where is liquidity exhausted": on the
        losing side of a long the bids have to be consumed level by level, and
        once ``depth_mult`` times the visible touch is gone there is nothing left
        to lean on. A thin book gives a close stop, a deep one a wider stop.
        """
        levels = snapshot.bids if side is Side.BUY else snapshot.asks
        if not levels or levels[0].size <= 0:
            return 0.0
        need = max(1.0, self.cfg.depth_mult) * levels[0].size
        eaten = 0.0
        distance = abs(snapshot.mid - levels[0].price)
        for level in levels:
            eaten += level.size
            distance = abs(snapshot.mid - level.price)
            if eaten >= need:
                break
        return distance

    def _cost_veto(self, snapshot: BookSnapshot, sigma: float) -> bool:
        """Is the target smaller than the friction it has to overcome?

        The round trip is the quoted spread plus ``cost_extra_ticks`` of commission
        and slippage. A target that cannot clear ``tp_cost_mult`` of it means the
        edge is real but too thin for this venue right now - the correct trade is
        none. Returns True when the book should be left alone.
        """
        cost = snapshot.spread + self.cfg.cost_extra_ticks * self.tick_size
        target = self.cfg.tp_sigma_mult * sigma
        if target >= self.cfg.tp_cost_mult * cost:
            return False
        self.blocked_code = "cost"
        self.blocked_reason = (
            f"target {target / self.tick_size:.0f}t under "
            f"{self.cfg.tp_cost_mult:.1f}x round-trip cost {cost / self.tick_size:.0f}t "
            f"(σ {sigma / self.tick_size:.0f}t over {self.cfg.vol_horizon_s:.0f}s, "
            f"spread {snapshot.spread / self.tick_size:.0f}t)"
        )
        return True

    def _bracket(self, snapshot: BookSnapshot, side: Side, sigma: float) -> tuple[float, float] | None:
        """Stop and target in price terms, both out of the same σ, or None.

        The target is the move the trade is trying to catch (already cost-checked).
        The stop is the brake outside the noise: σ wide, never inside
        ``sl_spread_mult`` spreads, never inside the depth that would have to be
        eaten on the losing side.

        When those floors put the stop wider than the target the trade risks more
        than it can make, and no target survives that: the answer is none, exactly
        as for a target that cannot pay the spread.
        """
        target = self.cfg.tp_sigma_mult * sigma
        stop = max(
            self.cfg.sl_sigma_mult * sigma,
            self.cfg.sl_spread_mult * snapshot.spread,
            self._depth_distance(snapshot, side),
        )
        if stop > target:
            self.blocked_code = "risk"
            self.blocked_reason = (
                f"stop {stop / self.tick_size:.0f}t wider than target "
                f"{target / self.tick_size:.0f}t: spread or book depth, not σ, "
                f"would set the risk"
            )
            return None
        return stop, target

    # -- trend ---------------------------------------------------------------------
    def _measure_trend(self, now: datetime) -> _Trend:
        lookback = self.cfg.trend_lookback_s
        if lookback <= 0 or not self._path:
            return _Trend("warmup", 0.0, 0.0, None, "off", None)
        cutoff = now.timestamp() - lookback
        window = [(ts.timestamp(), price) for ts, price in self._path if ts.timestamp() >= cutoff]
        smooth = getattr(self.cfg, "trend_smooth_s", 0.0)
        if smooth and smooth > 0:
            window = self._bucket_prices(window, smooth)
        flow_bias = self._flow_bias(now)
        # The window must actually span the lookback: a slope over 3s of data
        # is not a 60s trend.
        span = window[-1][0] - window[0][0] if len(window) > 1 else 0.0
        covered = lookback * _SPAN_COVERAGE
        if span < covered or len(window) < max(3, self.cfg.trend_min_samples):
            return _Trend("warmup", 0.0, 0.0, None, "off", flow_bias)
        slope, t_stat, net, _span = self._regression(window)
        move_ticks = net / self.tick_size
        direction = 0
        if abs(t_stat) >= self.cfg.trend_min_t and abs(move_ticks) >= self.cfg.trend_min_ticks:
            direction = 1 if t_stat > 0 else -1
            if (slope > 0) != (direction > 0):
                # The fitted slop and the net drift disagree: not a clean trend.
                direction = 0
        state = "up" if direction > 0 else "down" if direction < 0 else "flat"
        return _Trend(
            state=state,
            slope_ticks_s=slope / self.tick_size,
            t_stat=t_stat,
            move_ticks=move_ticks,
            fast_state=self._fast_state(now),
            flow_bias=flow_bias,
        )

    def _measure_tape(self, now: datetime) -> _Tape:
        """Slope of the executed-price path over the lookback, as the book's check.

        Prints sit at the bid or the ask, so in a quiet minute a raw print series
        is a sawtooth around a flat mid; 1s VWAP buckets damp that. If the window
        holds fewer distinct buckets than ``trend_tape_min_prices`` the regression
        has no meaningful step variance, so the tape abstains instead of claiming
        a perfect line.
        """
        lookback = self.cfg.trend_lookback_s
        if lookback <= 0 or not self._tape:
            return _Tape("unknown", None, None)
        cutoff = now.timestamp() - lookback
        window = [(ts.timestamp(), price) for ts, price in self._tape if ts.timestamp() >= cutoff]
        if len(window) < max(3, self.cfg.trend_min_samples):
            return _Tape("unknown", None, None)
        span = window[-1][0] - window[0][0]
        if span < lookback * _SPAN_COVERAGE:
            return _Tape("unknown", None, None)
        if len({round(price, 3) for _, price in window}) < max(2, self.cfg.trend_tape_min_prices):
            return _Tape("unknown", None, None)
        slope, t_stat, net, _span = self._regression(window)
        move_ticks = net / self.tick_size
        direction = 0
        if abs(t_stat) >= self.cfg.trend_min_t and abs(move_ticks) >= self.cfg.trend_min_ticks:
            direction = 1 if t_stat > 0 else -1
            if (slope > 0) != (direction > 0):
                direction = 0
        state = "up" if direction > 0 else "down" if direction < 0 else "flat"
        return _Tape(state, t_stat, move_ticks)

    def _fast_state(self, now: datetime) -> str:
        """Direction of the short window, used to veto a turning tape."""
        fast = self.cfg.trend_fast_s
        if fast <= 0 or fast >= self.cfg.trend_lookback_s:
            return "off"
        cutoff = now.timestamp() - fast
        window = [(ts.timestamp(), price) for ts, price in self._path if ts.timestamp() >= cutoff]
        smooth = getattr(self.cfg, "trend_smooth_s", 0.0)
        if smooth and smooth > 0:
            window = self._bucket_prices(window, smooth)
        if len(window) < max(3, self.cfg.trend_min_samples // 2):
            return "off"
        slope, t_stat, _, _span = self._regression(window)
        if abs(t_stat) < self.cfg.trend_min_t:
            return "flat"
        return "up" if slope > 0 else "down"

    def _flow_bias(self, now: datetime) -> float | None:
        """Taker buy minus sell volume over the lookback, as a share of turnover.

        ``None`` when the feed publishes no trade prints (or the window is too
        short), so a venue without aggTrades never blocks entries.
        """
        if not self._cvd:
            return None
        lookback = self.cfg.trend_lookback_s
        cutoff = now.timestamp() - lookback
        window = [row for row in self._cvd if row[0].timestamp() >= cutoff]
        if not window:
            return None
        before = [row for row in self._cvd if row[0].timestamp() <= cutoff]
        # Prefer a baseline older than the window so flow and slope cover the same
        # span. When there is none (startup, or the cookie-cutter case of the
        # slope window starting just inside the lookback - see _SPAN_COVERAGE),
        # measure from the window's own first print rather than reporting "no
        # prints": returning None there silently dropped the flow veto for the
        # first lookback of a session.
        base = before[-1] if before else window[0]
        if now.timestamp() - base[0].timestamp() < lookback * _SPAN_COVERAGE:
            return None
        base_cvd, base_volume = base[1], base[2]
        cvd_now, volume_now = window[-1][1], window[-1][2]
        volume = volume_now - base_volume
        if volume <= 0:
            return 0.0
        return max(-1.0, min(1.0, (cvd_now - base_cvd) / volume))

    def _recent_flow_bias(self, now: datetime, window_s: float) -> float | None:
        """Taker flow bias over a short recent window, for toxicity detection.

        ``None`` when there are no prints or the window is too short to say
        anything, so a quiet or print-less venue never blocks.
        """
        if not self._cvd or window_s <= 0:
            return None
        cutoff = now.timestamp() - window_s
        rows = [r for r in self._cvd if r[0].timestamp() >= cutoff]
        if not rows:
            return None
        before = [r for r in self._cvd if r[0].timestamp() <= cutoff]
        base = before[-1] if before else rows[0]
        span = now.timestamp() - base[0].timestamp()
        if span < max(1.0, window_s * 0.5):
            return None
        volume = rows[-1][2] - base[2]
        if volume <= 0:
            return 0.0
        return max(-1.0, min(1.0, (rows[-1][1] - base[1]) / volume))

    @staticmethod
    def _regression(points: list[tuple[float, float]]) -> tuple[float, float, float, float]:
        """Least-squares ``price = a + b*t`` over ``(t_seconds, price)``.

        Returns ``(slope, t_stat, net_move, span)``. ``t_stat`` is the slope
        divided by its standard error: a big move that happened as one jump
        inside a quiet window has a poor fit and does not pass.
        """
        n = len(points)
        if n < 3:
            return 0.0, 0.0, 0.0, 0.0
        t0 = points[0][0]
        xs = [t - t0 for t, _ in points]
        ys = [price for _, price in points]
        span = xs[-1] - xs[0]
        if span <= 0:
            return 0.0, 0.0, 0.0, 0.0
        mean_x = sum(xs) / n
        mean_y = sum(ys) / n
        sxx = sum((x - mean_x) ** 2 for x in xs)
        if sxx <= 0:
            return 0.0, 0.0, 0.0, span
        sxy = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
        slope = sxy / sxx
        net = ys[-1] - ys[0]
        # Significance comes from the *increments*, not the fit's residuals.
        # Residuals assume independent errors; a price is a random walk, so on
        # chop the residual standard error shrinks with n and the t-stat is
        # inflated by ~sqrt(n) - the classic spurious regression. That made a
        # flat tape read as 'up' 86% of the time and generated hundreds of
        # counter-noise entries. Comparing the net move with the wander of a
        # random walk with the same step volatility gives t ~ N(0, 1) on a
        # driftless tape, which is the honest answer.
        steps = [ys[i + 1] - ys[i] for i in range(n - 1)]
        mean_step = sum(steps) / len(steps)
        var_step = sum((s - mean_step) ** 2 for s in steps) / len(steps)
        if var_step <= 0:
            # A perfectly straight line: the slop is exact.
            t_stat = 0.0 if net == 0 else (inf if net > 0 else -inf)
            return slope, t_stat, net, span
        return slope, net / sqrt(var_step * (n - 1)), net, span

    @staticmethod
    def _bucket_prices(points: list[tuple[float, float]], bucket_s: float) -> list[tuple[float, float]]:
        """Average the microprice into ``bucket_s`` second buckets to kill tick chatter."""
        if bucket_s <= 0 or not points:
            return points
        buckets: dict[int, list[float]] = {}
        for ts, price in points:
            key = int(ts // bucket_s)
            buckets.setdefault(key, []).append(price)
        return [(key * bucket_s, sum(prices) / len(prices)) for key, prices in sorted(buckets.items())]

    def _momentum_veto(self, side: Side, now: datetime) -> tuple[str, str] | None:
        """Is the book still moving the way that produced this score?

        A 60s trend says nothing about the next 10s, and the score is a snapshot:
        one heavy side lifts it, the same side being pulled a second later drops
        it. Those are the fills that closed at the touch a few seconds later. The
        check here is continuation, not strength: the microprice must have
        travelled ``entry_momentum_min_ticks`` in the trade's direction over
        ``entry_momentum_s``, and the score must not have faded meanwhile.
        """
        window = self.cfg.entry_momentum_s
        cutoff = now.timestamp() - window
        path = [(ts.timestamp(), price) for ts, price in self._path if ts.timestamp() >= cutoff]
        if len(path) < 3 or path[-1][0] - path[0][0] < window * _SPAN_COVERAGE:
            return "momentum", f"momentum warmup (no {window:.0f}s microprice move yet)"
        move_ticks = (path[-1][1] - path[0][1]) / self.tick_size * side.sign
        if move_ticks < self.cfg.entry_momentum_min_ticks:
            return "momentum", (
                f"microprice {move_ticks:+.0f}t over {window:.0f}s, want "
                f"{self.cfg.entry_momentum_min_ticks:.0f}t with a {side.value.lower()}"
            )
        scores = [(ts.timestamp(), value) for ts, value in self._score_path if ts.timestamp() >= cutoff]
        if len(scores) >= 2:
            fade = (scores[-1][1] - scores[0][1]) * side.sign
            if fade < -_MOMENTUM_SCORE_SLACK:
                return "momentum", (
                    f"score fading {scores[0][1]:+.2f} -> {scores[-1][1]:+.2f} over "
                    f"{window:.0f}s"
                )
        return None

    def rolling_reversal_lost(
        self,
        side: Side,
        now: datetime,
        window_s: float,
        r_threshold: float,
        flip_rate_threshold: float,
    ) -> bool:
        """Is the recent microprice path moving against ``side``?

        Two independent reads: the Pearson R of price vs time over the window
        (a negative R*side.sign means the path is drifting against the
        position) and the flip rate (how many consecutive steps change sign
        against the position). Either one firing counts as a reversal. Returns
        False when the window cannot answer yet, so a fresh trade is never cut
        on missing data.
        """
        if window_s <= 0 or not self._path:
            return False
        cutoff = now.timestamp() - window_s
        window = [(ts.timestamp(), price) for ts, price in self._path if ts.timestamp() >= cutoff]
        if len(window) < 5:
            return False
        span = window[-1][0] - window[0][0]
        if span < window_s * _SPAN_COVERAGE:
            return False
        xs = [p[0] for p in window]
        ys = [p[1] for p in window]
        n = len(xs)
        mean_x = sum(xs) / n
        mean_y = sum(ys) / n
        sxx = sum((x - mean_x) ** 2 for x in xs)
        syy = sum((y - mean_y) ** 2 for y in ys)
        sxy = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
        if sxx <= 0 or syy <= 0:
            r = 0.0
        else:
            r = sxy / math.sqrt(sxx * syy)
        # R oriented so a positive value means "with the position".
        r_with = r * side.sign
        if r_with < -abs(r_threshold):
            return True
        steps = [ys[i + 1] - ys[i] for i in range(n - 1)]
        if len(steps) < 2:
            return False
        against = sum(1 for s in steps if s * side.sign < 0)
        flip_rate = against / len(steps)
        return flip_rate >= flip_rate_threshold

    def _trend_veto(self, side: Side, now: datetime) -> tuple[str, str] | None:
        """Why the measured trend forbids this side, or ``None`` to allow it."""
        trend = self._trend
        lookback = self.cfg.trend_lookback_s
        # Warmup gets its own code: sharing "trend" with the measured vetoes hid
        # every later transition from the journal, so a running gate still read
        # as "warming up" in the skip log.
        if trend.state == "warmup":
            return "warmup", f"trend warmup (no {lookback:.0f}s slope measured yet)"
        if trend.state not in ("up", "down"):
            return "trend", f"trend {trend.state} (no {lookback:.0f}s slope above noise)"
        want = "up" if side is Side.BUY else "down"
        if trend.state != want:
            return "trend", f"trend {trend.state} against a {side.value.lower()}"
        if trend.fast_state in ("up", "down") and trend.fast_state != trend.state:
            return "trend", (
                f"{trend.state} over {lookback:.0f}s but {trend.fast_state} over "
                f"{self.cfg.trend_fast_s:.0f}s"
            )
        if (
            self.cfg.trend_use_flow
            and trend.flow_bias is not None
            and trend.flow_bias * side.sign < -self.cfg.trend_flow_min
        ):
            return "flow", (
                f"taker flow {trend.flow_bias:+.2f} against a {side.value.lower()} "
                f"(limit {self.cfg.trend_flow_min:.2f})"
            )
        persist_s = getattr(self.cfg, "trend_flow_persist_s", 0.0)
        persist_min = getattr(self.cfg, "trend_flow_persist_min", 0.10)
        if self.cfg.trend_use_flow and persist_s > 0:
            recent = self._recent_flow_bias(now, persist_s)
            if recent is not None and recent * side.sign < persist_min:
                return "flow", (
                    f"flow not persisting {recent:+.2f} over {persist_s:.0f}s "
                    f"(need {persist_min:.2f}) for a {side.value.lower()}"
                )
        tape = self._tape_trend
        if self.cfg.trend_use_tape and tape.state in ("up", "down") and tape.state != trend.state:
            # The book says one thing and the prints (where price actually went)
            # another. The tape is the reality check; it never creates a trend.
            return "tape", (
                f"tape {tape.state} over {lookback:.0f}s against the book's "
                f"{trend.state} for a {side.value.lower()}"
            )
        return None

    def _liquidity_vacuum(self, side: Side) -> bool:
        """Is the side we are trading into thin (a vacuum)?

        A thin opposing book means price can move fast that way. For a BUY the
        ask side (above) must be materially thinner than the bid side.
        """
        if not self._book_history:
            return False
        _ts, _bp, _ap, _bs, _as, bid_depth, ask_depth = self._book_history[-1]
        ratio = max(0.01, self.cfg.vacuum_ratio)
        if side is Side.BUY:
            if bid_depth <= 0:
                return False
            return ask_depth < bid_depth * ratio
        if ask_depth <= 0:
            return False
        return bid_depth < ask_depth * ratio

    def _sweep_detected(self, side: Side, now: datetime) -> bool:
        """Did aggressive flow eat several ticks on the entry side recently?

        A sweep is a fast multi-tick move of the touch price in the trade's
        direction over ``sweep_window_s``, with the touch size shrinking.
        """
        window = getattr(self.cfg, "sweep_window_s", 0.0)
        if window <= 0:
            return True
        cutoff = now.timestamp() - window
        rows = [r for r in self._book_history if r[0].timestamp() >= cutoff]
        if len(rows) < 2:
            return True  # not enough history: never veto on missing data
        span = rows[-1][0].timestamp() - rows[0][0].timestamp()
        if span < window * 0.5:
            return True  # not enough span: never veto on missing data
        tick = self.tick_size
        min_ticks = getattr(self.cfg, "sweep_min_ticks", 0.0)
        if side is Side.BUY:
            move_ticks = (rows[-1][2] - rows[0][2]) / tick  # ask price up
        else:
            move_ticks = (rows[0][1] - rows[-1][1]) / tick  # bid price down
        return move_ticks >= min_ticks

    def _cooldown_elapsed(self, now: datetime) -> bool:
        if self._last_signal_ts is None:
            return True
        return (now - self._last_signal_ts).total_seconds() >= self.cfg.cooldown_s
