# XAUUSD Level 2 trading bot

Order-book (Level 2) strategy for gold, scored on real depth and executed on
MetaTrader 5 spot XAUUSD.

```
feed (L2 book)  ->  ImbalanceStrategy  ->  RiskManager  ->  broker (MT5 / paper)
```

---

## First, the Level 2 reality for XAUUSD

**There is no real Level 2 book for spot XAUUSD.** Spot gold is an OTC market: no
exchange publishes a consolidated order book, and your MT5 broker is a price maker,
not a matching engine. What brokers call "Depth of Market" on XAUUSD falls into three
buckets:

| What you see | Reality |
|---|---|
| MT5 DOM on a *futures* / exchange-traded symbol | Real depth — the terminal subscribes to the venue book |
| MT5 DOM on OTC XAUUSD from a liquidity-providing broker | Sometimes real aggregated LP depth; often a **synthetic ladder** built from bid/ask with no size |
| Generic "Level 2 heatmaps" sold for XAUUSD | Usually a gold futures book, or a modelled/estimated ladder |

MT5 documents this explicitly: for OTC instruments the DOM "can be formed based on the
quotes of the broker … If the broker does not provide volumes, the DOM window functions
as a scalping tool … displays price levels calculated based on the Bid and Ask prices".
([MetaTrader 5 Help — Depth of Market](https://www.metatrader5.com/en/terminal/help/trading/depth_of_market))

So the bot never assumes the MT5 book is real. It takes **the book from wherever you
can actually get depth** and executes on MT5. `python -m bot doctor` tells you whether
your broker's book is worth using.

## Recommended sources, best first

### 1. Databento — COMEX gold futures `GC`, MBP-10 *(recommended for building the bot)*

Real 10-level CME Globex depth (`mbp-10` = L2, `mbo` = full L3), live **and**
historical, one Python client, no venue negotiations.

- Catalog: <https://databento.com/catalog/cme/GLBX.MDP3/futures/GC>
- Schemas: <https://databento.com/docs/schemas/whats-a-schema>
- Live client: <https://databento.com/docs/api-reference-live/client/live>
- Pricing: pay-as-you-go historical, Standard live plan from **$199/month**
  (<https://databento.com/pricing>)
- Access: `export DATABENTO_API_KEY=...`, then `feed.type = "databento"`

Why it works for a XAUUSD bot: `GC` is the deepest gold order book in the world,
correlates with spot to within the futures/spot basis intraday, and the strategy only
uses *relative* book shape (imbalance, queue changes, spread in ticks) — so the basis
cancels and no price conversion is needed. Treat it as context/leading signal, not as
"the book you trade against".

### 2. LMAX Group — real spot `XAU/USD` depth *(best if you want genuine spot gold L2)*

Firm, executable depth from a central limit order book — the actual spot metal book,
10 levels, 1 ms / 10 ms / 100 ms snapshots, London/New York/Tokyo.

- Product matrix: <http://www.lmax.com/global/market-data-access>
- Free historical listings (L2 and disaggregated L3, incl. metals): Snowflake
  Marketplace, e.g.
  <https://app.snowflake.com/marketplace/listing/GZTDZUQB3W/lmax-group-fx-level-2-market-data>
- Live streaming is a commercial agreement (FIX / REST / Java): `marketdatasales@lmax.com`

Practical path: pull the free historical L2 from Snowflake, export to CSV, replay it
with `feed.type = "csv"` to design and validate the strategy; talk to LMAX sales if you
want it live.

### 3. CME DataMine — historical GC market depth (FIX)

Licensed historical depth files, no live stream, priced per product/month — accurate
but expensive: <https://datamine.new.cmegroup.com/catalog/dataset/81e461dae2c22b1b1590bcdd9f10c83f>

### 4. Algoseek — futures depth, 10 levels since 2015

Historical + real-time CME reseller, positional (best for research/backtests):
<https://algoseek.com/>

### 5. Your broker's MT5 DOM — free, verify before trusting

Zero cost, and it is the only feed that reflects *your* executable liquidity. Run the
doctor first.

### 6. Binance `XAUUSDT` — free, keyless gold perpetual (`feed.type = "binance"`)

No key, no account, 20 levels a side, tick granularity, REST or WebSocket. Measured
against every free gold book we could reach:

| Book | Spread | Top-10 depth / side | Levels |
|---|---|---|---|
| **Hyperliquid `xyz:GOLD`** (HIP-3 perp) | **0.45 bps** | **258 oz bid / 234 oz ask** | 20 |
| OKX `XAUT/USDT` | 0.46 bps | 28 / 11 oz | 20 |
| Bitfinex `XAUT/USD` | 9.56 bps | 23 / 8 oz | 25 |
| OKX `PAXG/USDT` | 1.37 bps | 8 / 8 oz | 20 |
| Crypto.com `PAXG/USD` | 1.00 bps | 4 / 3 oz | 20 |
| Kraken `PAXG/USD` | 1.87 bps | 3 / 2 oz | 20 |

One XAUUSD lot is 100 oz, so the tokenized-spot books are a fraction of a lot deep —
real, free, but too thin to be a signal source. The Hyperliquid perp is the only free
book with real size. It is a **perpetual**, not spot: funding, 24/7 trading, and a
basis that widens while spot gold is closed. Signals use relative book shape, so the
basis cancels.

```bash
python -m bot serve -c config.gold-perp.toml --port 8787   # live free book, paper fills
```

### On SwiftEdge

[SwiftEdge](https://swiftedge.uk/developers) is a free front end over these same
perpetual books (Hyperliquid/Lighter). Its keyless JSON API is useful context — walls,
positioning, funding, liquidations — but `price_step: 2.0` (book bucketed into $2
bands), ~10 s freshness and a pre-computed `imbalance` field mean it cannot drive this
strategy's touch-level order flow. Use it as a filter, not a feed.

## Install

Windows is required for live execution (the `MetaTrader5` package talks to a running
terminal). Everything else — strategy, risk, replay backtests, paper trading — runs on
any OS.

```bash
python -m venv .venv
.venv\Scripts\activate            # Windows
# source .venv/bin/activate       # macOS / Linux
pip install -r requirements.txt
pip install -r requirements-optional.txt   # only for the Databento feed
```

## Run

```bash
# 1. Is my broker's XAUUSD Level 2 real?
python -m bot doctor -c config.toml

# 2. Replay the bundled synthetic sample (no MT5, any OS)
python scripts/make_sample_l2.py
python -m bot run -c config.replay.toml

# 3. Paper trading on a live feed (real books, simulated fills)
python -m bot run -c config.toml --paper

# 4. Live MT5 execution, on a demo account first
python -m bot run -c config.toml --live

# 5. Dashboard (glass UI) on http://127.0.0.1:8787
python -m bot serve -c config.demo.toml --port 8787

# 6. Live free Level 2 feed (no API key), paper fills
python -m bot serve -c config.gold-perp.toml --port 8787
```

### Windows one-click scripts

Three launchers, all reading `config.gold-perp.toml`, each asking for the lot size first:

| script | what it starts |
|---|---|
| `start_paper.bat` | `bot run --paper` in this window — simulated orders |
| `start_live.bat` | `doctor` preflight, then `bot run --live` (type `LIVE` to confirm) |
| `start_dashboard.bat` | `bot serve` — engine plus the glass UI on <http://127.0.0.1:8787> |

| Answer at the prompt | Result |
|---|---|
| press ENTER | size each trade from `risk_per_trade_pct` (the config default) |
| `0.01` | trade exactly 0.01 lots on every order |

A fixed size is still floored to the broker's `lot_step` and clamped to its
`min_lot` / `max_lot`, so `0.015` with a `0.01` step travels as `0.01`.
`start_dashboard.bat` reads `[execution] mode` and asks you to type `LIVE` only when that
mode is `live`, since the browser's Start button then sends real orders.

The same override works from any shell, and on the dashboard process:

```bash
python -m bot run -c config.gold-perp.toml --paper --lots 0.01
python -m bot run -c config.gold-perp.toml --live  --lots 0.01
python -m bot serve -c config.gold-perp.toml --port 8787 --lots 0.01
```

To keep a size without passing it every time, set `fixed_lots` in `[risk]`
(`0.0` = size from `risk_per_trade_pct`).

Config: copy `config.example.toml` to `config.toml` (git-ignored) and edit. Unknown
keys raise at startup, so a typo cannot silently fall back to a default.

Key switches:

```toml
[feed]
# type = "hyperliquid" # free keyless 20-level gold perp book (no key, real depth)
type = "mt5"           # broker DOM, free - verify with doctor
# type = "databento"   # COMEX GC MBP-10, real L2 - needs DATABENTO_API_KEY
# type = "csv"         # LMAX / vendor export replay

[execution]
mode = "paper"      # paper | live
```

## Dashboard

`python -m bot serve -c config.toml` starts the engine in a background thread and
serves a single-page glassmorphic UI on `http://127.0.0.1:8787` — no npm, no build
step, no extra dependencies (`http.server` + plain HTML/CSS/JS).

- **Depth ladder** — top 10 levels per side, size bars, touch highlighted, live spread
- **Signal** — score needle on a sell↔buy scale plus the three component scores
- **Regime** — the live trend gate: **Uptrend** / **Downtrend** (green / red) mean the
  entry gate would allow buys / sells, **Flat** (amber) means the mid has not moved over
  the lookback and both sides are vetoed, and **Warming up** / **Off** (grey) mean the
  lookback has not filled yet / trend alignment is disabled
- **Position** — side, lots, entry/stop/target, floating PnL
- **Risk budget** — how much of today's loss cap is used, limits, halt reason
- **Equity curve** + **activity feed** (opens, flips, closes, rejects)
- **Start/Stop** buttons drive the engine thread over `POST /api/engine`
- **Venue dropdown** — switch `paper` ↔ `live · MT5` from the toolbar; a switch to live
  asks for confirmation and restarts the engine on the new broker. Locked while the
  engine runs — stop it first to change the venue
- **Lot size stepper** — a number field that moves in 0.01 steps (arrow keys or the
  spinner work too); leave it empty for `auto · risk %`, and `--lots` values show up
  here as well. Also locked while the engine runs: the size is fixed for the whole session
- **Close position** — flattens at market right away (no confirmation prompt); enabled
  only while a position is open and the engine is running
- **Trade history tab** — every closed round trip from the per-trade detail log, newest
  first: trade id, close time, side, lots, entry/exit, hold, exit reason, R and PnL, over
  a strip of totals (net PnL and expectancy, trade count with the win/loss split, win
  rate, profit factor, average R with best/worst, average hold and lots traded). It reads
  the CSV on each visit, so it survives restarts and shows trades taken before the
  dashboard was opened; a close appears while the tab is open without a page reload
- **Settings tab** — every editable knob in one place: daily trade cap and the
  one-position filter (each with a switch; off = no cap), risk % per trade, daily loss
  cap, cooldown, trading days and session window, martingale, the whole signal block and
  the execution slippage/retry limits. Gates marked *live* are pushed into the running
  engine as soon as you save; the rest are written to `<config>.settings.json` and used
  the next time the engine starts. Only values that differ from the TOML file are stored,
  so hand edits to the config still apply everywhere you have not overridden. A stored
  value beats the TOML on every start, so each one that differs is logged at startup
  (`saved setting risk.max_daily_trades=0 overrides toml 5`) — if the file you edited
  and the settings actually in force disagree, that line names the winner

JSON API: `GET /api/state`, `GET /api/health`, `GET /api/trades` (closed trades +
summary), and `POST /api/engine` with
`{"action":"start"}`, `{"action":"stop"}`, `{"action":"mode","mode":"paper"|"live"}`,
`{"action":"lots","lots":0.01}`, or `{"action":"close"}`.
The server binds to loopback by default; pass `--host 0.0.0.0` only if you need it
reachable from another machine (e.g. inside a VM).

Use `config.demo.toml` to see it move without MT5: it loops the synthetic sample at
25× speed.

## How the strategy works

`bot/strategy/imbalance.py` blends three microstructure signals into a score in
`[-1, 1]`:

1. **Depth imbalance** — distance-weighted bid vs ask size over the top N levels,
   exponentially smoothed. Resting liquidity on one side is the single most studied
   short-horizon signal in limit order books.
2. **Order-flow imbalance (OFI)** — signed change in size at the touch between
   snapshots, normalised by its own recent magnitude. Distinguishes liquidity being
   *added* from liquidity being *pulled*.
3. **Microprice edge** — size-weighted mid vs arithmetic mid, scaled by half-spread.

Entry when `|score| >= entry_score`, spread is inside `max_spread_ticks`, and at least
`min_book_events` snapshots have been seen.

Stops and targets come from the stream, not from a chart, because there is no timeframe
here: a trade holds for minutes, so a 1-minute bar's range measures a horizon the trade
never lives on. **σ** is the mean absolute change of the mid between
`vol_sample_s` buckets over `vol_window_s`, scaled to a Gaussian σ (x √(π/2)) and then
to `vol_horizon_s` by √(horizon/sample) — the random-walk scaling a book desk uses to ask
"how far can this go while I hold it". Mean-absolute rather than variance, because one
3-sigma tick should not set the next minute of brackets and a tape that walks one way in
equal steps still has risk. The **target** is `tp_sigma_mult = 2.0` x σ over
`vol_horizon_s = 600`, and it has to clear `tp_cost_mult = 3.0` x (spread +
`cost_extra_ticks`) or the entry is skipped: a target that cannot pay for the round trip
is not a trade. The horizon is the knob that sets trade size in price terms — σ scales
with √time, so 2σ over 60s was $0.40-0.80 while 2σ over 600s is $2-3 on gold, the same
measurement asked about a move worth holding for. The **stop** is the widest of
`sl_sigma_mult = 1.2` x σ, `sl_spread_mult = 2.0` x spread, and the distance that eats
`depth_mult = 3.0` touch-sizes of adverse depth — the price at which the book's own
liquidity is exhausted. It must stay inside the target: when the spread or the depth
floor puts it wider, the trade risks more than it can pay and is skipped (`risk` in the
journal), the same rule as a target that cannot pay the spread. A stop wider than the
target is the trade one loss undoes several wins to make. `vol_min_buckets = 60` is about
a minute of books before the first entry.

### The exit ladder

A trade ends in one of five ways, and none of them is a small pullback:

| exit | where | what it is |
| --- | --- | --- |
| `stop_loss` | sent with the order | `sl_sigma_mult` x σ (the risk the position was sized on) |
| `imbalance_flip` | engine-side close | the safety net: the book turns hard **and** the trade is already deep in the loss |
| `trail` | engine-side close | the profit floor described below |
| `take_profit` | sent with the order | `tp_sigma_mult` x σ |
| `max_hold` | engine-side close | a backstop for a position that outlived its bracket |

The reason the old build never reached a $2-3 target is visible in its own log: every
trade that did not run immediately was closed for -$0.20 to -$0.50 by an order-flow
exit (`exit_on_flip`, `momentum_decay`) that fired on 5s of noise - a tenth of the risk
and a sixth of the target. A rule like that does not protect the account, it guarantees
the small loss: it converts every trade into "run at once or pay a scratch", and the
target is never given the minutes it needs.

### The flip, as a safety net

Some sessions run with `use_sl = false`, on purpose: in a chopped book the stop is hit
by noise that the trade recovers from. Without a stop something else has to end a wrong
trade, or one reversal is unbounded. That is what `exit_on_flip` is for now, and it is
the reason it cannot fire on a pullback — it needs **all** of:

1. `exit_score` (0.55) against the position, which is a stronger book than `entry_score`
   (0.40). A score that would not open a trade is not allowed to close one.
2. the trade `exit_min_loss_r` (0.75) of a risk unit into the loss — three quarters of
   the way to the stop it *would* have had, which is still measured and still sizes the
   position when no stop is sent.
3. the trade not in profit. A winner is left to its target and the trail.

So a $0.40 pullback is 0.13R and never qualifies, however hard the book looks; a trade
that is 0.8R down with the book turned over is closed at that loss instead of being left
to run. With the stop on as well, the flip is a second brake that gets out a quarter of
a risk unit before the stop would; with it off, the flip **is** the brake, and
`exit_min_loss_r` is the number that caps the loss. Want it to act sooner? Lower
`exit_min_loss_r` in the Settings tab to 0.5 and the flip takes the trade at half a risk
unit instead of three quarters.

The stop is the brake for a loser, and **`trail` is the brake for a winner**. Once the
position has run `trail_start_r = 0.75` risk units in its favour, the exit floor
follows the best price the trade has printed, kept `trail_r = 0.6` risk units behind
it. The floor only ratchets up, and because the trail distance is shorter than the
start it is armed at, the first floor sits `0.75 - 0.6 = 0.15R` **above** the fill —
more than the spread — so a trade that ever ran that far can only close green instead
of handing the whole run back to the stop. By the +1.5R target the floor is at +0.9R.
Both settings are in risk units, so they scale with the instrument and the tape and
need no tuning per symbol; `0` in either switches the trail off. The resting stop is
left where it was sent — the trail is an engine-side market close on the first book
that trades back through the floor, and the broker's stop is the backstop if the loop
stops running (terminal closed, feed stalled).

`exit_momentum_s` (the 5-second microprice decay) stays **off** in the live config: it
was the exit that turned every trade into "run at once or pay a scratch", and the flip
at 0.55/0.75R already covers the ground it was meant to cover, without firing on a
wobble. If it is ever switched back on it is guarded by the same `exit_min_loss_r`, so it
too may only close a trade that is already most of the way to its stop.

Each bracket can be switched off on its own: `use_sl = false` sends no stop and
`use_tp = false` sends no target, so the position is closed by the trail, a book flip
(if enabled) or the time stop. The stop distance is still the risk unit — the lot
sizer, the trail and the trade log's `risk_amount` / R multiple keep using the stop the
trade *would* have had, even when no stop is placed. With the stop off, a floating loss
is not capped anywhere; the trail does not help there, since it only ever closes a
trade in profit. The config is rejected if `use_sl = false` also turns off
`exit_on_flip` and `exit_momentum_s` and leaves `max_hold_s = 0`, because then nothing
could close a loser at all.

The live config ships with **both** brackets on, and tighter than the defaults:
`tp_sigma_mult = 1.5` over `vol_horizon_s = 600` (about $2-3 on the tape this bot was
logged on) against a `sl_sigma_mult = 1.0` brake, so a win pays 1.5 losses. The stop is
the risk the target is paid for — the old 3σ brake was wide because the flip exit, not
the stop, was doing the work. The stop (or, when it is switched off, the deep flip) is
the only thing that can close a trade at a loss, the trail is the only thing that can
close one in profit, and `max_hold_s = 7200` (twelve σ horizons) is a backstop for a
position that outlived its bracket rather than a way to take a trade off in the middle of
its window.

## What gets logged

Two files, written side by side for every session:

- `logs/<name>_trades.csv` — the *event* journal: one row per fill, rejection, skipped
  signal (with the gate that blocked it) and close.
- `logs/<name>_trades_details.csv` — one row per **closed round trip**, which is what
  you actually tune against: entry timestamp and session (`asia`, `london`,
  `london_ny_overlap`, `new_york`, `off_hours`), side, lots, entry/exit price, SL/TP and
  planned R; the entry snapshot (score, imbalance, OFI, microprice, spread, volatility,
  trend delta, and the human-readable reason); the risk context (equity, money at risk,
  loss streak, trades already taken); the exit snapshot and the exit reason
  (`stop_loss`, `take_profit`, `trail`, `imbalance_flip`, `momentum_decay`, `max_hold`,
  `manual`, `stop_out`, `broker_exit`); holding time, PnL, R multiple, and the
excursion in between — MFE/MAE
  in currency and in R.

Group it before changing any number:

```
python -m bot analyse -c config.gold-perp.toml
```

That prints win rate, net, average R and average MFE/MAE by session, exit reason, side,
`|entry score|` bucket and holding time. It also calls out trades that reached +1R and
still closed red (an exit problem) and trades that went −0.8R before closing (an entry
problem). `--file` reads another detail CSV, so two sessions can be compared directly.

## What gates an entry

Every book goes through these in order, all inside `bot/strategy/imbalance.py`. A gate
that rejects sets `blocked_reason` and `blocked_code`, and the engine writes the
transition to the journal (`logs/<name>.csv`, `event=skipped`, `note="strategy: ..."`)
and to the dashboard event feed. So a filter that has never fired is visible, and so is
one that fires constantly.

| gate | setting | rejects when |
| --- | --- | --- |
| warm-up | `min_book_events` | fewer books seen than the warm-up count |
| spread | `max_spread_ticks` | execution spread wider than the ceiling |
| score | `entry_score` | the absolute imbalance score is below the threshold (a flat 0.000 has no side) |
| trend (regime) | `require_trend_alignment`, `trend_lookback_s`, `trend_min_t`, `trend_min_ticks`, `trend_fast_s` | the microprice slope over the lookback is flat (not above its own noise), points the other way, or is contradicted by the fast window |
| taker flow | `trend_use_flow`, `trend_flow_min` | taker volume (CVD from Binance `aggTrades`) is against the signal by more than the limit |
| tape (executed prices) | `trend_use_tape`, `trend_tape_min_prices` | the 1s-VWAP slope of taker prints contradicts the book's slope (backfilled at startup, so no warmup) |
| L2 momentum | `entry_momentum_s`, `entry_momentum_min_ticks` | the microprice has not travelled the required number of ticks in the entry's direction over the momentum window, or the score is already fading (0 window = off) |
| cooldown | `cooldown_s` | another entry fired too recently |
| volatility | `vol_sample_s`, `vol_window_s`, `vol_min_buckets` | fewer sampled seconds than `vol_min_buckets`, so no σ and no bracket (60 = about a minute of warmup) |
| cost | `tp_cost_mult`, `cost_extra_ticks` | the target cannot clear that many round trips (spread + commission): the quoted market is too expensive for the edge |

A separate pause after every closed trade, `risk.cooldown_after_trade_s` (10 minutes in
the live config), is enforced by `bot/risk.py` rather than the strategy, so it also
covers entries the strategy would otherwise take on the next book.

The L2 momentum gate exists because of what a day of live paper fills looked like: all
27 trades exited on `imbalance_flip` after a median of 12s, at the touch, and only 6 of
them ever saw the 5.00 target. The score is a snapshot - one heavy side of the book
lifts it, the same side being pulled a book or two later drops it - so a fill on the
spike is often a fill on the fade. The 60s trend does not help here: it describes the
last minute, not the next ten seconds. Above 0, `entry_momentum_s` makes the entry show
that it is *continuing*: the microprice must have covered `entry_momentum_min_ticks` in
the trade's direction over that window, and the score must not have faded by more than
0.05 meanwhile. It is a confirmation, not a guarantee - nothing makes a target certain -
but it rejects the entry whose move has already happened.

The exit is the other half of the same log, and it is the part that was never fixed.
Every one of those 27 trades left on `imbalance_flip`; raising `exit_score` to 0.35 only
moved the trigger, and the 5s/40-tick `exit_momentum_s` that replaced it had the same
shape - any trade that did not run immediately was closed for -$0.20 to -$0.50. The
session that finally settled it moved $16 in fifteen minutes and still had every trade
closed as `momentum_decay` in loss: a $0.40 move against a $1.90 stop is 5 seconds of
noise, so the rule was not cutting dead trades, it was cutting the entry itself. The
decay exit is off in the live config now, the flip is back only as the deep-loss safety
net (0.55 against an entry's 0.40, and never on a trade less than 0.75R down), and the
trade is otherwise decided by its own brackets plus the profit trail (see **The exit
ladder** above). `max_daily_trades = 15` and the
10-minute post-trade pause together mean a test session cannot be confused with a live
one: the pause holds entries to about six an hour whatever the daily cap says.

The second session (15 trades, 08:48–10:37, the same day) is what resized the bracket,
and it is worth reading as a warning about the switches. Nine winners against six losers
still came to only +$2.90, for two reasons. The stop was **switched off**
(`use_sl = false`, every row of the log has `sl_price = 0.0` next to a real `tp_price`),
and that one setting is the whole loss tail: trade 11 was left to run to −1.48R,
−$22.25, where the bracket would have closed it at −$15. With only the stop back on the
same entries come to +$10.15. And the target was unreachable: 0 of the 15 trades saw
5.00 points, the best managed 4.21, and the median favourable excursion on a winner was
0.59 points. A bracket the tape cannot reach is not a target, it is a trade that always
ends on the flip. The fix is not a smaller fixed number — it is to stop using a number that belongs to
another timeframe. Both brackets now come from σ of the stream over the holding horizon:
target 2σ, stop 1.2σ, the target vetoed unless it clears 3x the round trip.

A 1-minute ATR was the first attempt and it was measured against this same log before it
was replaced: its σ-equivalent was 0.32-1.03 points at those 15 entries, so a 1 x ATR
target would have been reached by 8 of 15. But that puts the target at the **median**
winner's excursion (0.59 points), and it clips trades 3, 4 and 6, which between them hold
8.61 of the session's 15.95 points of favourable excursion — 54% of the edge sat in three
trades that a target at the median cuts short. A target at the median is a target that
truncates the tail that pays, so the multiplier is 2σ: near the mean winner excursion
(1.53) rather than the median, with no fixed tick count anywhere in the geometry. Do not
read the multiplier off that log: replayed with the σ estimated per entry, 2.5σ totals
about +$9.50 and 2.0σ about −$1.50, non-monotonic because 15 trades are decided by whether
two specific winners get clipped. That is the reason 2.0σ is a prior about where a target
belongs (near the mean excursion, above the median) and not a fitted number. That log was
produced while the config shipped with `use_sl = false` - the flip and the 5s/40-tick
decay were the exits and the 3σ distance only sized the position - and trade 11 was left
to run to −1.48R, −$22.25. Check `sl_price` and `tp_price` are real numbers in a
session before reading anything else in it: a bracket that was never sent is a bracket
that cannot be judged.

Trend alignment is the regime filter, and it is measured as a **slope**, not a
two-point difference. Buys need the least-squares slope of the microprice over
`trend_lookback_s` to be positive, to clear `trend_min_ticks` of net movement, and for
that net move to be large compared with the tape's own wander: the net move is divided
by the spread of a random walk with the same step-to-step volatility, and it has to
reach `trend_min_t` of those (~95%). Sells need the mirror image. Anything else is
`flat`, which vetoes both sides, so a range-bound tape is sat out. A single-point
"mid now vs mid 60s ago" cannot do this: on a 0.01 tick instrument whose mid jumps in
5 tick steps, that number is decided by where the last tick landed.

The significance test is deliberately **not** the regression's residual standard
error. Residuals assume independent errors, but a price is a random walk, so on chop the
residual error shrinks as samples accumulate and the t-stat is inflated by roughly
√n - the classic spurious regression. Measured on a driftless random walk, the residual
test called a trend 86% of the time and fired hundreds of entries; the increment-based
test calls the same tape flat about 80% of the time and takes almost nothing. The
window also has to cover the lookback: a restart with 5s of data is `warmup`, not a 60s
trend, and samples older than the horizon are dropped so a feed outage cannot leave a
stale point with leverage inside the window. Coverage is 90%, not 100%, because the trim
drops everything older than the cutoff: on a live, jittered 300 ms poll the oldest
surviving book is always a fraction of a second younger than `now - trend_lookback_s`,
so a strict full-span test could never pass and the gate sat in `warmup` forever.

The `trend_fast_s` slope is a second opinion. It never creates a trend, it only vetoes
one: a 60s uptrend with a sharply falling last 15s is a turn, not an entry. Taker flow
is the third check. With `binance_flow = true` the feed also polls `aggTrades`, splits
volume by the maker flag into taker buy / taker sell, and keeps a CVD series; an entry
whose flow is against it by more than `trend_flow_min` of the window's turnover is
skipped. Feeds without trade prints skip that check instead of blocking. Before the
lookback has filled, the trend gate blocks rather than assuming a direction, and reports
`warmup` as its own skip code so that transition stays visible in the journal.

The dashboard's Regime card shows the state, the net move in ticks, the slope's
t-statistic and the flow bias, so a flat verdict is visible as `t < 2` rather than a
silent veto.

After the strategy produces a signal, `bot/risk.py` applies the account gates
(one-position cap, no hedging, tradability, daily loss, daily trade cap, session and
trade-day window, cooldown between trades, cooldown after a loss, lot minimum). Those
appear in the same journal without the `strategy:` prefix.

`cooldown_after_trade_s` is a flat pause measured from the close of the last trade,
win or loss (10 minutes in `config.gold-perp.toml`). It sits in front of the strategy
throttle `cooldown_s`, which only limits how often a *signal* is produced; the trade
cooldown is what stops the bot re-entering the same chop it just paid for. Set it to
`0` to disable, or use its on/off switch in Settings → Risk (switching it back on
restores 600s).

## Tuning: Monte Carlo, walk-forward, forward runs

Three scripts, no MT5 and no network needed once you have a book CSV:

```
python scripts/record_books.py --minutes 30 --out data/hl_gold_l2.csv  # live depth -> CSV
python scripts/optimize.py -c config.replay.toml --trials 200 \
    --csv data/hl_gold_l2.csv --walk-forward --mc 5000
python scripts/optimize.py --mc-file logs/gold-perp_trades_details.csv --mc 5000
```

- `record_books.py` writes the price-level layout `csv_replay.py` already reads, so a
  recording is immediately replayable (`feed.type = "csv"`, `csv_path = ...`).
- `optimize.py` samples the parameter space in `SPACE` (entry/exit score, hold times,
  spread ceiling, trend alignment, σ horizon, SL/TP multiples and the risk gates),
  runs the real engine on the replay feed for each draw, and ranks by profit factor,
  then net, then Sharpe — refusing to rank anything with fewer than 5 trades. Full
  results land in `logs/optimize_results.csv` so you can see the whole surface, not
  just the winner. `--walk-forward` fits on the first 70% of the timestamps and
  reports the out-of-sample result of the winning set; `--mc` bootstrap-resamples the
  best set's trades and prints the p5/p50/p95 of net PnL and max drawdown.
- `--mc-file` bootstraps an existing detail log instead of re-running, which is the
  cheapest reality check you can do on a live session: it answers "how bad is the
  losing streak this edge can produce?" without touching the strategy.

Ranking a search on a few dozen trades is overfitting. Use the walk-forward number as
reported, and only move a setting when it wins out-of-sample *and* the trade count is
large enough that the bootstrap band does not straddle zero.

## How risk is enforced

`bot/risk.py`, checked before every order:

- `risk_per_trade_pct` of equity over the stop distance → lot size (floored to the
  broker's `lot_step`, clamped to min/max, rejected below minimum)
- `fixed_lots` (or `--lots`, or the answer at the `.bat` prompt) pins the size instead;
  still floored to `lot_step` and clamped to the broker's min/max lot
- daily loss cap on both floating drawdown and realised PnL — halts for the rest of
  the UTC day
- max open positions, max trades per day — `0` in either means *no cap*, which is what
  the Settings switches write when you turn a limit off
- martingale (`[martingale]`, off by default): after each consecutive loss the next size
  is `base × multiplier ^ losses`, capped at `max_steps` and by the broker's max lot; a
  win or a new UTC day resets the ladder
- spread ceiling, session window (overnight windows supported), cooldown between trades
  (`cooldown_after_trade_s`), cooldown after a loss

Execution (`bot/execution/mt5_broker.py`) sends every market order with a provisional
SL and TP attached, then re-anchors both to the price MT5 actually filled at
(`TRADE_ACTION_SLTP`). The signal is priced off the Hyperliquid book; keeping the
bracket on the quoted price would quietly change the stop distance — and the risk —
on every fill. If the re-anchor is refused the provisional stops stay, and the order is
still reported filled with that caveat. Filling mode comes from the symbol's bitmask,
and requote/price-changed replies are retried with a fresh quote.

## Before you put real money on this

- **Latency.** Retail MT5 fills land 50–200 ms after the decision; order-book imbalance
  is a sub-second signal. Much of the edge may be gone by fill time. Measure it: log
  `snapshot.ts` vs the broker's `result.price` and compare with the book at that moment.
- **Synthetic books.** If `doctor` reports a synthetic ladder, a score computed from it
  is noise dressed as information. Switch to `feed.type = "databento"`.
- **Basis and rolls.** GC futures and spot XAUUSD diverge around roll dates and news.
  If you trade a Databento signal, keep the futures contract continuous
  (`GC.c.0`) and be aware the front month changes quarterly.
- **Tuning needs data you do not have yet.** `scripts/optimize.py` can search parameters,
  but four minutes of depth is noise: on the recorded 4-minute sample every candidate
  produced 0–5 trades, and ranking that is curve-fitting, not evidence. Record weeks
  first (see below) — and remember gold spreads widen hard around 13:30 UTC and the
  London/NY handover, so costs belong in the comparison.
- Demo account first: `mode = "live"` against a demo login is the only way to verify
  filling modes, slippage and stop distance rejection for your broker.

## Layout

```
bot/
  models.py          BookSnapshot + imbalance/microprice metrics
  config.py          strict TOML config
  settings.py        Settings-tab schema, validation and JSON persistence
  feeds/             hyperliquid.py (free gold perp L2) | mt5_dom.py |
                     databento_live.py (GC MBP-10) | csv_replay.py
  strategy/          imbalance.py
  risk.py            sizing, daily cap, session, cooldown
  execution/         mt5_broker.py | paper.py
  engine.py          feed -> strategy -> risk -> broker loop
  state.py           thread-safe live state for the dashboard
  dashboard.py       stdlib HTTP server + engine controller
  journal.py         CSV event journal (fills, skips, closes)
  tradelog.py        per-trade detail CSV: entry/exit conditions and reasons
  analysis.py        `analyse` command: groups the detail log for tuning
  doctor.py          environment + Depth of Market diagnostics
web/
  index.html         dashboard markup
  styles.css         glassmorphic theme
  app.js             polling + rendering
scripts/make_sample_l2.py  synthetic sample generator
tests/
```

`data/sample_xauusd_l2.csv` is **simulated** data for wiring and tests — not market data.
#   s a m p l e - p r o j e c t  
 #   s a m p l e - p r o j e c t  
 #   s a m p l e  
 