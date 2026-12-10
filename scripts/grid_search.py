"""Grid search entry_score vs exit_score on the replay tape."""
import csv, sys, time
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from bot.config import Config
from dataclasses import replace
from scripts.optimize import _run_once, _temp_log_path, _cleanup

base = Config.load("config.replay-gold.toml")
base = replace(base, execution=replace(base.execution, mode="paper"))
base = replace(base, logging=replace(base.logging, level="ERROR"))

entries = [0.30, 0.35, 0.40]
exits = [0.35, 0.40, 0.45, 0.50]

rows = []
t0 = time.time()
for ei, e in enumerate(entries):
    for xi, x in enumerate(exits):
        if x <= e:
            continue
        from dataclasses import replace as R
        sig = replace(base.signal, entry_score=e, exit_score=x)
        cfg = replace(base, signal=sig)
        lp = _temp_log_path(f"grid_{ei}_{xi}")
        m = _run_once(cfg, lp)
        _cleanup(lp)
        row = {
            "entry_score": e,
            "exit_score": x,
            "trades": m["trades"],
            "wins": m["wins"],
            "win_rate": round(m["win_rate"], 3),
            "net": round(m["net"], 2),
            "profit_factor": round(m["profit_factor"], 2) if m["profit_factor"] != float("inf") else 999.0,
            "max_dd": round(m["max_dd"], 2),
            "avg_r": round(m["avg_r"], 3),
            "sharpe_r": round(m["sharpe_r"], 3),
            "error": m["error"],
        }
        rows.append(row)
        print(f"entry={e} exit={x}: trades={m['trades']} net={m['net']:+.2f} pf={m['profit_factor']:.2f} wr={m['win_rate']:.0%} dd={m['max_dd']:.2f}", flush=True)

out = ROOT / "logs" / "grid_search_results.csv"
out.parent.mkdir(parents=True, exist_ok=True)
with out.open("w", newline="", encoding="utf-8") as f:
    w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
    w.writeheader()
    for r in rows:
        w.writerow(r)
print(f"\nwrote {out}  ({len(rows)} combos, {time.time()-t0:.0f}s)")

# rank
ranked = sorted([r for r in rows if (r["trades"] or 0) >= 5],
                key=lambda r: (r["profit_factor"], r["net"], r["sharpe_r"]), reverse=True)
print("\nTOP 10:")
for r in ranked[:10]:
    print(f"  entry={r['entry_score']} exit={r['exit_score']}: net={r['net']:+.2f} pf={r['profit_factor']:.2f} wr={r['win_rate']:.0%} trades={r['trades']} dd={r['max_dd']:.2f} avgR={r['avg_r']:+.3f}")
