"""Pre-trade risk: position sizing, daily loss cap, session window, cooldown."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from typing import Callable


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class RiskLimits:
    risk_per_trade_pct: float = 0.5
    max_daily_loss_pct: float = 2.0
    max_daily_trades: int = 20  # 0 = unlimited
    max_open_positions: int = 1  # 0 = unlimited
    max_spread_ticks: float = 50.0
    cooldown_after_loss_s: float = 120.0
    #: Seconds to wait after *any* closed trade (win or loss) before the next entry.
    #: 0 disables it; ``cooldown_after_loss_s`` still applies on its own.
    cooldown_after_trade_s: float = 0.0
    trade_days: tuple[int, ...] | None = None  # Mon=0 .. Sun=6; None = every day
    session_start_utc: str | None = None
    session_end_utc: str | None = None
    min_lot: float = 0.01
    max_lot: float = 5.0
    lot_step: float = 0.01
    #: Trade this fixed size instead of sizing from ``risk_per_trade_pct``.
    #: 0 = auto (risk-based). Snapped to the broker's lot step and clamped.
    fixed_lots: float = 0.0
    #: Multiply the size once per consecutive loss, capped at ``max_steps``.
    martingale_enabled: bool = False
    martingale_multiplier: float = 2.0
    martingale_max_steps: int = 3


class RiskManager:
    """Stateful gatekeeper. All decisions are made before an order is sent."""

    def __init__(
        self,
        limits: RiskLimits,
        value_per_price_unit: float,
        clock: Callable[[], datetime] = _utcnow,
    ) -> None:
        self.limits = limits
        self.value_per_price_unit = value_per_price_unit
        self.clock = clock
        # Lot ladder, seeded from the config and replaced by the broker's real
        # contract spec once the terminal is connected.
        self.min_lot = limits.min_lot
        self.max_lot = limits.max_lot
        self.lot_step = limits.lot_step
        self._days = limits.trade_days
        self._day: date | None = None
        self._day_start_equity = 0.0
        self._realised_pnl = 0.0
        self._trades_today = 0
        self._last_loss_ts: datetime | None = None
        #: When the last trade closed, whatever its result. Kept across the day
        #: roll: a trade closed at 23:58 still owns the first minutes of tomorrow.
        self._last_trade_ts: datetime | None = None
        self._halted_reason: str | None = None
        self._loss_streak = 0
        #: Closed trades seen before this process started, (exit time, pnl), oldest
        #: first. The counters below are in memory, so without this a restart handed
        #: back the whole day's trade allowance.
        self._history: list[tuple[datetime, float]] = []
        self._session = (_parse_time(limits.session_start_utc), _parse_time(limits.session_end_utc))

    # -- reporting -----------------------------------------------------------------
    @property
    def realised_pnl(self) -> float:
        return self._realised_pnl

    @property
    def trades_today(self) -> int:
        return self._trades_today

    @property
    def halted_reason(self) -> str | None:
        return self._halted_reason

    @property
    def day_start_equity(self) -> float:
        return self._day_start_equity

    @property
    def loss_streak(self) -> int:
        """Consecutive losing trades, reset by a win and at the start of a day."""
        return self._loss_streak

    @property
    def martingale_steps(self) -> int:
        """How many multipliers the next order carries."""
        if not self.limits.martingale_enabled:
            return 0
        return min(self._loss_streak, max(0, int(self.limits.martingale_max_steps)))

    def update_limits(self, limits: RiskLimits) -> None:
        """Swap the gates mid-session - counters and equity history are kept."""
        self.limits = limits
        self._days = limits.trade_days
        self._session = (_parse_time(limits.session_start_utc), _parse_time(limits.session_end_utc))
        self._check_realised_halt()

    # -- day bookkeeping -----------------------------------------------------------
    def seed_history(self, records: list[tuple[datetime, float]]) -> None:
        """Adopt the closed trades earlier processes made.

        The engine builds a fresh :class:`RiskManager` on every start, so the day's
        counters began at zero each time: pressing Stop/Start (or restarting the
        bot) gave ``max_daily_trades`` a new allowance, and the daily loss cap
        forgot what the day had already lost. The detail log is the record of the
        day, so it seeds the counters here, and the day roll re-reads it.
        """
        entries: list[tuple[datetime, float]] = []
        for moment, pnl in records:
            if not isinstance(moment, datetime):
                continue
            try:
                amount = float(pnl)
            except (TypeError, ValueError):
                continue
            if math.isfinite(amount):
                entries.append((moment, amount))
        entries.sort(key=lambda item: item[0])
        self._history = entries
        if not entries:
            return
        # Cooldown clocks are about the trade, not about the process.
        self._last_trade_ts = entries[-1][0]
        losses = [moment for moment, pnl in entries if pnl < 0]
        self._last_loss_ts = losses[-1] if losses else None
        # Apply it now, on the manager's own clock, so the counters and the halted
        # flag are right before the first book arrives. The first book then rolls
        # again onto the feed's clock.
        self._roll_day(self.clock())

    def start_day(self, equity: float, when: datetime | None = None) -> None:
        """Open the trading day: seed the equity the loss budget is measured from.

        ``day_start_equity`` used to stay 0 until the first entry attempt set it
        inside :meth:`can_open`, so the dashboard's daily loss budget rendered as an
        em dash for as long as no trade was taken - and a drawdown that happened
        before that first attempt was invisible to the cap.
        """
        self._roll_day(when or self.clock())
        if self._day_start_equity <= 0 and equity > 0:
            self._day_start_equity = max(0.0, equity - self._realised_pnl)
        self._check_realised_halt()

    # -- gating --------------------------------------------------------------------
    def can_open(
        self,
        *,
        now: datetime,
        equity: float,
        spread_ticks: float,
        open_positions: int,
    ) -> tuple[bool, str]:
        self._roll_day(now)
        if self._day_start_equity <= 0:
            self._day_start_equity = equity

        if self.limits.max_daily_loss_pct > 0 and self._halted_reason is not None:
            return False, self._halted_reason

        if self.limits.max_daily_loss_pct > 0 and self._day_start_equity > 0:
            drawdown_pct = (self._day_start_equity - equity) / self._day_start_equity * 100.0
            if drawdown_pct >= self.limits.max_daily_loss_pct:
                self._halted_reason = (
                    f"daily loss limit hit ({drawdown_pct:.2f}% >= "
                    f"{self.limits.max_daily_loss_pct:.2f}%)"
                )
                return False, self._halted_reason

        limit_positions = self.limits.max_open_positions
        if limit_positions > 0 and open_positions >= limit_positions:
            return False, f"max_open_positions ({limit_positions}) reached"
        limit_trades = self.limits.max_daily_trades
        if limit_trades > 0 and self._trades_today >= limit_trades:
            return False, f"max_daily_trades ({limit_trades}) reached"
        if spread_ticks > self.limits.max_spread_ticks:
            return False, f"spread {spread_ticks:.1f}t > {self.limits.max_spread_ticks:.1f}t"
        if not self._in_session(now):
            return False, "outside trading session"
        if self._last_trade_ts is not None:
            elapsed = (now - self._last_trade_ts).total_seconds()
            if elapsed < self.limits.cooldown_after_trade_s:
                return False, (
                    f"cooldown between trades "
                    f"({self.limits.cooldown_after_trade_s - elapsed:.0f}s left)"
                )
        if self._last_loss_ts is not None:
            elapsed = (now - self._last_loss_ts).total_seconds()
            if elapsed < self.limits.cooldown_after_loss_s:
                return False, f"cooldown after loss ({self.limits.cooldown_after_loss_s - elapsed:.0f}s left)"
        return True, "ok"

    # -- instrument spec -----------------------------------------------------------
    def apply_instrument(
        self,
        *,
        value_per_price_unit: float,
        min_lot: float,
        max_lot: float,
        lot_step: float,
    ) -> None:
        """Adopt the broker's contract spec; the config file is only a fallback."""
        if value_per_price_unit > 0:
            self.value_per_price_unit = value_per_price_unit
        if min_lot > 0:
            self.min_lot = min_lot
        if max_lot > 0:
            self.max_lot = max_lot
        if lot_step > 0:
            self.lot_step = lot_step

    def risk_of(self, lots: float, sl_distance: float) -> float:
        """Account-currency loss if ``lots`` hits its stop."""
        return lots * sl_distance * self.value_per_price_unit

    # -- sizing --------------------------------------------------------------------
    def normalise_lots(self, lots: float) -> float:
        """Floor a requested size onto the broker's ladder and clamp it."""
        step = self.lot_step if self.lot_step > 0 else 0.01
        snapped = math.floor(lots / step + 1e-9) * step
        if snapped < self.min_lot:  # the ladder starts at the broker's minimum lot
            snapped = self.min_lot
        return round(min(snapped, self.max_lot), 8)

    def base_lot_size(self, equity: float, sl_distance: float) -> float:
        """Lots for the next order before martingale.

        A fixed size set by the user wins; otherwise size so the stop costs
        ``risk_per_trade_pct`` of equity over ``sl_distance``.
        """
        if self.limits.fixed_lots > 0:
            return self.normalise_lots(self.limits.fixed_lots)
        if equity <= 0 or sl_distance <= 0 or self.value_per_price_unit <= 0:
            return 0.0
        risk_amount = equity * self.limits.risk_per_trade_pct / 100.0
        loss_per_lot = sl_distance * self.value_per_price_unit
        if loss_per_lot <= 0:
            return 0.0
        return self.normalise_lots(risk_amount / loss_per_lot)

    def lot_size(self, equity: float, sl_distance: float) -> float:
        """Lots for the next order, with the martingale ladder applied."""
        base = self.base_lot_size(equity, sl_distance)
        if base <= 0:
            return 0.0
        steps = self.martingale_steps
        if steps == 0:
            return base
        return self.normalise_lots(base * (float(self.limits.martingale_multiplier) ** steps))

    # -- accounting ----------------------------------------------------------------
    def on_position_closed(self, pnl: float, when: datetime | None = None) -> None:
        moment = when or self.clock()
        self._roll_day(moment)
        self._realised_pnl += pnl
        self._trades_today += 1
        self._last_trade_ts = moment
        if pnl < 0:
            self._last_loss_ts = moment
            self._loss_streak += 1
        else:
            self._loss_streak = 0
        self._check_realised_halt()

    # -- internals -----------------------------------------------------------------
    def _check_realised_halt(self) -> None:
        """Halt once the day's *realised* loss has spent the cap."""
        if self.limits.max_daily_loss_pct <= 0 or self._day_start_equity <= 0:
            return
        loss_pct = -self._realised_pnl / self._day_start_equity * 100.0
        if loss_pct >= self.limits.max_daily_loss_pct:
            self._halted_reason = (
                f"daily loss limit hit ({loss_pct:.2f}% realised >= "
                f"{self.limits.max_daily_loss_pct:.2f}%)"
            )

    def _restore_day(self) -> None:
        """Re-count the current day from the seeded history."""
        if self._day is None:
            return
        trades = 0
        realised = 0.0
        streak = 0
        counted_streak = False
        for moment, pnl in reversed(self._history):
            same_day = moment.astimezone(timezone.utc).date() == self._day
            if same_day:
                trades += 1
                realised += pnl
            # The loss streak is today's consecutive losses, so the day start still
            # resets it: yesterday's rows break the run.
            if same_day and not counted_streak:
                if pnl < 0:
                    streak += 1
                else:
                    counted_streak = True
            elif not same_day:
                counted_streak = True
        self._trades_today = trades
        self._realised_pnl = realised
        self._loss_streak = streak

    def _roll_day(self, now: datetime) -> None:
        today = now.astimezone(timezone.utc).date()
        if self._day == today:
            return
        first_roll = self._day is None
        self._day = today
        self._day_start_equity = 0.0
        self._realised_pnl = 0.0
        self._trades_today = 0
        if not first_roll:
            self._last_loss_ts = None
            self._loss_streak = 0
            self._halted_reason = None
        self._restore_day()

    def _in_session(self, now: datetime) -> bool:
        current_utc = now.astimezone(timezone.utc)
        if self._days is not None and current_utc.weekday() not in self._days:
            return False
        start, end = self._session
        if start is None or end is None:
            return True
        current = now.astimezone(timezone.utc).time()
        if start <= end:
            return start <= current < end
        return current >= start or current < end  # overnight window


def parse_trade_days(raw: str | None) -> tuple[int, ...] | None:
    """``"Mon,Tue"`` -> ``(0, 1)``. Empty or ``None`` allows every day."""
    if not raw or not raw.strip():
        return None
    names = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
    days: set[int] = set()
    for token in re.split(r"[,\s]+", raw.strip()):
        if not token:
            continue
        key = token[:3].lower()
        if key not in names:
            raise ValueError(f"invalid trade_days entry {token!r} (use Mon..Sun)")
        days.add(names[key])
    return tuple(sorted(days)) or None


def _parse_time(raw: str | None) -> time | None:
    if not raw:
        return None
    try:
        hour, minute = raw.split(":")[:2]
        return time(int(hour), int(minute))
    except (ValueError, AttributeError) as exc:
        raise ValueError(f"invalid session time {raw!r} (expected HH:MM)") from exc
