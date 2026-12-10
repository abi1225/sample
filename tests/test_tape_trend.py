"""The tape (aggTrades) backfill and the executed-price trend.

The book's microprice needs a full lookback of *waiting* before it can measure a
trend. The tape does not: Binance keeps the prints, so the feed pages back over
the window at startup and ships it with the first book. These tests pin the three
behaviours that makes safe:

1. the backfill is history, not this interval's volume - the cursor ends at the
   newest print, so no print is ever counted twice,
2. one seeded book is enough for the flow veto and the tape trend to answer,
3. the tape only ever *vetoes* a book trend it contradicts; without prints it
   abstains instead of blocking.
"""

from __future__ import annotations

import json
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

import pytest

from bot.config import SignalConfig
from bot.feeds.binance import (
    BinanceL2Feed,
    history_buckets,
    merge_flow,
    parse_trades,
)
from bot.models import BookLevel, BookSnapshot, TradeFlow
from bot.strategy.imbalance import ImbalanceStrategy

TICK = 0.01
SPREAD = 10  # ticks, the live XAUUSDT perp
START = datetime(2026, 3, 3, 12, 0, tzinfo=timezone.utc)


# -- feed: backfill -------------------------------------------------------------


def _print(trade_id: int, price: float, qty: float, ts_ms: float, buyer_was_maker: bool):
    return {"a": trade_id, "p": f"{price:.2f}", "q": str(qty), "T": ts_ms, "m": buyer_was_maker}


def _install_fake_binance(prints: list[dict], monkeypatch, now_ms: float):
    depth = {
        "lastUpdateId": 1,
        "E": int(now_ms),
        "T": int(now_ms),
        "bids": [["4400.00", "5.0"]],
        "asks": [["4400.10", "5.0"]],
    }

    def fake(request, timeout=None):
        url = request.full_url
        if "aggTrades" in url:
            query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            from_id = int(query["fromId"][0]) if "fromId" in query else None
            limit = int(query["limit"][0]) if "limit" in query else 500
            rows = [p for p in prints if from_id is None or p["a"] >= from_id]
            if from_id is None:
                body = json.dumps(rows[-limit:])
            else:
                body = json.dumps(rows[:limit])
        else:
            body = json.dumps(depth)

        class Response:
            def read(self):
                return body.encode()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        return Response()

    monkeypatch.setattr("bot.feeds.binance.urllib.request.urlopen", fake)


def test_backfill_seeds_the_history_without_double_counting(monkeypatch):
    now_ms = time.time() * 1000.0
    # One print every 2s for 80s, ids 1..40 oldest first.
    prints = [
        _print(
            i + 1,
            4400.0 + 0.01 * i,
            1.0 + i,
            now_ms - 80_000 + 2_000 * i,
            buyer_was_maker=bool(i % 2),
        )
        for i in range(40)
    ]
    _install_fake_binance(prints, monkeypatch, now_ms)
    feed = BinanceL2Feed(symbol="XAUUSD", depth=20, flow_limit=5, flow_history_s=60.0)

    snap = feed.fetch()
    assert snap is not None
    flow = snap.flow
    assert flow is not None
    # The backfill is history: nothing is booked as this interval's volume.
    assert flow.total == 0.0 and flow.trades == 0
    assert flow.history, "the seed must carry backfilled buckets"
    assert len(flow.history) >= 10
    stamps = [row[0] for row in flow.history]
    assert stamps == sorted(stamps)
    assert stamps[-1] >= START  # sanity: real datetimes, not the 1970 epoch
    assert all(now_ms / 1000.0 - ts.timestamp() < 61.0 for ts in stamps)
    # The cursor sits on the newest print seen, not on the oldest page fetched.
    assert feed._last_trade_id == 40

    # The next poll counts prints after the cursor only.
    prints.append(_print(41, 4410.00, 3.0, now_ms + 500, buyer_was_maker=False))
    later = feed.fetch()
    assert later.flow is not None
    assert later.flow.trades == 1
    assert later.flow.vwap == pytest.approx(4410.00)
    assert feed._last_trade_id == 41
    assert later.flow.history == ()  # history is shipped once, on the seed


def test_history_buckets_collapse_prints_per_second():
    base_ms = 1_700_000_000_000.0
    rows = [
        _print(1, 4400.00, 2.0, base_ms + 100, buyer_was_maker=False),  # taker bought
        _print(2, 4401.00, 1.0, base_ms + 200, buyer_was_maker=True),  # taker sold
        _print(3, 4402.00, 1.0, base_ms + 1500, buyer_was_maker=False),
    ]
    buckets = history_buckets(rows, base_ms - 1000)
    assert len(buckets) == 2
    ts, cvd, volume, vwap = buckets[0]
    assert cvd == pytest.approx(1.0)  # +2 bought, -1 sold
    assert volume == pytest.approx(3.0)
    assert vwap == pytest.approx((4400.00 * 2.0 + 4401.00 * 1.0) / 3.0)
    assert ts.tzinfo is not None
    ts2, cvd2, volume2, vwap2 = buckets[1]
    assert cvd2 == pytest.approx(2.0) and volume2 == pytest.approx(4.0)
    assert vwap2 == pytest.approx(4402.00)
    assert ts2 > ts
    # Prints older than the window are dropped, not clamped to the edge.
    assert history_buckets(rows, base_ms + 1000)[0][1] == pytest.approx(1.0)


def test_parse_trades_reports_the_volume_weighted_price():
    rows = [
        {"a": 1, "p": "4400.00", "q": "2.0", "T": 1000, "m": False},
        {"a": 2, "p": "4401.00", "q": "6.0", "T": 2000, "m": True},
    ]
    flow, _ = parse_trades(rows)
    assert flow.vwap == pytest.approx(4400.75)


def test_merge_flow_weights_the_vwap_by_volume():
    first = TradeFlow(buy_volume=2.0, vwap=4400.0)
    second = TradeFlow(sell_volume=6.0, vwap=4401.0)
    merged = merge_flow(first, second)
    assert merged.total == pytest.approx(8.0)
    assert merged.vwap == pytest.approx((4400.0 * 2.0 + 4401.0 * 6.0) / 8.0)


# -- strategy: treat the backfill as warm-up ------------------------------------


def history(seconds: int = 60, start: float = 4400.0, step: float = -0.05):
    """Per-second buckets, priced on a straight line, ending just before t=60s."""
    rows = []
    cvd = volume = 0.0
    for i in range(seconds):
        cvd += 1.0
        volume += 2.0
        rows.append((START + timedelta(seconds=i), cvd, volume, start + step * i))
    return tuple(rows)


def gate(**over) -> ImbalanceStrategy:
    base = dict(
        min_book_events=0,
        entry_score=0.2,
        cooldown_s=0.0,
        vol_sample_s=0.1,
        vol_min_buckets=3,
        vol_horizon_s=1.0,
        # Wide enough to hold the spread's stop floor, so the risk veto stays out of
        # the way of the tape filter under test.
        tp_sigma_mult=200.0,
        tp_cost_mult=0.0,
        cost_extra_ticks=0.0,
        require_trend_alignment=True,
        trend_lookback_s=60.0,
        trend_fast_s=0.0,
        max_spread_ticks=35.0,
    )
    base.update(over)
    return ImbalanceStrategy(SignalConfig(**base), tick_size=TICK)


def book(step: int, mid: float, flow: TradeFlow | None = None, tape_price: float | None = None) -> BookSnapshot:
    ts = START + timedelta(seconds=60 + 0.3 * step)  # after the backfilled window
    bids = [BookLevel(mid - i * TICK, 100.0) for i in range(1, 6)]
    asks = [BookLevel(mid + (i + SPREAD - 1) * TICK, 5.0) for i in range(1, 6)]
    snap = BookSnapshot.build("XAUUSD", ts, bids, asks)
    if flow is None and tape_price is None:
        return snap
    if flow is None:
        flow = TradeFlow()
    if tape_price is not None and flow.vwap is None and flow.total <= 0:
        flow = TradeFlow(vwap=tape_price, buy_volume=0.5, sell_volume=0.5)
    return snap.__class__(symbol=snap.symbol, ts=snap.ts, bids=snap.bids, asks=snap.asks, flow=flow)


def test_one_seeded_book_is_enough_to_answer():
    strat = gate()
    seeded = TradeFlow(history=history())
    strat.on_book(book(0, 4400.0, flow=seeded))

    regime = strat.regime_status
    # The tape reads immediately instead of waiting 54s of live prints...
    assert regime["tape_state"] == "down"
    assert regime["tape_move_ticks"] < -2
    # ...and so does the flow veto, which needs a baseline older than the window.
    assert regime["flow_bias"] is not None
    assert regime["flow_bias"] == pytest.approx(0.5)


def test_tape_vetoes_a_book_trend_it_contradicts():
    strat = gate()
    strat.on_book(book(0, 4400.0, flow=TradeFlow(history=history())))
    rising = [
        strat.on_book(book(i, 4400.0 + TICK * i, tape_price=4400.0 - 0.05 * (60 + i)))
        for i in range(1, 260)
    ]

    regime = strat.regime_status
    assert regime["state"] == "up"  # the book's microprice rose
    assert regime["tape_state"] == "down"  # the prints fell
    assert all(sig is None for sig in rising)
    assert strat.blocked_code == "tape"
    assert "against the book's up" in strat.blocked_reason

    # Switching the check off restores the entries the book wanted.
    control = gate(trend_use_tape=False)
    control.on_book(book(0, 4400.0, flow=TradeFlow(history=history())))
    signals = [
        control.on_book(book(i, 4400.0 + TICK * i, tape_price=4400.0 - 0.05 * (60 + i)))
        for i in range(1, 260)
    ]
    assert any(sig is not None for sig in signals)


def test_without_prints_the_tape_abstains_instead_of_blocking():
    strat = gate()
    signals = [strat.on_book(book(i, 4400.0 + TICK * i)) for i in range(400)]
    assert any(sig is not None for sig in signals)
    assert strat.regime_status["tape_state"] == "unknown"
    assert strat.blocked_code != "tape"


def test_a_quiet_tape_with_too_few_distinct_prices_abstains():
    """Six prices in an hour is not a trend, and must not read as one."""
    flat_history = tuple(
        (START + timedelta(seconds=i), float(i), 2.0 * i, 4400.0 + 0.01 * (i % 3))
        for i in range(60)
    )
    strat = gate()
    strat.on_book(book(0, 4400.0, flow=TradeFlow(history=flat_history)))
    assert strat.regime_status["tape_state"] == "unknown"
