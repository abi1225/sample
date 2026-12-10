"""The event loop: feed -> strategy -> risk -> broker, plus dashboard state."""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

from bot.config import Config, SymbolConfig
from bot.execution.base import Broker, ClosedTrade, OpenPosition
from bot.feeds.base import BookFeed
from bot.journal import Journal
from bot.models import BookSnapshot, Side
from bot.risk import RiskLimits, RiskManager, parse_trade_days
from bot.state import LiveState
from bot.strategy.imbalance import ImbalanceStrategy
from bot.tradelog import (
    TradeLog,
    TradeRecord,
    closed_trade_history,
    details_path,
    hour_ist,
    session_label,
    weekday_ist,
)

log = logging.getLogger("bot.engine")


def _iso(moment: datetime | None) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="milliseconds") if moment else ""


def _reason_key(raw: str) -> str:
    """'Max hold' -> 'max_hold', so exit reasons group cleanly in the log."""
    return (raw or "").strip().lower().replace("-", "_").replace(" ", "_")


def risk_limits(config: Config, spec: SymbolConfig | None = None) -> RiskLimits:
    """The gates the engine enforces, built from the (possibly overridden) config."""
    r = config.risk
    m = config.martingale
    s = spec or config.symbol
    return RiskLimits(
        risk_per_trade_pct=r.risk_per_trade_pct,
        max_daily_loss_pct=r.max_daily_loss_pct,
        max_daily_trades=r.max_daily_trades,
        max_open_positions=r.max_open_positions,
        max_spread_ticks=config.signal.max_spread_ticks,
        cooldown_after_loss_s=r.cooldown_after_loss_s,
        cooldown_after_trade_s=r.cooldown_after_trade_s,
        trade_days=parse_trade_days(r.trade_days),
        session_start_utc=r.session_start_utc,
        session_end_utc=r.session_end_utc,
        min_lot=s.min_lot,
        max_lot=s.max_lot,
        lot_step=s.lot_step,
        fixed_lots=r.fixed_lots,
        martingale_enabled=m.enabled,
        martingale_multiplier=m.multiplier,
        martingale_max_steps=m.max_steps,
    )


def build_risk_manager(config: Config, spec: SymbolConfig | None = None) -> RiskManager:
    s = spec or config.symbol
    return RiskManager(risk_limits(config, s), value_per_price_unit=s.value_per_price_unit)


def _position_view(positions: list[OpenPosition]) -> dict:
    """One card for the whole basket: same side, so lots and entry can be blended."""
    first = positions[0]
    lots = sum(p.lots for p in positions)
    entry = sum(p.entry_price * p.lots for p in positions) / lots if lots > 0 else first.entry_price
    return {
        "side": first.side.value,
        "lots": round(lots, 8),
        "entry": entry,
        "sl": first.sl,
        "tp": first.tp,
        "profit": sum(p.profit for p in positions),
        "count": len(positions),
    }


def _level_text(price: float | None, enabled: bool) -> str:
    """A bracket level for the event feed: 'off' when that bracket is disabled."""
    if not enabled:
        return "off"
    return f"{price or 0.0:.2f}"


class Engine:
    def __init__(
        self,
        config: Config,
        feed: BookFeed,
        broker: Broker,
        strategy: ImbalanceStrategy | None = None,
        risk: RiskManager | None = None,
        journal: Journal | None = None,
        details: TradeLog | None = None,
        state: LiveState | None = None,
        stop_event: threading.Event | None = None,
    ) -> None:
        self.config = config
        self.feed = feed
        self.broker = broker
        self.strategy = strategy or ImbalanceStrategy(config.signal, config.symbol.tick_size)
        self._risk_injected = risk is not None
        self.risk = risk or build_risk_manager(config)
        self.journal = journal or Journal(config.logging.trade_log)
        self.details = details or TradeLog(details_path(config.logging.trade_log))
        self.state = state or LiveState()
        self._stop = stop_event or threading.Event()
        self._close_request = threading.Event()
        self._books = 0
        self._last_heartbeat = 0.0
        self._orders = 0
        self._opened_at: datetime | None = None
        self._blocked_reason: str | None = None
        # Last broker connection error, so a lost terminal is reported once.
        self._broker_error: str | None = None
        # Read-only MT5 quote used in paper mode so the dashboard's "MT5 price"
        # card shows the broker's own quote instead of the signal feed's mid.
        self._mt5_price_reader = None
        if self.config.execution.mode == "paper":
            try:
                from bot.mt5_price import Mt5PriceReader

                self._mt5_price_reader = Mt5PriceReader(self.config)
            except Exception:
                self._mt5_price_reader = None
        # Last strategy-level veto, so a transition is journalled once (not per book).
        self._strategy_block: str | None = None
        # Entry snapshot of the trade on the books, and what it did since.
        self._entry: dict[str, Any] | None = None
        self._exit_reason: str | None = None
        self._mfe = 0.0
        self._mae = 0.0
        #: Best price the open position could have exited at (bid for a long, ask
        #: for a short), the anchor the profit trail follows.
        self._best_exit: float | None = None
        #: High-water mark of the displayed trail PnL so it only ratchets up.
        self._trail_peak: float | None = None
        #: When the current book first satisfied the flip's conditions; used to
        #: require a turn to persist before closing (0 = no persistence needed).
        self._flip_armed_since: datetime | None = None
        self._last_book_ts: datetime | None = None
        #: Sidecar that carries the signal-side entry mid across process restarts,
        #: so an inherited position keeps the correct price space for its exits.
        self._sidecar_path = Path(self.config.logging.trade_log).with_name("open_position.json")

        self.state.configure(
            symbol=config.symbol.name,
            mode=config.execution.mode,
            feed=config.feed.type,
            risk=self._risk_view(),
        )

    def _risk_view(self) -> dict[str, Any]:
        limits = self.risk.limits
        return {
            "risk_per_trade_pct": limits.risk_per_trade_pct,
            "max_daily_loss_pct": limits.max_daily_loss_pct,
            "max_daily_trades": limits.max_daily_trades,
            "max_open_positions": limits.max_open_positions,
            "max_spread_ticks": limits.max_spread_ticks,
            "cooldown_after_loss_s": limits.cooldown_after_loss_s,
            "cooldown_after_trade_s": limits.cooldown_after_trade_s,
            "fixed_lots": limits.fixed_lots,
            "martingale_enabled": limits.martingale_enabled,
            "martingale_multiplier": limits.martingale_multiplier,
            "martingale_max_steps": limits.martingale_max_steps,
            "loss_streak": self.risk.loss_streak,
        }

    def _sync_instrument(self) -> None:
        """Adopt the broker's contract spec once connected.

        ``config.symbol`` describes the *signal* venue. The live broker replaces it
        with the terminal's tick value, lot step and min/max lot, which differ per
        broker and per account type - sizing must follow the account being traded.
        """
        spec = getattr(self.broker, "spec", None)
        if spec is None:
            return
        if not self._risk_injected:
            self.risk.apply_instrument(
                value_per_price_unit=spec.value_per_price_unit,
                min_lot=spec.min_lot,
                max_lot=spec.max_lot,
                lot_step=spec.lot_step,
            )
        self.state.configure(
            symbol=getattr(self.broker, "symbol_name", self.config.symbol.name),
            mode=self.config.execution.mode,
            feed=self.config.feed.type,
            risk=self._risk_view(),
        )
        log.info(
            "instrument: %s tick_value=%.4f value_per_price_unit=%.2f lots %.2f-%.2f step %.2f",
            getattr(self.broker, "symbol_name", self.config.symbol.name),
            spec.tick_value,
            self.risk.value_per_price_unit,
            self.risk.min_lot,
            self.risk.max_lot,
            self.risk.lot_step,
        )
        if self.risk.limits.fixed_lots > 0:
            log.info("sizing: fixed %.2f lots per order", self.risk.limits.fixed_lots)
        else:
            log.info(
                "sizing: %.2f%% of equity per trade (risk-based)",
                self.config.risk.risk_per_trade_pct,
            )

    # -- lifecycle -----------------------------------------------------------------
    def _seed_day(self) -> None:
        """Give the risk manager the trades this day already closed.

        The detail log outlives the process, so it is what the daily counters are
        rebuilt from: without it a restart (or the dashboard's Stop/Start) reset
        ``max_daily_trades`` to zero, and the cap could be spent twice in a day.
        """
        try:
            rows = closed_trade_history(self.details.path)
        except Exception as exc:  # a broken log must never block a start
            log.debug("could not seed the day from %s: %s", self.details.path, exc)
            return
        if rows:
            self.risk.seed_history(rows)
            log.info(
                "risk: %d closed trade(s) in the log, %d today, realised %+.2f",
                len(rows),
                self.risk.trades_today,
                self.risk.realised_pnl,
            )

    def run(self) -> None:
        self.broker.connect()
        self._sync_instrument()
        self._seed_day()
        self._restore_open_position()
        self.state.set_running(True)
        try:
            starting_equity = f"{self.broker.equity():.2f}"
        except Exception as exc:  # a slow terminal must not abort the start
            starting_equity = f"n/a ({exc})"
        log.info(
            "starting: feed=%s symbol=%s mode=%s risk=%.2f%%/trade equity=%s",
            self.config.feed.type,
            self.config.symbol.name,
            self.config.execution.mode,
            self.config.risk.risk_per_trade_pct,
            starting_equity,
        )
        if not self.config.signal.use_sl:
            log.warning(
                "stop loss disabled: the position exits on a book flip%s; "
                "floating loss is not capped",
                "" if self.config.signal.max_hold_s <= 0 else " / max hold",
            )
        try:
            for snapshot in self.feed.stream():
                if self._stop.is_set():
                    log.info("stop requested")
                    break
                self._on_book(snapshot)
        except KeyboardInterrupt:
            log.info("interrupted by user")
        except Exception as exc:
            self.state.set_error(str(exc))
            raise
        finally:
            # Read the account before shutdown: afterwards the MT5 handle is gone, and
            # asking it for equity used to crash the thread and hide the real reason
            # the engine stopped.
            equity_at_exit: float | None = None
            try:
                open_positions = self.broker.open_positions()
                if open_positions:
                    log.warning("%d position(s) still open at shutdown", len(open_positions))
                equity_at_exit = self.broker.equity()
            except Exception as exc:
                log.debug("broker unavailable at shutdown: %s", exc)
            finally:
                self.feed.close()
                self.broker.shutdown()
                _reader = getattr(self, "_mt5_price_reader", None)
                if _reader is not None:
                    try:
                        _reader.shutdown()
                    except Exception:
                        pass
                self.journal.close()
                self.details.close()
                self.state.set_running(False)
                log.info(
                    "stopped: books=%d orders=%d realised_pnl=%.2f equity=%s",
                    self._books,
                    self._orders,
                    self.risk.realised_pnl,
                    "n/a" if equity_at_exit is None else f"{equity_at_exit:.2f}",
                )

    def stop(self) -> None:
        self._stop.set()

    def request_close_all(self) -> None:
        """Ask the loop to flatten on the next book update (dashboard button)."""
        self._close_request.set()

    def apply_limits(self, config: Config) -> None:
        """Adopt new risk gates on a running engine (Settings tab).

        Counters, the day's P&L and the broker's lot ladder are all kept; only the
        thresholds change. Signal and execution settings still need a restart.
        """
        limits = risk_limits(config)
        limits = replace(
            limits,
            min_lot=self.risk.min_lot,
            max_lot=self.risk.max_lot,
            lot_step=self.risk.lot_step,
        )
        self.risk.update_limits(limits)
        self.state.configure(
            symbol=self.config.symbol.name,
            mode=self.config.execution.mode,
            feed=self.config.feed.type,
            risk=self._risk_view(),
        )
        log.info(
            "risk limits updated: %d trades/day, %d positions, %.2f%%/trade, martingale %s",
            limits.max_daily_trades,
            limits.max_open_positions,
            limits.risk_per_trade_pct,
            "on" if limits.martingale_enabled else "off",
        )

    def set_fixed_lots(self, lots: float) -> None:
        """Change the lot size of a running engine without rebuilding the feed."""
        value = max(0.0, float(lots))
        self.risk.limits = replace(self.risk.limits, fixed_lots=value)
        self.state.set_controls(fixed_lots=value)
        label = f"fixed {value:g} lots" if value > 0 else "auto (risk-based)"
        self.state.add_event("SIZING", f"lot size \u2192 {label}", "changed from the dashboard")
        log.info("sizing changed: %s", label)

    # -- per snapshot --------------------------------------------------------------
    def _on_book(self, snapshot: BookSnapshot) -> None:
        self._books += 1
        if self._books == 1:
            # Seed the day-start equity the loss budget is measured from, on the
            # feed's own clock, so the dashboard's risk card and the daily loss cap
            # are live from the first book instead of the first entry attempt.
            try:
                self.risk.start_day(self.broker.equity(), when=snapshot.ts)
            except Exception as exc:
                log.debug("could not seed the day-start equity: %s", exc)
        self.broker.on_book(snapshot)
        # Score before collecting closures: a bracket that filled inside on_book()
        # should be logged against the book that filled it, not the one before.
        signal = self.strategy.on_book(snapshot)
        self._note_strategy_block(snapshot, signal)
        # Periodic heartbeat so a quiet (no-trade) run is still visibly alive.
        import time as _t
        now_ts = _t.monotonic()
        if now_ts - self._last_heartbeat >= 30.0:
            self._last_heartbeat = now_ts
            log.info(
                "heartbeat: books=%d orders=%d last_skip=%s",
                self._books,
                self._orders,
                self._blocked_reason or "none",
            )

        if self._close_request.is_set():
            self._close_request.clear()
            closed = self.broker.close_all("manual")
            if closed:
                self._exit_reason = "manual"
                self._opened_at = None
                self.state.add_event("CLOSE", f"manual close: {closed} position(s)", "dashboard request")
                log.info("manual close: %d position(s)", closed)
            else:
                self.state.add_event("CLOSE", "manual close: nothing open", "")

        closed_any = False
        for trade in self._closed_trades():
            closed_any = True
            self.risk.on_position_closed(trade.pnl, when=snapshot.ts)
            self.journal.trade_closed(trade.pnl)
            record = self._trade_record(trade, snapshot)
            self.details.record(record)
            self.state.add_event(
                "CLOSED",
                f"{trade.pnl:+.2f}",
                f"{record.exit_reason} · {record.hold_s:.0f}s · realised today {self.risk.realised_pnl:+.2f}",
            )
            log.info(
                "position closed pnl=%+.2f reason=%s held=%.0fs realised_today=%+.2f",
                trade.pnl,
                record.exit_reason,
                record.hold_s,
                self.risk.realised_pnl,
            )
        if closed_any:
            self._opened_at = None
            self._entry = None
            self._exit_reason = None
            self._mfe = self._mae = 0.0
            self._best_exit = None
            self._trail_peak = None
            self._flip_armed_since = None
            self._clear_open_position()

        positions = self.broker.open_positions()

        if positions:
            floating = sum(p.profit for p in positions)
            self._mfe = max(self._mfe, floating)
            self._mae = min(self._mae, floating)
            self._maybe_flatten(snapshot, positions)
            # Stacking only happens when the cap explicitly allows it (>1 or unlimited).
            remaining = self.broker.open_positions()
            if remaining and signal is not None and self.risk.limits.max_open_positions != 1:
                self._try_enter(snapshot, signal, remaining)
        elif signal is not None:
            self._try_enter(snapshot, signal, [])

        self._last_book_ts = snapshot.ts
        self._publish(snapshot, self.broker.open_positions())

    def _note_strategy_block(self, snapshot: BookSnapshot, signal) -> None:
        """Journal why the strategy stayed out, once per change of gate.

        Without this the strategy's vetoes are invisible: the log only showed risk
        rejections, so a filter that was never firing looked identical to one that
        was working.
        """
        reason = getattr(self.strategy, "blocked_reason", None)
        if signal is not None:
            self._strategy_block = None
            return
        # De-duplicate on the stable gate id: the human text changes per book.
        code = getattr(self.strategy, "blocked_code", None) or reason
        if reason is None or code == self._strategy_block:
            return
        self._strategy_block = code
        score = getattr(self.strategy, "score", 0.0)
        log.info("skip: %s (score %+.3f)", reason, score)
        self.journal.skipped(snapshot.ts, f"strategy: {reason}", score)
        self.state.add_event("SKIP", reason, f"score {score:+.2f}")

    def _try_enter(
        self, snapshot: BookSnapshot, signal, positions: list[OpenPosition]
    ) -> None:
        gap_limit = getattr(self.config.signal, "max_book_gap_s", 0.0)
        if gap_limit > 0 and self._last_book_ts is not None:
            gap = (snapshot.ts - self._last_book_ts).total_seconds()
            if gap > gap_limit:
                reason = f"feed gap {gap:.1f}s > {gap_limit:.1f}s"
                log.warning("feed gap %.1fs > %.1fs: skipping entry", gap, gap_limit)
                if reason != self._blocked_reason:
                    self.state.add_event("SKIP", reason, f"score {signal.score:+.2f}")
                    self._blocked_reason = reason
                self.journal.skipped(snapshot.ts, reason, signal.score)
                return
        if any(p.side is not signal.side for p in positions):
            reason = f"holding {positions[0].side.value} - no hedging"
            if reason != self._blocked_reason:
                self.state.add_event("SKIP", reason, f"score {signal.score:+.2f}")
                self._blocked_reason = reason
            return
        tradable, why = self.broker.is_tradable()
        if not tradable:
            reason = f"broker: {why}"
            if reason != self._blocked_reason:
                self.state.add_event("SKIP", reason, f"score {signal.score:+.2f}")
                self._blocked_reason = reason
            self.journal.skipped(snapshot.ts, reason, signal.score)
            return

        equity = self.broker.equity()
        # Gate on the spread you would pay to fill, not the one you signal on.
        exec_spread = self.broker.execution_spread_ticks(self.config.symbol.tick_size)
        spread_ticks = (
            exec_spread
            if exec_spread is not None
            else snapshot.spread_ticks(self.config.symbol.tick_size)
        )
        allowed, reason = self.risk.can_open(
            now=snapshot.ts,
            equity=equity,
            spread_ticks=spread_ticks,
            open_positions=len(positions),
        )
        if not allowed:
            if reason != self._blocked_reason:
                self.state.add_event("SKIP", reason, f"score {signal.score:+.2f}")
                log.debug("skip: %s", reason)
                self._blocked_reason = reason
            self.journal.skipped(snapshot.ts, reason, signal.score)
            return
        self._blocked_reason = None

        # The stop distance keeps sizing the position even when the bracket is off:
        # it is the risk unit the lot ladder and the trade log are built on.
        lots = self.risk.lot_size(equity, signal.sl_distance)
        if lots <= 0:
            self.journal.skipped(snapshot.ts, "lot size below broker minimum", signal.score)
            return

        use_sl = self.config.signal.use_sl
        use_tp = self.config.signal.use_tp
        result = self.broker.market_order(
            signal.side,
            lots,
            signal.sl_distance if use_sl else 0.0,
            signal.tp_distance if use_tp else 0.0,
        )
        self.journal.order(signal, result)
        self._orders += 1
        if result.ok:
            self._opened_at = snapshot.ts
            components = self.strategy.metrics
            # Everything the entry decision saw, kept for the trade log: without it a
            # losing row is just a number and there is nothing to tune against.
            self._entry = {
                "ts": snapshot.ts,
                "side": signal.side.value,
                "lots": lots,
                "price": result.price or signal.mid,
                "sl": result.sl or 0.0,
                "tp": result.tp or 0.0,
                "sl_distance": signal.sl_distance,
                "tp_distance": signal.tp_distance,
                "score": signal.score,
                "imbalance": components.get("imbalance", 0.0),
                "ofi": components.get("ofi", 0.0),
                "microprice": components.get("microprice", 0.0),
                "spread_ticks": spread_ticks,
                "mid": signal.mid,
                "volatility": self.strategy.volatility,
                "trend_delta": self.strategy.trend_delta,
                "reason": signal.reason,
                "equity": equity,
                "risk_amount": self.risk.risk_of(lots, signal.sl_distance),
                "loss_streak": self.risk.loss_streak,
                "trades_today": self.risk.trades_today,
            }
            self._mfe = self._mae = 0.0
            self._best_exit = None
            self._trail_peak = None
            self._exit_reason = None
            self._flip_armed_since = None
            self._save_open_position(result, self._entry)
            self.state.add_event(
                "OPEN",
                f"{signal.side.value} {lots:.2f} lots @ {result.price or 0.0:.2f}",
                f"sl {_level_text(result.sl, use_sl)} · tp {_level_text(result.tp, use_tp)} · score {signal.score:+.2f}",
            )
            log.info(
                "OPEN %s %.2f lots @ %.2f sl=%.2f tp=%.2f score=%+.3f",
                signal.side.value,
                lots,
                result.price or 0.0,
                result.sl or 0.0,
                result.tp or 0.0,
                signal.score,
            )
        else:
            self.state.add_event("REJECT", "order rejected", result.message or "")
            log.warning("order rejected: %s", result.message)

    def _maybe_flatten(self, snapshot: BookSnapshot, positions) -> None:
        position = positions[0]
        side: Side = position.side
        self._track_excursion(snapshot, side)
        # Fall back to the broker's open time so a restart does not lose the hold clock.
        opened = self._opened_at or position.opened_ts
        held = (snapshot.ts - opened).total_seconds() if opened is not None else None

        max_hold = self.config.signal.max_hold_s
        if max_hold > 0 and held is not None and held >= max_hold:
            if self.broker.close_all("max hold"):
                self._exit_reason = "max_hold"
                self.state.add_event("FLAT", f"{side.value} closed at max hold", f"held {held:.0f}s")
                log.info("FLAT %s at max hold held=%.0fs", side.value, held)
            return
        max_loss_r = getattr(self.config.signal, "max_loss_r", 0.0)
        if max_loss_r > 0:
            lr = self._loss_r(side, position, snapshot)
            if lr >= max_loss_r:
                if self.broker.close_all("max loss"):
                    self._exit_reason = "max_loss"
                    self.state.add_event("FLAT", f"{side.value} closed at max loss", f"{lr:.2f}R")
                    log.info("FLAT %s at max loss %.2fR", side.value, lr)
                return

        # Profit protection outranks every early exit and the minimum hold: it only
        # ever closes a trade that has already paid, and it closes it in profit.
        if self._protect_profit(snapshot, position):
            return
        # A negative ``held`` is clock skew (the snapshot is stamped slightly
        # before the fill was recorded) and must not be treated as "still inside
        # the minimum hold": that would block every early exit for a freshly
        # opened or inherited trade, including the book-flip safety net that a
        # no-stop position relies on.
        if held is not None and held >= 0 and held < self.config.signal.min_hold_s:
            return
        if self.config.signal.exit_on_flip:
            against = -side.sign * self.strategy.score
            # A trend reversal is a stronger reason to leave than a single hard
            # book: the 60s slope has actually turned against the position. It only
            # counts once the book has stopped supporting the trade (against >= 0),
            # so a position that is still being paid for is left to its target.
            trend_turned = False
            micro_turned = False
            rolling_turned = False
            trend = getattr(self.strategy, "_trend", None)
            state = getattr(trend, "state", None)
            fast_state = getattr(trend, "fast_state", None)
            if getattr(self.config.signal, "exit_on_trend_reversal", True):
                # Macro regime change: the lookback slope has actually turned
                # against the position. This is the primary trend exit.
                if side is Side.BUY and state == "down":
                    trend_turned = True
                elif side is Side.SELL and state == "up":
                    trend_turned = True
            if getattr(self.config.signal, "exit_on_micro_reversal", False):
                # Hybrid responsiveness: the 15s window has turned against the
                # position *while the macro regime still supports it*. This is
                # only a real micro reversal when flow or tape actually agrees
                # against the position - a slope flip with neutral flow is just
                # a pullback and must not close the trade.
                if side is Side.BUY and state == "up" and fast_state == "down":
                    micro_turned = True
                elif side is Side.SELL and state == "down" and fast_state == "up":
                    micro_turned = True
                if micro_turned and not self._micro_confirmed(side):
                    micro_turned = False
            if getattr(self.config.signal, "exit_on_rolling_r", False):
                rolling_turned = self.strategy.rolling_reversal_lost(
                    side,
                    snapshot.ts,
                    self.config.signal.exit_rolling_r_window_s,
                    self.config.signal.exit_rolling_r_threshold,
                    self.config.signal.exit_rolling_r_flip_rate,
                )
            any_turned = trend_turned or micro_turned or rolling_turned
            # Only a trade that has not paid yet, and only once it is most of the
            # way to its stop: a winner is left to its target and the trail, and a
            # trade that is a hair under water is a normal pullback, not a failure.
            score_ok = against >= self.config.signal.exit_score
            if any_turned and against >= 0:
                score_ok = True
            depth_threshold = self.config.signal.exit_min_loss_r
            if trend_turned:
                depth_threshold = min(depth_threshold, self.config.signal.exit_trend_min_loss_r)
            if micro_turned:
                depth_threshold = min(depth_threshold, self.config.signal.exit_micro_min_loss_r)
            # A winner is no longer unconditionally protected: if the trend has
            # actually turned (macro or micro) the reversal is real and the trade
            # should be closed even in profit, so a move that runs to the TP and
            # then reverses does not have to wait for a loss. A mere score flip on
            # a profitable trade is still a pullback and stays blocked by the depth
            # guard below.
            in_profit = self._in_profit(side, position, snapshot)
            if in_profit and not (trend_turned or micro_turned or rolling_turned):
                depth_ok = False
            else:
                depth_ok = self._loss_r(side, position, snapshot) >= depth_threshold
            conditions_met = (
                score_ok
                and depth_ok
            )
            if conditions_met:
                # Tape confirmation: a book that says "turn" while taker prints
                # still agree with the position is a likely spoof. Holding is
                # cheaper than exiting into it; when no tape exists we never block.
                if self.config.signal.exit_flip_require_tape:
                    tape_ok = self._flip_tape_agrees(side, snapshot)
                    if not tape_ok:
                        self._flip_armed_since = None
                        # fall through to the decay check below
                        conditions_met = False
                if conditions_met:
                    # Persistence: a single hard book is a wick, not a turn. The
                    # clock only arms on the first qualifying book and the close
                    # waits until the turn has held, so a pullback that reverses
                    # in a second never closes the trade.
                    confirm = self.config.signal.exit_flip_confirm_s
                    if confirm > 0:
                        if self._flip_armed_since is None:
                            self._flip_armed_since = snapshot.ts
                            self.state.add_event(
                                "FLIP",
                                f"{side.value} flip armed",
                                f"score {self.strategy.score:+.2f}, holding {confirm:.0f}s",
                            )
                            return
                        held = (snapshot.ts - self._flip_armed_since).total_seconds()
                        if held < confirm:
                            return
                    if self.broker.close_all("imbalance flip"):
                        self._exit_reason = "imbalance_flip"
                        self._flip_armed_since = None
                        self.state.add_event(
                            "FLAT", f"{side.value} closed on flip", f"score {self.strategy.score:+.2f}"
                        )
                        log.info("FLAT %s on imbalance flip score=%+.3f", side.value, self.strategy.score)
                    return
            # Conditions no longer hold: disarm so a later turn starts fresh.
            self._flip_armed_since = None

    @staticmethod
    def _exit_price(snapshot: BookSnapshot, side: Side) -> float:
        """The price a close would fill at: you sell a long at the bid, buy back a short at the ask."""
        return snapshot.bids[0].price if side is Side.BUY else snapshot.asks[0].price

    def _signal_entry_price(self, position) -> float:
        """The entry anchor in the *signal* venue's price space.

        The exit decisions (trail, flip) are driven by the signal book
        (Binance XAUUSDT), so every price they compare has to live in that same
        space. The broker's fill (``position.entry_price``) is quoted in the
        execution venue's space (MT5 XAUUSD), which can sit a few dollars away
        from the signal mid: mixing the two inflates the apparent run and breaks
        the trail and the early exits. ``self._entry['mid']`` is the signal mid
        captured at entry, so it is the right anchor; the broker fill is kept for
        brackets and P&L.
        """
        entry = self._entry
        if entry is not None:
            mid = entry.get("mid")
            if mid and float(mid) > 0:
                return float(mid)
        return position.entry_price

    def _in_profit(self, side: Side, position, snapshot: BookSnapshot) -> bool:
        """Is the position worth more than it cost at the price it would exit at?"""
        exit_price = snapshot.bids[0].price if side is Side.BUY else snapshot.asks[0].price
        return side.sign * (exit_price - self._signal_entry_price(position)) > 0

    def _track_excursion(self, snapshot: BookSnapshot, side: Side) -> None:
        """Remember the best exit price the open trade has printed."""
        exit_price = self._exit_price(snapshot, side)
        if self._best_exit is None or side.sign * (exit_price - self._best_exit) > 0:
            self._best_exit = exit_price

    def _loss_r(self, side: Side, position, snapshot: BookSnapshot) -> float:
        """How deep the position is, in risk units (the stop distance it was sized on).

        Falls back to the distance the broker holds between the fill and its stop
        when this process did not see the entry (a restart mid-trade). With no risk
        unit at all it answers 0.0, which the early exits read as "not deep enough":
        a position whose risk is unknown is left to its bracket rather than cut.
        """
        entry = self._normalize_entry(self._entry)
        risk = float(entry["sl_distance"]) if entry is not None else 0.0
        if risk <= 0 and position.sl > 0:
            risk = abs(position.entry_price - position.sl)
        if risk <= 0:
            # No risk unit we can measure: a stop was never sent (use_sl = false)
            # and this process did not see the entry, so there is no bracket left
            # to protect the position and no σ-distance to compare against. Leaving
            # the depth guard at 0 would make the flip exit unreachable for exactly
            # the trades that need it (no stop, deep loss, possibly inherited from
            # a previous process). Treat the position as already past the guard so
            # the score threshold is what decides whether to cut it; a trade that
            # still has a broker stop keeps the old behaviour of 0.0 and is left
            # to that bracket.
            if position.sl <= 0:
                return 999.0
            return 0.0
        against = -side.sign * (self._exit_price(snapshot, side) - self._signal_entry_price(position))
        return max(0.0, against) / risk

    def _protect_profit(self, snapshot: BookSnapshot, position) -> bool:
        """Give a winner back part of its run, never the whole trade.

        The brackets alone hand a trade that ran to within a tick of the target all
        the way back to the stop: -1R on a move that was +1.4R a minute earlier,
        which is exactly the loss that undoes several wins. So once the position
        has run ``trail_start_r`` risk units, the floor follows the best price it
        has printed, ``trail_r`` risk units behind it. The floor only ratchets up,
        and with ``trail_r`` under ``trail_start_r`` the first floor sits above the
        fill (the difference between them, by default 0.15R), so a trade that ever
        got that far can only close green.

        The resting stop sent with the order stays where it is: this is an
        engine-side market close taken on the first book that trades back through
        the floor, and the broker's stop remains the backstop if the loop is not
        running (terminal down, feed stalled).
        """
        cfg = self.config.signal
        if cfg.trail_start_r <= 0 or cfg.trail_r <= 0:
            return False
        entry = self._normalize_entry(self._entry)
        if entry is None or self._best_exit is None:
            return False
        risk = float(entry["sl_distance"])
        if risk <= 0:
            return False
        side = position.side
        entry_price = self._signal_entry_price(position)
        run_r = side.sign * (self._best_exit - entry_price) / risk
        if run_r < cfg.trail_start_r:
            return False
        floor = self._best_exit - side.sign * cfg.trail_r * risk
        exit_price = self._exit_price(snapshot, side)
        if side.sign * (exit_price - floor) > 0:
            return False
        if not self.broker.close_all("trail"):
            return False
        self._exit_reason = "trail"
        locked_r = side.sign * (floor - entry_price) / risk
        self.state.add_event(
            "FLAT",
            f"{side.value} trailed out at {floor:.2f}",
            f"ran {run_r:+.2f}R, floor {locked_r:+.2f}R locked in",
        )
        log.info(
            "FLAT %s on trail ran=%.2fR floor=%.2f locked=%.2fR",
            side.value,
            run_r,
            floor,
            locked_r,
        )
        return True

    # -- trade log ---------------------------------------------------------------
    def _closed_trades(self) -> list[ClosedTrade]:
        """Closures with price and reason; bare PnL on brokers that only offer that."""
        collect = getattr(self.broker, "collect_closed", None)
        if collect is not None:
            return list(collect())
        return [
            ClosedTrade(
                ticket=None,
                side=Side.BUY,
                lots=0.0,
                entry_price=0.0,
                exit_price=0.0,
                pnl=pnl,
            )
            for pnl in self.broker.collect_closed_pnl()
        ]

    def _exit_reason_for(self, closed: ClosedTrade) -> str:
        """A bracket fill reported by the broker wins, then the engine's own flatten."""
        broker = _reason_key(closed.reason)
        if broker in ("stop_loss", "take_profit", "stop_out"):
            return broker
        if self._exit_reason:
            return self._exit_reason
        if broker:
            return broker
        entry = self._normalize_entry(self._entry)
        tick = self.config.symbol.tick_size or 0.01
        if entry is not None and closed.exit_price > 0:
            if entry["tp"] and abs(closed.exit_price - entry["tp"]) <= 3 * tick:
                return "take_profit"
            if entry["sl"] and abs(closed.exit_price - entry["sl"]) <= 3 * tick:
                return "stop_loss"
        return "broker_exit"

    def _trade_record(self, closed: ClosedTrade, snapshot: BookSnapshot) -> TradeRecord:
        """What the entry saw, what the exit saw, and why each happened."""
        entry = self._normalize_entry(self._entry)
        components = self.strategy.metrics
        tick = self.config.symbol.tick_size or 0.01
        exit_ts = closed.closed_ts or snapshot.ts
        reason = self._exit_reason_for(closed)
        exit_score = round(self.strategy.score, 4)
        exit_imbalance = round(components.get("imbalance", 0.0), 4)
        exit_ofi = round(components.get("ofi", 0.0), 4)
        exit_spread = round(snapshot.spread_ticks(tick), 2) if snapshot else 0.0

        if entry is None:
            # Inherited from an earlier process (or opened by hand): the entry
            # snapshot is genuinely unknown, so say that instead of inventing one.
            return TradeRecord(
                exit_ts=_iso(exit_ts),
                session=session_label(exit_ts),
                weekday=weekday_ist(exit_ts),
                entry_hour_ist=-1,
                exit_hour_ist=hour_ist(exit_ts),
                side=closed.side.value,
                lots=round(closed.lots, 2),
                entry_price=round(closed.entry_price, 4),
                exit_price=round(closed.exit_price, 4),
                exit_reason=reason,
                exit_score=exit_score,
                exit_imbalance=exit_imbalance,
                exit_ofi=exit_ofi,
                exit_spread_ticks=exit_spread,
                pnl=round(closed.pnl, 2),
                note="entry not seen by this process",
            )

        risk_amount = float(entry["risk_amount"])
        hold = max(0.0, (exit_ts - entry["ts"]).total_seconds())
        sl_distance = float(entry["sl_distance"])
        return TradeRecord(
            entry_ts=_iso(entry["ts"]),
            exit_ts=_iso(exit_ts),
            session=session_label(entry["ts"]),
            weekday=weekday_ist(entry["ts"]),
            entry_hour_ist=hour_ist(entry["ts"]),
            exit_hour_ist=hour_ist(exit_ts),
            side=closed.side.value,
            lots=round(closed.lots or entry["lots"], 2),
            entry_price=round(closed.entry_price or entry["price"], 4),
            exit_price=round(closed.exit_price, 4),
            sl_price=round(entry["sl"], 4),
            tp_price=round(entry["tp"], 4),
            sl_distance=round(sl_distance, 4),
            tp_distance=round(entry["tp_distance"], 4),
            rr_planned=round(entry["tp_distance"] / sl_distance, 3) if sl_distance > 0 else 0.0,
            entry_score=round(entry["score"], 4),
            entry_imbalance=round(entry["imbalance"], 4),
            entry_ofi=round(entry["ofi"], 4),
            entry_microprice=round(entry["microprice"], 4),
            entry_spread_ticks=round(float(entry["spread_ticks"]), 2),
            entry_mid=round(entry["mid"], 4),
            volatility=round(entry["volatility"], 4),
            trend_delta=round(entry["trend_delta"], 4),
            entry_reason=entry["reason"],
            equity_at_entry=round(entry["equity"], 2),
            risk_amount=round(risk_amount, 2),
            loss_streak_before=int(entry["loss_streak"]),
            trades_today_before=int(entry["trades_today"]),
            exit_reason=reason,
            exit_score=exit_score,
            exit_imbalance=exit_imbalance,
            exit_ofi=exit_ofi,
            exit_spread_ticks=exit_spread,
            hold_s=round(hold, 1),
            pnl=round(closed.pnl, 2),
            r_multiple=round(closed.pnl / risk_amount, 3) if risk_amount > 0 else 0.0,
            mfe=round(self._mfe, 2),
            mae=round(self._mae, 2),
            mfe_r=round(self._mfe / risk_amount, 3) if risk_amount > 0 else 0.0,
            mae_r=round(self._mae / risk_amount, 3) if risk_amount > 0 else 0.0,
            note=f"mfe {self._mfe:+.2f} / mae {self._mae:+.2f} while held",
        )

    def _note_broker_health(self) -> None:
        """Surface a lost MT5 IPC once, and clear it when the terminal answers again."""
        error = getattr(self.broker, "connection_error", None)
        if error and error != self._broker_error:
            log.error("%s", error)
            self.state.add_event("ERROR", "MT5 connection lost", error)
            self._broker_error = error
        elif error is None:
            self._broker_error = None

    def _flip_tape_agrees(self, side: Side, snapshot: BookSnapshot) -> bool:
        """Does the executed tape support the book's turn?

        A resting book can be spoofed in a single snapshot; taker prints are the
        harder signal. When the tape is unavailable we never block (a venue
        without aggTrades must still trade on the book), and when it agrees or
        is flat we let the flip through. Only a tape that is still running with
        the position vetoes the exit.
        """
        tape = getattr(self.strategy, "_tape_trend", None)
        tape_state = getattr(tape, "state", None)
        # side is the position's side; the flip goes the other way.
        if side is Side.BUY and tape_state == "up":
            return False
        if side is Side.SELL and tape_state == "down":
            return False
        flow_bias = getattr(getattr(self.strategy, "_trend", None), "flow_bias", None)
        if flow_bias is not None:
            limit = self.config.signal.trend_flow_min
            if side is Side.BUY and flow_bias > limit:
                return False
            if side is Side.SELL and flow_bias < -limit:
                return False
        return True

    def _micro_confirmed(self, side: Side) -> bool:
        """Does flow or tape actually agree with a micro reversal?

        The hybrid's micro exit is *confirmed*, not a raw slope exit: a 15s
        turn only counts when taker flow or the executed tape is running against
        the position. Neutral flow/tape means the slope flip is a pullback and
        the trade is left to breathe. When neither feed is available the micro
        exit stays off - a venue without flow/tape cannot confirm a turn.
        """
        tape = getattr(self.strategy, "_tape_trend", None)
        tape_state = getattr(tape, "state", None)
        tape_against = (side is Side.BUY and tape_state == "down") or (
            side is Side.SELL and tape_state == "up"
        )
        flow = getattr(getattr(self.strategy, "_trend", None), "flow_bias", None)
        limit = self.config.signal.trend_flow_min
        flow_against = False
        if flow is not None:
            if side is Side.BUY:
                flow_against = flow < -limit
            else:
                flow_against = flow > limit
        available = tape_state is not None or flow is not None
        confirmed = tape_against or flow_against
        return available and confirmed

    # -- sidecar for signal-side entry price across restarts ---------------------
    def _normalize_entry(self, entry: dict[str, Any] | None) -> dict[str, Any] | None:
        """Fill in every field the trade log / exit logic may read.

        A position restored from a sidecar (or inherited from an earlier process)
        may carry only a partial snapshot; defaulting the missing keys keeps the
        close path from crashing with ``KeyError`` and keeps the arithmetic
        meaningful (zeros, not exceptions).
        """
        if not isinstance(entry, dict):
            return entry
        out = dict(entry)
        defaults = {
            "ts": datetime.now(timezone.utc),
            "side": "",
            "lots": 0.0,
            "price": 0.0,
            "sl": 0.0,
            "tp": 0.0,
            "sl_distance": 0.0,
            "tp_distance": 0.0,
            "score": 0.0,
            "imbalance": 0.0,
            "ofi": 0.0,
            "microprice": 0.0,
            "spread_ticks": 0.0,
            "mid": 0.0,
            "volatility": 0.0,
            "trend_delta": 0.0,
            "reason": "",
            "equity": 0.0,
            "risk_amount": 0.0,
            "loss_streak": 0,
            "trades_today": 0,
        }
        for key, default in defaults.items():
            if key not in out or out.get(key) is None:
                out[key] = default
        if not isinstance(out.get("ts"), datetime):
            raw = out.get("ts")
            if isinstance(raw, str):
                try:
                    out["ts"] = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                except ValueError:
                    out["ts"] = datetime.now(timezone.utc)
            else:
                out["ts"] = datetime.now(timezone.utc)
        return out

    def _save_open_position(self, result, entry: dict[str, Any] | None) -> None:
        """Persist the full entry snapshot so a restart keeps price space AND trade-log detail."""
        if not entry:
            return
        serialised = {}
        for key, value in entry.items():
            if isinstance(value, datetime):
                serialised[key] = _iso(value)
            else:
                serialised[key] = value
        payload = {
            "ticket": getattr(result, "ticket", None),
            "side": entry.get("side"),
            "mid": entry.get("mid"),
            "sl_distance": entry.get("sl_distance"),
            "opened_ts": _iso(entry.get("ts")),
            "entry": serialised,
        }
        try:
            self._sidecar_path.parent.mkdir(parents=True, exist_ok=True)
            self._sidecar_path.write_text(json.dumps(payload), encoding="utf-8")
        except Exception as exc:  # never let persistence break a fill
            log.debug("could not save open-position sidecar: %s", exc)

    def _clear_open_position(self) -> None:
        try:
            self._sidecar_path.unlink(missing_ok=True)
        except Exception as exc:
            log.debug("could not clear open-position sidecar: %s", exc)

    def _restore_open_position(self) -> None:
        """Adopt a persisted entry snapshot when the broker still holds the position."""
        try:
            if not self._sidecar_path.is_file():
                return
            payload = json.loads(self._sidecar_path.read_text(encoding="utf-8"))
        except Exception:
            self._clear_open_position()
            return
        positions = self.broker.open_positions()
        if not positions:
            self._clear_open_position()
            return
        # Match by ticket when we have one, else by side.
        ticket = payload.get("ticket")
        matched = None
        for pos in positions:
            if ticket is not None and pos.ticket == ticket:
                matched = pos
                break
        if matched is None:
            side = payload.get("side")
            for pos in positions:
                if side is not None and pos.side.value == side:
                    matched = pos
                    break
        if matched is None:
            self._clear_open_position()
            return
        mid = payload.get("mid")
        sl_distance = payload.get("sl_distance")
        opened_ts = None
        raw_ts = payload.get("opened_ts")
        if raw_ts:
            try:
                opened_ts = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
            except ValueError:
                opened_ts = None
        # Prefer the full persisted entry; fall back to the minimal snapshot for
        # sidecars written by older versions.
        restored = None
        raw_entry = payload.get("entry")
        if isinstance(raw_entry, dict):
            restored = dict(raw_entry)
            raw_entry_ts = restored.get("ts")
            if isinstance(raw_entry_ts, str):
                try:
                    restored["ts"] = datetime.fromisoformat(raw_entry_ts.replace("Z", "+00:00"))
                except ValueError:
                    restored["ts"] = opened_ts or matched.opened_ts or datetime.now(timezone.utc)
            elif not isinstance(raw_entry_ts, datetime):
                restored["ts"] = opened_ts or matched.opened_ts or datetime.now(timezone.utc)
        if restored is None and mid and float(mid) > 0:
            restored = {
                "ts": opened_ts or matched.opened_ts or datetime.now(timezone.utc),
                "side": matched.side.value,
                "mid": float(mid),
                "sl_distance": float(sl_distance) if sl_distance else 0.0,
            }
        if restored is not None:
            restored["side"] = restored.get("side") or matched.side.value
            restored.setdefault("mid", float(mid) if mid else 0.0)
            restored.setdefault("sl_distance", float(sl_distance) if sl_distance else 0.0)
            self._entry = self._normalize_entry(restored)
            self._opened_at = opened_ts or matched.opened_ts
            log.info("restored signal-side entry mid %.4f for inherited position", float(mid))

    def _trail_pnl(self, positions: list[OpenPosition], snapshot: BookSnapshot) -> float | None:
        """Locked-in profit (dollars) if the trail floor is active, else None."""
        cfg = self.config.signal
        if not positions or cfg.trail_start_r <= 0 or cfg.trail_r <= 0:
            return None
        entry = self._normalize_entry(self._entry)
        if not entry or self._best_exit is None:
            return None
        risk = float(entry.get("sl_distance") or 0.0)
        if risk <= 0:
            return None
        first = positions[0]
        side = first.side
        entry_price = self._signal_entry_price(first)
        run_r = side.sign * (self._best_exit - entry_price) / risk
        if run_r < cfg.trail_start_r:
            return None
        floor = self._best_exit - side.sign * cfg.trail_r * risk
        locked_r = side.sign * (floor - entry_price) / risk
        current_exit = self._exit_price(snapshot, side)
        current_run_r = side.sign * (current_exit - entry_price) / risk
        floating = sum(p.profit for p in positions)
        if current_run_r == 0:
            return None
        value = round(floating * (locked_r / current_run_r), 2)
        # The trail locks profit: it may ratchet up, never down.
        if self._trail_peak is not None and value < self._trail_peak:
            value = self._trail_peak
        self._trail_peak = value if self._trail_peak is None else max(self._trail_peak, value)
        return value

    def _publish(self, snapshot: BookSnapshot, positions: list[OpenPosition]) -> None:
        metrics = dict(self.strategy.metrics)
        metrics["tick_size"] = self.config.symbol.tick_size
        equity = self.broker.equity()
        self._note_broker_health()
        broker_price = None
        # In paper mode the broker is a simulator whose current_price() is the
        # signal feed's mid, so prefer the real MT5 quote when a terminal is
        # available; otherwise fall back to the broker's price.
        _reader = getattr(self, "_mt5_price_reader", None)
        if _reader is not None:
            try:
                broker_price = _reader.current_price()
            except Exception:
                broker_price = None
        if broker_price is None:
            _cp = getattr(self.broker, "current_price", None)
            if callable(_cp):
                try:
                    broker_price = _cp()
                except Exception:
                    broker_price = None
        _pos_view = _position_view(positions) if positions else None
        if _pos_view is not None:
            _pos_view["trail"] = self._trail_pnl(positions, snapshot)
        self.state.publish(
            snapshot=snapshot,
            score=self.strategy.score,
            metrics=metrics,
            regime=self.strategy.regime_status,
            equity=equity,
            position=_pos_view,
            realised_pnl=self.risk.realised_pnl,
            trades_today=self.risk.trades_today,
            halted=self.risk.halted_reason,
            day_start_equity=self.risk.day_start_equity,
            books=self._books,
            orders=self._orders,
            risk=self._risk_view(),
            broker_price=broker_price,
        )
