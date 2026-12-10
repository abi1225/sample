"""Does the Hyperliquid gold perpetual track XAUUSD closely enough to be trusted?

Two measurements:

    python scripts/check_divergence.py            # historical 1m: perp vs COMEX GC
    python scripts/check_divergence.py --live 120 # live basis vs a spot reference

The historical run compares returns against COMEX `GC` (Yahoo, 1m bars) over the
last day: basis in bps, correlation at several sampling intervals, beta, lead-lag.
The live run samples the perp book against a spot reference (`goldapi`, free,
keyless, or `mt5` on Windows next to a terminal) and reports the basis noise floor
and reference staleness.

Why returns and not levels: both series trend, so level correlation is ~0.99 for
anything gold-shaped and tells you nothing about whether the book is still
informative. Returns are what you trade.
"""

from __future__ import annotations

import argparse
import json
import math
import time
import urllib.request
from datetime import datetime, timezone

HL_INFO = "https://api.hyperliquid.xyz/info"
YAHOO = "https://query1.finance.yahoo.com/v8/finance/chart/GC=F?interval={iv}&range={rg}"
IV_RANGE = {"1m": ("1m", "1d"), "5m": ("5m", "5d")}
GOLDAPI = "https://api.gold-api.com/price/XAU"
KRAKEN = "https://api.kraken.com/0/public/Depth?pair=PAXGUSD&count=5"
UA = {"User-Agent": "l2bot-divergence/0.1", "Content-Type": "application/json"}


# ---------------------------------------------------------------- statistics
def mean(xs):
    return sum(xs) / len(xs) if xs else float("nan")


def median(xs):
    s = sorted(xs)
    n = len(s)
    if not n:
        return float("nan")
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


def mad(xs, med):
    return median([abs(x - med) for x in xs]) if xs else float("nan")


def corr(a, b):
    n = min(len(a), len(b))
    if n < 3:
        return float("nan")
    a, b = a[:n], b[:n]
    ma, mb = mean(a), mean(b)
    va = sum((x - ma) ** 2 for x in a)
    vb = sum((y - mb) ** 2 for y in b)
    if va <= 0 or vb <= 0:
        return float("nan")
    cov = sum((x - ma) * (y - mb) for x, y in zip(a, b))
    return cov / math.sqrt(va * vb)


def beta(y, x):
    n = min(len(x), len(y))
    if n < 3:
        return float("nan")
    y, x = y[:n], x[:n]
    mx, my = mean(x), mean(y)
    vx = sum((v - mx) ** 2 for v in x)
    if vx <= 0:
        return float("nan")
    return sum((a - mx) * (b - my) for a, b in zip(x, y)) / vx


def log_returns(prices):
    return [math.log(prices[i] / prices[i - 1]) for i in range(1, len(prices)) if prices[i - 1] > 0]


def resample(series, step):
    """series: [(minute, price)] -> every `step`-th sample (bucket close)."""
    return [p for i, (_, p) in enumerate(series) if (i + 1) % step == 0]


# ---------------------------------------------------------------- transport
def post(url, payload, timeout=15):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=UA, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def get_json(url, timeout=15):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


# ---------------------------------------------------------------- sources
def hl_candles(coin="xyz:GOLD", interval="1m", hours=24):
    end = int(time.time() * 1000)
    start = end - hours * 3600 * 1000
    data = post(HL_INFO, {
        "type": "candleSnapshot",
        "req": {"coin": coin, "interval": interval, "startTime": start, "endTime": end},
    })
    return [(int(c["t"]), float(c["c"])) for c in data]


def gc_candles(interval="1m", rng="1d"):
    data = get_json(YAHOO.format(iv=interval, rg=rng))
    result = data["chart"]["result"][0]
    stamps = result["timestamp"]
    closes = result["indicators"]["quote"][0]["close"]
    out = []
    for ts, close in zip(stamps, closes):
        if close is not None:
            out.append((int(ts) * 1000, float(close)))
    return out


def align(a, b, bar_ms):
    """Bucket two (timestamp_ms, price) series onto the same bars, keep the overlap."""
    am = {int(t) // bar_ms: v for t, v in a}
    bm = {int(t) // bar_ms: v for t, v in b}
    common = sorted(set(am) & set(bm))
    return common, [am[m] for m in common], [bm[m] for m in common]


def hl_mid():
    data = post(HL_INFO, {"type": "l2Book", "coin": "xyz:GOLD"})
    bids, asks = data["levels"]
    return (float(bids[0]["px"]) + float(asks[0]["px"])) / 2, data.get("time")


def spot_ref(kind):
    if kind == "goldapi":
        d = get_json(GOLDAPI)
        return float(d["price"]), d.get("updatedAt")
    if kind == "paxg":
        d = get_json(KRAKEN)
        book = d["result"]["PAXGUSD"]
        bid = float(book["bids"][0][0])
        ask = float(book["asks"][0][0])
        return (bid + ask) / 2, None
    if kind == "mt5":
        import MetaTrader5 as mt5  # type: ignore

        tick = mt5.symbol_info_tick("XAUUSD")
        if tick is None:
            raise RuntimeError("symbol_info_tick('XAUUSD') returned None")
        return (tick.bid + tick.ask) / 2, datetime.fromtimestamp(tick.time_msc / 1000, tz=timezone.utc)
    raise SystemExit(f"unknown reference {kind!r}")


# ---------------------------------------------------------------- reports
def report_history(hours):
    common, p, f = align(hl_candles(hours=hours), gc_candles(), 60_000)
    if len(common) < 30:
        raise SystemExit(f"only {len(common)} aligned minutes - not enough to judge")

    perp_series = list(zip(common, p))
    fut_series = list(zip(common, f))

    basis = [(a - b) / b * 1e4 for a, b in zip(p, f)]
    med = median(basis)
    m = mad(basis, med)
    print(f"aligned minutes        : {len(common)}  ({hours}h window)")
    print(f"perp last / GC last    : {p[-1]:.2f} / {f[-1]:.2f}")
    print(f"basis (perp - GC)      : median {med:+.1f} bps  MAD {m:.1f}  "
          f"p5 {sorted(basis)[max(0, len(basis)//20)]:+.1f}  "
          f"p95 {sorted(basis)[min(len(basis)-1, len(basis)*19//20)]:+.1f}  "
          f"range [{min(basis):+.1f}, {max(basis):+.1f}]")
    print(f"basis beyond 3xMAD     : {sum(1 for b in basis if abs(b - med) > 3 * m) / len(basis) * 100:.1f}% of minutes")
    print(f"level correlation      : {corr(p, f):.4f}  <-- always ~1, useless as a gate")

    print("\nreturn correlation by sampling interval:")
    print(f"{'interval':>9} {'n':>5} {'corr':>7} {'beta':>7}")
    for step, label in ((1, "1m"), (5, "5m"), (15, "15m"), (30, "30m")):
        pr = log_returns(resample(perp_series, step))
        fr = log_returns(resample(fut_series, step))
        print(f"{label:>9} {len(pr):>5} {corr(pr, fr):>7.3f} {beta(pr, fr):>7.3f}")

    pr = log_returns(p)
    fr = log_returns(f)
    print(f"\nlead-lag (1m returns)  : perp leads GC {corr(pr[1:], fr[:-1]):+.3f} | "
          f"GC leads perp {corr(pr[:-1], fr[1:]):+.3f}")
    print("reading: >0.9 = proxy is usable; 0.5-0.8 = real basis risk; "
          "near 0 = different instrument")


def report_transfer(interval="1m"):
    """If the perp moves $X in one bar, how much does the reference move?

    This is the question that matters for size: you read the move off the perp
    book, then fill on a venue quoting a different (offset) price. The offset is
    additive and does not scale anything; the *transfer ratio* does.
    """
    iv, rg = IV_RANGE[interval]
    bar_ms = {"1m": 60_000, "5m": 300_000}[interval]
    hours = 24 if interval == "1m" else 120
    common, p, f = align(hl_candles(interval=interval, hours=hours), gc_candles(iv, rg), bar_ms)
    if len(common) < 60:
        raise SystemExit(f"only {len(common)} aligned bars - not enough to judge")

    rp, rf = log_returns(p), log_returns(f)
    sp = math.sqrt(mean([r * r for r in rp]))
    sf = math.sqrt(mean([r * r for r in rf]))
    print(f"aligned bars           : {len(common)} @ {interval} ({hours}h window)")
    print(f"perp last / GC last    : {p[-1]:.2f} / {f[-1]:.2f}  (offset {p[-1] - f[-1]:+.2f})")
    print(f"bar volatility         : perp ${sp * p[-1]:.2f} | GC ${sf * f[-1]:.2f} per bar")
    print(f"reference on perp      : {beta(rf, rp):.3f}  <- perp moves $10 => GC moves ${beta(rf, rp) * 10:.2f}")
    print(f"perp on reference      : {beta(rp, rf):.3f}")

    horizons = (0, 1, 3, 6)
    labels = ["same bar"] + [f"+{h * int(interval[:-1])}m" for h in horizons[1:]]
    print("\nmedian move of the reference, as % of a perp move of at least $X in one bar:")
    print(f"{'|move|':>7} {'events':>7} " + " ".join(f"{lab:>9}" for lab in labels))
    for thr in (1.0, 2.0, 5.0, 10.0):
        ratios, counts = [], []
        for h in horizons:
            vals = []
            for i in range(1, len(p)):
                if abs(p[i] - p[i - 1]) < thr:
                    continue
                j = i + h
                if j >= len(f):
                    continue
                vals.append((f[j] - f[i - 1]) / (p[i] - p[i - 1]))
            ratios.append(median(vals) if vals else float("nan"))
            counts.append(len(vals))
        if counts[0] < 5:
            continue
        print(f"{thr:>7.0f} {counts[0]:>7} " + " ".join(f"{100 * r:>8.0f}%" for r in ratios))

    print("\nsame-direction share (reference moved the way the perp moved):")
    print(f"{'|move|':>7} {'events':>7} " + " ".join(f"{lab:>9}" for lab in labels))
    for thr in (1.0, 2.0, 5.0, 10.0):
        shares, counts = [], []
        for h in horizons:
            same, total = 0, 0
            for i in range(1, len(p)):
                dp = p[i] - p[i - 1]
                if abs(dp) < thr:
                    continue
                j = i + h
                if j >= len(f):
                    continue
                total += 1
                same += 1 if (f[j] - f[i - 1]) * dp > 0 else 0
            shares.append(same / total if total else float("nan"))
            counts.append(total)
        if counts[0] < 5:
            continue
        print(f"{thr:>7.0f} {counts[0]:>7} " + " ".join(f"{100 * s:>8.0f}%" for s in shares))


def report_live(seconds, ref):
    print(f"sampling perp vs {ref} for {seconds}s every 1s ...")
    perp, spot, stamps = [], [], []
    ref_seen = set()
    started = time.time()
    while time.time() - started < seconds:
        try:
            mid, hl_ts = hl_mid()
            price, ref_ts = spot_ref(ref)
        except Exception as exc:
            print(f"  sample failed: {type(exc).__name__}: {exc}")
            time.sleep(1.0)
            continue
        perp.append(mid)
        spot.append(price)
        stamps.append(hl_ts)
        ref_seen.add(str(ref_ts))
        time.sleep(1.0)

    if len(perp) < 20:
        raise SystemExit(f"only {len(perp)} samples collected")

    basis = [(a - b) / b * 1e4 for a, b in zip(perp, spot)]
    med = median(basis)
    m = mad(basis, med)
    changes = len(ref_seen)
    print(f"\nsamples                : {len(perp)} over {seconds}s")
    print(f"perp / ref last        : {perp[-1]:.2f} / {spot[-1]:.2f}")
    print(f"basis (perp - ref)     : median {med:+.1f} bps  stdev "
          f"{math.sqrt(mean([(b - mean(basis))**2 for b in basis])):.1f}  "
          f"range [{min(basis):+.1f}, {max(basis):+.1f}]")
    print(f"distinct ref updates   : {changes}  (ref granularity limits basis precision)")
    if m > 0:
        print(f"|basis - median| / MAD : max {max(abs(b - med) for b in basis) / m:.1f}x")
    print(f"1s return correlation  : {corr(log_returns(perp), log_returns(spot)):.3f}")
    print("note: 1s correlation is biased DOWN by feed asynchrony (Epps effect) - "
          "do not use it as a gate.")


def main():
    ap = argparse.ArgumentParser(description="perp vs XAUUSD divergence check")
    ap.add_argument("--hours", type=int, default=24, help="history window in hours (1m bars)")
    ap.add_argument("--live", type=int, default=0, help="seconds of live sampling (0 = skip)")
    ap.add_argument("--ref", default="goldapi", choices=["goldapi", "paxg", "mt5"])
    ap.add_argument("--transfer", action="store_true", help="move-transfer analysis instead of history")
    ap.add_argument("--interval", default="1m", choices=sorted(IV_RANGE), help="bar size for --transfer")
    args = ap.parse_args()

    if args.transfer:
        report_transfer(args.interval)
    else:
        report_history(args.hours)
    if args.live > 0:
        print("\n" + "-" * 78)
        report_live(args.live, args.ref)


if __name__ == "__main__":
    main()
