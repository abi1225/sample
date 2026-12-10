"""One row per closed trade: entry conditions, exit conditions, and why.

``bot/journal.py`` writes an *event* log - a row per fill, rejection or close - which
is enough to replay a session but not to answer "were the Asian trades worse, and did
they stop out or time out?" without hand-joining timestamps.

This module writes a *round-trip* log next to it (``<trade_log stem>_details.csv``)
with the entry snapshot (score and its components, volatility, spread, session, risk
context), the exit snapshot and reason (stop, target, flip, time stop, manual), and
the excursion in between (MFE/MAE, both in account currency and in R).

``python -m bot analyse -c config.toml`` groups the file for a tuning pass.
"""

from __future__ import annotations

import csv
import math
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timedelta, timezone
from pathlib import Path

# XAUUSD liquidity by UTC hour. The boundaries are the usual ones (Tokyo 00:00 JST,
# London 08:00 GMT, New York 08:00 EST); they are labels for analysis, not gates.
_SESSION_WINDOWS = (
    (23, 7, "asia"),
    (7, 12, "london"),
    (12, 16, "london_ny_overlap"),
    (16, 21, "new_york"),
    (21, 23, "off_hours"),
)

#: The operator reads the clock in Indian Standard Time. Timestamps in the CSV stay
#: UTC ISO so they sort and join across processes; the hour helpers below are the
#: IST view used to group trades by the hour of the trading day.
IST = timezone(timedelta(hours=5, minutes=30))


def to_ist(ts: datetime) -> datetime:
    """A timestamp in Indian Standard Time (UTC+05:30)."""
    return ts.astimezone(IST)


def hour_ist(ts: datetime) -> int:
    """Hour of day (0-23) in IST - the bucket for "which hour pays" analysis."""
    return to_ist(ts).hour


def weekday_ist(ts: datetime) -> str:
    """Weekday abbreviation (Mon..Sun) in IST."""
    return to_ist(ts).strftime("%a")


def session_label(ts: datetime) -> str:
    """Which gold session ``ts`` (UTC) falls in."""
    hour = ts.astimezone(timezone.utc).hour
    for start, end, label in _SESSION_WINDOWS:
        if start > end:  # window crosses midnight
            if hour >= start or hour < end:
                return label
        elif start <= hour < end:
            return label
    return "off_hours"


def details_path(trade_log: str | Path) -> Path:
    """``logs/gold-perp_trades.csv`` -> ``logs/gold-perp_trades_details.csv``."""
    path = Path(trade_log)
    return path.with_name(f"{path.stem}_details{path.suffix or '.csv'}")


@dataclass(frozen=True, slots=True)
class TradeRecord:
    """Everything worth knowing about one round trip. Empty string = unknown."""

    entry_ts: str = ""
    exit_ts: str = ""
    session: str = ""
    weekday: str = ""
    # Hour of day in IST (0-23) for entry and exit. -1 = unknown (adopted trade).
    entry_hour_ist: int = -1
    exit_hour_ist: int = -1
    side: str = ""
    lots: float = 0.0
    entry_price: float = 0.0
    exit_price: float = 0.0
    sl_price: float = 0.0
    tp_price: float = 0.0
    sl_distance: float = 0.0
    tp_distance: float = 0.0
    rr_planned: float = 0.0
    # -- why the entry happened ------------------------------------------------
    entry_score: float = 0.0
    entry_imbalance: float = 0.0
    entry_ofi: float = 0.0
    entry_microprice: float = 0.0
    entry_spread_ticks: float = 0.0
    entry_mid: float = 0.0
    volatility: float = 0.0
    trend_delta: float = 0.0
    entry_reason: str = ""
    equity_at_entry: float = 0.0
    risk_amount: float = 0.0
    loss_streak_before: int = 0
    trades_today_before: int = 0
    # -- why the exit happened -------------------------------------------------
    exit_reason: str = ""
    exit_score: float = 0.0
    exit_imbalance: float = 0.0
    exit_ofi: float = 0.0
    exit_spread_ticks: float = 0.0
    hold_s: float = 0.0
    # -- outcome ---------------------------------------------------------------
    pnl: float = 0.0
    r_multiple: float = 0.0
    mfe: float = 0.0
    mae: float = 0.0
    mfe_r: float = 0.0
    mae_r: float = 0.0
    note: str = ""
    trade_id: int = 0


FIELDS = tuple(f.name for f in fields(TradeRecord))

# The CSV stores everything as text; the dashboard wants numbers.
_FLOAT_FIELDS = frozenset(
    {
        "lots",
        "entry_price",
        "exit_price",
        "sl_price",
        "tp_price",
        "sl_distance",
        "tp_distance",
        "rr_planned",
        "entry_score",
        "entry_imbalance",
        "entry_ofi",
        "entry_microprice",
        "entry_spread_ticks",
        "entry_mid",
        "volatility",
        "trend_delta",
        "equity_at_entry",
        "risk_amount",
        "exit_score",
        "exit_imbalance",
        "exit_ofi",
        "exit_spread_ticks",
        "hold_s",
        "pnl",
        "r_multiple",
        "mfe",
        "mae",
        "mfe_r",
        "mae_r",
    }
)
_INT_FIELDS = frozenset(
    {
        "entry_hour_ist",
        "exit_hour_ist",
        "loss_streak_before",
        "trades_today_before",
        "trade_id",
    }
)


def _number(value: object) -> float:
    """Text (or nothing) from the CSV as a finite float."""
    try:
        parsed = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
    return parsed if math.isfinite(parsed) else 0.0


def read_rows(path: str | Path) -> list[dict]:
    """Every closed trade in the detail log, in file order (oldest first).

    Missing file, half-written last line or a log without a header all read as "no
    trades yet" rather than an error: the dashboard is opened before the first
    session as often as after it.
    """
    target = Path(path)
    if not target.is_file():
        return []
    try:
        with target.open("r", newline="", encoding="utf-8") as handle:
            raw = list(csv.DictReader(handle))
    except (OSError, csv.Error, UnicodeDecodeError):
        return []
    rows: list[dict] = []
    for row in raw:
        typed = {key: (row.get(key) or "") for key in FIELDS}
        for key in _FLOAT_FIELDS:
            typed[key] = _number(row.get(key))
        for key in _INT_FIELDS:
            typed[key] = int(_number(row.get(key)))
        rows.append(typed)
    return rows


def closed_trade_history(path: str | Path) -> list[tuple[datetime, float]]:
    """(exit time, pnl) for every closed trade in the detail log, oldest first.

    The risk manager seeds its day counters from this, so a restart cannot hand
    back a day's trade allowance or forget the day's realised loss.
    """
    out: list[tuple[datetime, float]] = []
    for row in read_rows(path):
        raw = row.get("exit_ts") or row.get("entry_ts")
        if not raw:
            continue
        try:
            moment = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError:
            continue
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        out.append((moment, float(row.get("pnl", 0.0) or 0.0)))
    return out


def summarise(rows: list[dict]) -> dict:
    """Headline numbers over closed round trips, for the history tab."""
    trades = [row for row in rows if row.get("exit_ts") or row.get("entry_ts")]
    pnls = [row.get("pnl", 0.0) for row in trades]
    wins = [value for value in pnls if value > 0]
    losses = [value for value in pnls if value < 0]
    count = len(trades)
    gross_profit = sum(wins)
    gross_loss = -sum(losses)
    return {
        "trades": count,
        "wins": len(wins),
        "losses": len(losses),
        "scratches": count - len(wins) - len(losses),
        "net_pnl": round(sum(pnls), 2),
        "gross_profit": round(gross_profit, 2),
        "gross_loss": round(gross_loss, 2),
        "win_rate": round(100.0 * len(wins) / count, 1) if count else 0.0,
        # Undefined with no losing trade; the UI shows it as an em dash, not infinity.
        "profit_factor": round(gross_profit / gross_loss, 2) if gross_loss > 0 else None,
        "expectancy": round(sum(pnls) / count, 2) if count else 0.0,
        "avg_win": round(gross_profit / len(wins), 2) if wins else 0.0,
        "avg_loss": round(-gross_loss / len(losses), 2) if losses else 0.0,
        "avg_r": round(sum(row.get("r_multiple", 0.0) for row in trades) / count, 2)
        if count
        else 0.0,
        "best": round(max(pnls), 2) if count else 0.0,
        "worst": round(min(pnls), 2) if count else 0.0,
        "avg_hold_s": round(sum(row.get("hold_s", 0.0) for row in trades) / count, 1)
        if count
        else 0.0,
        "total_lots": round(sum(row.get("lots", 0.0) for row in trades), 2),
    }


class TradeLog:
    """Append-only CSV of :class:`TradeRecord` rows, one per round trip.

    Reopening the file (engine restart) continues the trade numbering instead of
    starting over, so ids stay unique across a day.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        is_new = not self.path.exists() or self.path.stat().st_size == 0
        if not is_new:
            _upgrade_header(self.path)
        self._next_id = 1 if is_new else _row_count(self.path) + 1
        self._handle = self.path.open("a", newline="", encoding="utf-8")
        self._writer = csv.DictWriter(self._handle, fieldnames=FIELDS)
        if is_new:
            self._writer.writeheader()
            self._handle.flush()

    def record(self, record: TradeRecord) -> None:
        """Write one row, assigning its trade id."""
        if self._writer is None:
            return
        row = {
            key: (round(value, 4) if isinstance(value, float) else value)
            for key, value in asdict(record).items()
        }
        row["trade_id"] = self._next_id
        self._next_id += 1
        self._writer.writerow(row)
        self._handle.flush()

    def close(self) -> None:
        if self._handle is not None:
            self._handle.close()
            self._handle = None
            self._writer = None


def _upgrade_header(path: Path) -> None:
    """Rewrite a detail CSV whose header predates the current :class:`TradeRecord`.

    Columns are matched by name, so appending rows with the new field order never
    shifts old values into the wrong column. A matching header is left untouched.
    """
    try:
        with path.open("r", newline="", encoding="utf-8") as handle:
            reader = csv.DictReader(handle)
            old_fields = tuple(reader.fieldnames or ())
            if old_fields == FIELDS:
                return
            rows = list(reader)
    except (OSError, csv.Error, UnicodeDecodeError):
        return
    tmp = path.with_name(f"{path.name}.tmp")
    try:
        with tmp.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=FIELDS)
            writer.writeheader()
            for row in rows:
                writer.writerow({key: row.get(key, "") for key in FIELDS})
        tmp.replace(path)  # atomic on the same volume: no half-written history
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def _row_count(path: Path) -> int:
    try:
        with path.open("r", newline="", encoding="utf-8") as handle:
            return max(0, sum(1 for _ in handle) - 1)  # minus the header
    except OSError:
        return 0
