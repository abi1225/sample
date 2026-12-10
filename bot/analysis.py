"""Group the per-trade detail log, so tuning starts from numbers.

    python -m bot analyse -c config.gold-perp.toml

Reads ``<trade_log stem>_details.csv`` (written by ``bot/tradelog.py``) and prints
win rate, net PnL, average R and the excursion each trade took, split by session,
entry hour of day in IST, weekday, exit reason, side, entry-score bucket and
holding time. The IST splits are the ones used to choose which hours to trade.
"""

from __future__ import annotations

import csv
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean

from bot.config import Config
from bot.tradelog import details_path, hour_ist

_SCORE_BUCKETS = (
    (0.60, "0.60-0.65"),
    (0.65, "0.65-0.70"),
    (0.70, "0.70-0.80"),
    (0.80, "0.80+"),
)

_HOLD_BUCKETS = (
    (60, "0-60s"),
    (120, "60-120s"),
    (300, "120-300s"),
    (900, "300-900s"),
    (float("inf"), "900s+"),
)


def _num(value: object, default: float = 0.0) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _score_bucket(score: float) -> str:
    magnitude = abs(score)
    if magnitude < _SCORE_BUCKETS[0][0]:
        return f"<{_SCORE_BUCKETS[0][0]:.2f}"
    for floor, label in reversed(_SCORE_BUCKETS):
        if magnitude >= floor:
            return label
    return f"<{_SCORE_BUCKETS[0][0]:.2f}"


def _hold_bucket(seconds: float) -> str:
    for ceiling, label in _HOLD_BUCKETS:
        if seconds < ceiling:
            return label
    return _HOLD_BUCKETS[-1][1]


def _entry_hour_ist(row: dict) -> int:
    """Entry hour in IST, preferring the logged field and falling back to the timestamp."""
    raw = row.get("entry_hour_ist")
    if raw not in (None, "", "-1", -1):
        try:
            return int(float(raw))
        except (TypeError, ValueError):
            pass
    stamp = str(row.get("entry_ts") or "")
    if len(stamp) >= 19:
        try:
            ts = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            return hour_ist(ts)
        except ValueError:
            pass
    return -1


def _table(title: str, groups: dict[str, list[dict]], *, ordered: bool = False) -> None:
    if not groups:
        return
    print(f"\n{title}")
    print(
        f"  {'':<20}{'n':>4}{'win%':>7}{'net':>10}{'avgR':>8}"
        f"{'hold_s':>8}{'MFE_R':>8}{'MAE_R':>8}"
    )
    items = list(groups.items())
    if not ordered:  # busiest first, except for clocks where 00..23 reads better
        items.sort(key=lambda item: (-len(item[1]), item[0]))
    for name, rows in items:
        count = len(rows)
        wins = sum(1 for row in rows if _num(row.get("pnl")) > 0)
        print(
            f"  {name[:19]:<20}{count:>4}{wins / count * 100:>6.0f}%"
            f"{sum(_num(row.get('pnl')) for row in rows):>+10.2f}"
            f"{mean(_num(row.get('r_multiple')) for row in rows):>+8.2f}"
            f"{mean(_num(row.get('hold_s')) for row in rows):>8.0f}"
            f"{mean(_num(row.get('mfe_r')) for row in rows):>+8.2f}"
            f"{mean(_num(row.get('mae_r')) for row in rows):>+8.2f}"
        )


def _hour_label(hour: int) -> str:
    return "unknown" if hour < 0 else f"{hour:02d}:00-{hour:02d}:59"


def _by_hour(rows: list[dict]) -> dict[str, list[dict]]:
    """Rows bucketed by IST entry hour, 00..23 in clock order, unknowns last."""
    buckets: dict[int, list[dict]] = defaultdict(list)
    for row in rows:
        buckets[_entry_hour_ist(row)].append(row)
    return {_hour_label(hour): buckets[hour] for hour in sorted(buckets, key=lambda h: (h < 0, h))}


def load(path: str | Path) -> list[dict]:
    """Rows that carry an entry snapshot (a position adopted after a restart has none)."""
    with Path(path).open("r", newline="", encoding="utf-8") as handle:
        return [row for row in csv.DictReader(handle) if row.get("entry_ts")]


def run(config: Config, path: str | Path | None = None) -> int:
    target = Path(path) if path else details_path(config.logging.trade_log)
    if not target.exists():
        print(f"no trade detail log yet: {target}")
        print("start the bot, or point --file at an existing one")
        return 1
    rows = load(target)
    if not rows:
        print(f"{target} has no completed trades with a recorded entry")
        return 1

    net = sum(_num(row.get("pnl")) for row in rows)
    wins = sum(1 for row in rows if _num(row.get("pnl")) > 0)
    print(
        f"{target}\n{len(rows)} trades · {wins} wins ({wins / len(rows) * 100:.0f}%)"
        f" · net {net:+.2f} · avg {mean(_num(row.get('r_multiple')) for row in rows):+.2f}R"
    )

    def group(key) -> dict[str, list[dict]]:
        out: dict[str, list[dict]] = defaultdict(list)
        for row in rows:
            out[key(row)].append(row)
        return out

    _table("By session", group(lambda r: r.get("session") or "unknown"))
    _table("By entry hour (IST)", _by_hour(rows), ordered=True)
    _table("By entry weekday (IST)", group(lambda r: r.get("weekday") or "unknown"))
    _table("By exit reason", group(lambda r: r.get("exit_reason") or "unknown"))
    _table("By side", group(lambda r: r.get("side") or "unknown"))
    _table(
        "By |entry score|",
        group(lambda r: _score_bucket(_num(r.get("entry_score")))),
    )
    _table("By holding time", group(lambda r: _hold_bucket(_num(r.get("hold_s")))))

    # A trade that was up a full R and still closed red says the exit, not the entry,
    # needs work - and the same the other way round.
    gave_back = [r for r in rows if _num(r.get("mfe_r")) >= 1.0 and _num(r.get("pnl")) < 0]
    if gave_back:
        print(
            f"\nReached +1R then closed negative: {len(gave_back)} trade(s),"
            f" {sum(_num(r.get('pnl')) for r in gave_back):+.2f}"
        )
        for row in sorted(gave_back, key=lambda r: _num(r.get("pnl")))[:5]:
            print(
                f"  {row.get('entry_ts', '')[:19]} {row.get('side', ''):<4}"
                f" {row.get('session', ''):<16} exit={row.get('exit_reason', ''):<13}"
                f" pnl={_num(row.get('pnl')):+.2f} mfe={_num(row.get('mfe_r')):+.2f}R"
                f" hold={_num(row.get('hold_s')):.0f}s"
            )

    never_worked = [r for r in rows if _num(r.get("mae_r")) >= 0.8 and _num(r.get("pnl")) < 0]
    if never_worked:
        print(
            f"\nWent -0.8R before closing: {len(never_worked)} trade(s) -"
            " those entries are the ones to filter, not the exits."
        )
    return 0
