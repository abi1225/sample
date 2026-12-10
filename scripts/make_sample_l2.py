"""Generate a synthetic Level 2 sample file so the replay feed works out of the box.

    python scripts/make_sample_l2.py            # writes data/sample_xauusd_l2.csv

The output is SIMULATED data for wiring/testing only - not market data.
"""

from __future__ import annotations

import csv
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path

TICK = 0.01
LEVELS = 10
SNAPSHOTS = 900
INTERVAL_MS = 100
OUT = Path(__file__).resolve().parent.parent / "data" / "sample_xauusd_l2.csv"


def main() -> None:
    rng = random.Random(7)
    mid = 4050.00
    imbalance = 0.0
    rows = []
    ts = datetime(2026, 3, 3, 12, 0, 0, tzinfo=timezone.utc)

    for _ in range(SNAPSHOTS):
        imbalance = 0.97 * imbalance + rng.gauss(0.0, 0.18)
        imbalance = max(-1.0, min(1.0, imbalance))
        drift = imbalance * 0.004 + rng.gauss(0.0, 0.012)
        mid = round((mid + drift) / TICK) * TICK
        spread_ticks = rng.choice([1, 1, 1, 2, 3])

        for level in range(1, LEVELS + 1):
            base = 12.0 + level * 6.0 + rng.random() * 8.0
            skew = 1.0 + 0.55 * imbalance
            bid_size = round(max(0.1, base * skew + rng.gauss(0, 1.5)), 2)
            ask_size = round(max(0.1, base / skew + rng.gauss(0, 1.5)), 2)
            rows.append(
                {
                    "ts": ts.isoformat(timespec="milliseconds"),
                    "symbol": "XAUUSD",
                    "level": level,
                    "bid_price": f"{mid - level * TICK:.2f}",
                    "bid_size": f"{bid_size:.2f}",
                    "ask_price": f"{mid + (level - 1 + spread_ticks) * TICK:.2f}",
                    "ask_size": f"{ask_size:.2f}",
                }
            )
        ts += timedelta(milliseconds=INTERVAL_MS)

    OUT.parent.mkdir(parents=True, exist_ok=True)
    with OUT.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=["ts", "symbol", "level", "bid_price", "bid_size", "ask_price", "ask_size"],
        )
        writer.writeheader()
        writer.writerows(rows)
    print(f"wrote {len(rows)} rows / {SNAPSHOTS} snapshots to {OUT}")


if __name__ == "__main__":
    main()
