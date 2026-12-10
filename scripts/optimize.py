"""Monte Carlo / forward-run tuning harness for the bot.

    python scripts/optimize.py -c config.replay.toml --trials 80 --mc 2000
    python scripts/optimize.py -c config.replay.toml --trials 40 --walk-forward

Runs the engine in-process on the replay feed (no MT5, no network) for many
random parameter sets, ranks them, bootstraps the best one's trade outcomes,
and (optionally) does a time-split walk-forward. Writes a CSV of every trial
to logs/optimize_results.csv.
"""

from __future__ import annotations

import argparse
import csv
import logging
import math
import os
import random
import statistics
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

# Make the project importable when run as a script.
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bot.config import Config
from bot.engine import Engine
from bot.execution import build_broker
from bot.feeds import build_feed
from bot.tradelog import details_path
from bot.analysis import load as load_details

logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")


# ---- parameter space ---------------------------------------------------------
# Each entry: (section, key, list of candidate values). Sampled independently.
SPACE = {
    ("signal", "entry_score"): [0.25, 0.30, 0.35, 0.40, 0.45, 0.50, 0.55, 0.60, 0.65],
    ("signal", "exit_score"): [0.10, 0.15, 0.20, 0.30, 0.40, 0.50, 0.60],
    ("signal", "min_hold_s"): [0.0, 1.0, 3.0, 5.0, 10.0, 30.0, 60.0, 120.0],
    ("signal", "max_spread_ticks"): [20.0, 30.0, 40.0, 50.0, 60.0, 80.0],
    ("signal", "require_trend_alignment"): [False, True],
    ("signal", "cooldown_s"): [0.0, 5.0, 10.0, 30.0, 60.0],
    ("signal", "max_hold_s"): [0.0, 300.0, 600.0, 900.0],
    ("signal", "trend_lookback_s"): [30.0, 60.0, 120.0, 300.0],
    ("signal", "min_book_events"): [20, 30, 40],
    ("signal", "tp_sigma_mult"): [1.0, 1.5, 2.0, 3.0],
    ("signal", "sl_sigma_mult"): [1.5, 2.0, 3.0, 4.0],
    ("signal", "vol_horizon_s"): [15.0, 30.0, 60.0, 120.0],
    ("signal", "tp_cost_mult"): [0.0, 2.0, 3.0, 5.0],
    ("risk", "max_daily_trades"): [0, 5, 10, 20],
    ("risk", "cooldown_after_loss_s"): [0.0, 60.0, 120.0, 300.0],
    ("risk", "max_daily_loss_pct"): [1.0, 2.0, 3.0],
}


def _apply_overrides(cfg: Config, params: dict) -> Config:
    risk = cfg.risk
    signal = cfg.signal
    for (section, key), value in params.items():
        if section == "risk":
            risk = replace(risk, **{key: value})
        elif section == "signal":
            signal = replace(signal, **{key: value})
    return replace(cfg, risk=risk, signal=signal)


def _run_once(cfg: Config, trade_log_path: Path) -> dict:
    """Run the engine in-process; return a metrics dict."""
    cfg = replace(cfg, logging=replace(cfg.logging, trade_log=str(trade_log_path), level="WARNING"))
    feed = build_feed(cfg.feed, cfg.symbol)
    broker = build_broker(cfg.execution, cfg.symbol, mapping=cfg.mapping, source=cfg.signal_instrument())
    engine = Engine(cfg, feed, broker)
    try:
        engine.run()
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc), "trades": 0, "net": 0.0, "win_rate": 0.0,
                "profit_factor": 0.0, "max_dd": 0.0, "avg_r": 0.0, "sharpe_r": 0.0}

    detail = details_path(cfg.logging.trade_log)
    rows = load_details(detail) if detail.exists() else []
    pnls = [float(r.get("pnl", 0) or 0) for r in rows]
    trades = len(pnls)
    wins = sum(1 for p in pnls if p > 0)
    gross_win = sum(p for p in pnls if p > 0)
    gross_loss = -sum(p for p in pnls if p < 0)
    pf = (gross_win / gross_loss) if gross_loss > 0 else (float("inf") if gross_win > 0 else 0.0)
    net = sum(pnls)
    # max drawdown on cumulative pnl
    cum = 0.0
    peak = 0.0
    max_dd = 0.0
    for p in pnls:
        cum += p
        peak = max(peak, cum)
        max_dd = max(max_dd, peak - cum)
    rs = [float(r.get("r_multiple", 0) or 0) for r in rows]
    avg_r = (sum(rs) / len(rs)) if rs else 0.0
    if len(rs) >= 2:
        sd = statistics.pstdev(rs)
        sharpe = (statistics.fmean(rs) / sd) if sd > 0 else 0.0
    else:
        sharpe = 0.0
    return {
        "error": "",
        "trades": trades,
        "wins": wins,
        "win_rate": (wins / trades) if trades else 0.0,
        "net": net,
        "profit_factor": pf if math.isfinite(pf) else 999.0,
        "max_dd": max_dd,
        "avg_r": avg_r,
        "sharpe_r": sharpe,
        "rows": rows,
        "pnls": pnls,
    }


def _temp_log_path(tag: str) -> Path:
    d = ROOT / "logs"
    d.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f"opt_{tag}_", suffix=".csv", dir=d)
    os.close(fd)
    Path(name).unlink(missing_ok=True)  # engine recreates
    return Path(name)


def _cleanup(path: Path) -> None:
    path.unlink(missing_ok=True)
    details_path(path).unlink(missing_ok=True)


def run_search(cfg: Config, trials: int, seed: int) -> list[dict]:
    rng = random.Random(seed)
    keys = list(SPACE.keys())
    results = []
    for i in range(trials):
        params = {k: rng.choice(SPACE[k]) for k in keys}
        trial_cfg = _apply_overrides(cfg, params)
        log_path = _temp_log_path(f"{i:04d}")
        m = _run_once(trial_cfg, log_path)
        _cleanup(log_path)
        row = {"trial": i}
        row.update({f"{s}.{k}": v for (s, k), v in params.items()})
        row.update({kk: m[kk] for kk in ("trades", "wins", "win_rate", "net", "profit_factor", "max_dd", "avg_r", "sharpe_r", "error")})
        results.append(row)
        # keep the trade rows of the best so far? store pnls separately not in csv
        print(f"trial {i + 1}/{trials}: trades={m['trades']} net={m['net']:+.2f} pf={m['profit_factor']:.2f} dd={m['max_dd']:.2f} err={m['error'] or '-'}", flush=True)
    return results


def _rank(results: list[dict]) -> list[dict]:
    # Prefer profit factor, then net pnl, then sharpe; require >= 5 trades.
    def key(r):
        trades = r.get("trades", 0) or 0
        if trades < 5:
            return (-1, -1e9, -1e9, -1e9)
        return (0, r.get("profit_factor", 0), r.get("net", 0), r.get("sharpe_r", 0))
    return sorted(results, key=key, reverse=True)


def monte_carlo(cfg: Config, seed: int, n: int) -> None:
    """Bootstrap the config's own trade outcomes by re-running it once."""
    log_path = _temp_log_path("mc")
    m = _run_once(cfg, log_path)
    _cleanup(log_path)
    pnls = m.get("pnls", [])
    _bootstrap(pnls, seed, n, label=f"re-run of {cfg.logging.trade_log}")


def _bootstrap(pnls: list[float], seed: int, n: int, label: str = "") -> None:
    """Resample the trade list with replacement and report the outcome spread."""
    if len(pnls) < 3:
        print(f"Monte Carlo: only {len(pnls)} trade(s) in {label or 'the sample'} - not enough to bootstrap.")
        print("  record a longer session with: python scripts/record_books.py --minutes 30")
        return
    rng = random.Random(seed)
    nets = []
    maxdds = []
    for _ in range(n):
        sample = [rng.choice(pnls) for _ in pnls]
        cum = 0.0
        peak = 0.0
        dd = 0.0
        net = 0.0
        for p in sample:
            net += p
            cum += p
            peak = max(peak, cum)
            dd = max(dd, peak - cum)
        nets.append(net)
        maxdds.append(dd)
    nets.sort()
    maxdds.sort()
    def q(xs, p):
        return xs[max(0, min(len(xs) - 1, int(p * (len(xs) - 1))))]
    print("\nMonte Carlo bootstrap ({} paths, {} trades each):".format(n, len(pnls)))
    print("  net PnL   p5={:+.2f}  p50={:+.2f}  p95={:+.2f}".format(q(nets, 0.05), q(nets, 0.5), q(nets, 0.95)))
    print("  max DD    p5={:.2f}  p50={:.2f}  p95={:.2f}".format(q(maxdds, 0.05), q(maxdds, 0.5), q(maxdds, 0.95)))
    print("  observed net={:+.2f} trades={} (bootstrap from {})".format(sum(pnls), len(pnls), label))


def _split_csv(src: Path, train_path: Path, test_path: Path, ratio: float) -> None:
    """Split price-level CSV into train/test by unique timestamp, preserving header."""
    with src.open(newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        header = next(reader)
        rows = list(reader)
    ts_idx = header.index("ts")
    unique = []
    seen = set()
    for r in rows:
        if r[ts_idx] not in seen:
            seen.add(r[ts_idx])
            unique.append(r[ts_idx])
    cut = int(len(unique) * ratio)
    train_ts = set(unique[:cut])
    test_ts = set(unique[cut:])
    with train_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header)
        for r in rows:
            if r[ts_idx] in train_ts:
                w.writerow(r)
    with test_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header)
        for r in rows:
            if r[ts_idx] in test_ts:
                w.writerow(r)


def walk_forward(cfg: Config, trials: int, seed: int) -> None:
    src = Path(cfg.feed.csv_path)
    if not src.is_absolute():
        src = ROOT / src
    if not src.exists():
        print("walk-forward needs a csv feed")
        return
    tmp = Path(tempfile.mkdtemp(dir=ROOT / "logs"))
    train_csv = tmp / "train.csv"
    test_csv = tmp / "test.csv"
    _split_csv(src, train_csv, test_csv, 0.7)
    print(f"walk-forward: train={train_csv} test={test_csv}")

    # train
    train_cfg = replace(cfg, feed=replace(cfg.feed, csv_path=str(train_csv), loop_replay=False))
    print("== TRAIN ==")
    res = run_search(train_cfg, trials, seed)
    ranked = _rank(res)
    best = ranked[0]
    print("best train params:")
    for k, v in best.items():
        if "." in k and k not in ("error",):
            print(f"  {k} = {v}")
    # evaluate best on test
    params = {}
    for (s, k) in SPACE.keys():
        params[(s, k)] = best[f"{s}.{k}"]
    test_cfg = _apply_overrides(replace(cfg, feed=replace(cfg.feed, csv_path=str(test_csv), loop_replay=False)), params)
    log_path = _temp_log_path("wf_test")
    m = _run_once(test_cfg, log_path)
    _cleanup(log_path)
    print("== TEST (best train params) ==")
    print("  trades={} net={:+.2f} pf={:.2f} dd={:.2f} wr={:.0%} avgR={:+.2f}".format(
        m["trades"], m["net"], m["profit_factor"], m["max_dd"], m["win_rate"], m["avg_r"]))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("-c", "--config", default="config.replay.toml")
    ap.add_argument("--trials", type=int, default=60)
    ap.add_argument("--mc", type=int, default=0, help="bootstrap paths for Monte Carlo (0 to skip)")
    ap.add_argument("--mc-file", default="", help="bootstrap PnL from an existing <stem>_details.csv instead of re-running")
    ap.add_argument("--csv", default="", help="replay this book CSV instead of the config's feed")
    ap.add_argument("--walk-forward", action="store_true")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--out", default="logs/optimize_results.csv")
    args = ap.parse_args()

    cfg = Config.load(args.config)
    # force paper + csv replay safety: ensure mode paper
    cfg = replace(cfg, execution=replace(cfg.execution, mode="paper"))
    if args.csv:
        cfg = replace(
            cfg,
            feed=replace(cfg.feed, type="csv", csv_path=args.csv, replay_speed=0.0, loop_replay=False),
        )

    if args.mc_file:
        pnls = [float(r.get("pnl", 0) or 0) for r in load_details(args.mc_file)]
        _bootstrap(pnls, args.seed, args.mc or 2000, label=args.mc_file)
        return 0

    if args.walk_forward:
        walk_forward(cfg, args.trials, args.seed)
        if args.mc:
            # mc on full data with reverted config (baseline)
            monte_carlo(cfg, args.seed, args.mc)
        return 0

    results = run_search(cfg, args.trials, args.seed)
    ranked = _rank(results)

    out_path = ROOT / args.out
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(results[0].keys()))
        w.writeheader()
        for r in results:
            w.writerow(r)
    print(f"\nwrote {out_path}")

    print("\nTOP 10 (by profit factor, then net pnl; >=5 trades):")
    for r in ranked[:10]:
        print("  trials={} net={:+.2f} pf={:.2f} dd={:.2f} wr={:.0%} trades={} sharpe={:+.2f}".format(
            r["trial"], r["net"], r["profit_factor"], r["max_dd"], r["win_rate"], r["trades"], r["sharpe_r"]))
        print("     " + " ".join(f"{k}={r[k]}" for k in r if "." in k))

    if args.mc:
        # Re-run the best config for its trade list.
        best = ranked[0]
        params = {}
        for (s, k) in SPACE.keys():
            params[(s, k)] = best[f"{s}.{k}"]
        best_cfg = _apply_overrides(cfg, params)
        monte_carlo(best_cfg, args.seed, args.mc)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
