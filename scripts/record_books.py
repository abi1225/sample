"""Record live Hyperliquid L2 snapshots to a CSV the bot can replay.

    python scripts/record_books.py --minutes 5 --out data/hl_gold_l2.csv

Writes the price-level layout ``bot/feeds/csv_replay.py`` already reads:

    ts,symbol,level,bid_price,bid_size,ask_price,ask_size

so the file can be fed straight to ``feed.type = "csv"`` for a forward run or
as training data for ``scripts/optimize.py``.
"""

from __future__ import annotations

import argparse
import csv
import sys
import time
from datetime import timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bot.feeds.hyperliquid import HyperliquidL2Feed  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--coin", default="xyz:GOLD")
    ap.add_argument("--symbol", default="XAUUSD")
    ap.add_argument("--minutes", type=float, default=5.0)
    ap.add_argument("--depth", type=int, default=10)
    ap.add_argument("--poll-ms", type=int, default=300)
    ap.add_argument("--out", default="data/hl_gold_l2.csv")
    args = ap.parse_args()

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    feed = HyperliquidL2Feed(
        symbol=args.symbol,
        coin=args.coin,
        poll_interval_ms=args.poll_ms,
        depth=args.depth,
    )
    deadline = time.monotonic() + args.minutes * 60
    books = 0
    with out.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["ts", "symbol", "level", "bid_price", "bid_size", "ask_price", "ask_size"])
        try:
            for snap in feed.stream():
                ts = snap.ts.astimezone(timezone.utc).isoformat(timespec="milliseconds")
                bids, asks = snap.bids, snap.asks
                for i in range(max(len(bids), len(asks))):
                    row = [ts, args.symbol, i + 1]
                    row += [bids[i].price, bids[i].size] if i < len(bids) else ["", ""]
                    row += [asks[i].price, asks[i].size] if i < len(asks) else ["", ""]
                    writer.writerow(row)
                books += 1
                if books % 20 == 0:
                    handle.flush()
                    mid = f"{snap.mid:.2f}" if snap.mid else "?"
                    print(f"{books} books, mid {mid}, elapsed {args.minutes * 60 - (deadline - time.monotonic()):.0f}s", flush=True)
                if time.monotonic() >= deadline:
                    break
        except KeyboardInterrupt:
            pass
        finally:
            handle.flush()
            feed.close()
    print(f"wrote {books} snapshots to {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
