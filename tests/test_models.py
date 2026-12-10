from datetime import datetime, timezone

import pytest

from bot.models import BookLevel, BookSnapshot, Side


def make(bids, asks, ts=None, symbol="XAUUSD"):
    moment = ts or datetime(2026, 3, 3, 12, 0, tzinfo=timezone.utc)
    return BookSnapshot.build(symbol, moment, bids, asks)


def test_build_sorts_levels_and_drops_empty_ones():
    snap = make(
        [BookLevel(3999.98, 2), BookLevel(3999.99, 5), BookLevel(0, 9)],
        [BookLevel(4000.02, 3), BookLevel(4000.01, 1), BookLevel(4000.05, 0)],
    )
    assert [lvl.price for lvl in snap.bids] == [3999.99, 3999.98]
    assert [lvl.price for lvl in snap.asks] == [4000.01, 4000.02]
    assert snap.best_bid == 3999.99
    assert snap.best_ask == 4000.01
    assert snap.mid == pytest.approx(4000.00)
    assert snap.spread_ticks(0.01) == pytest.approx(2.0)


def test_invalid_or_crossed_book_is_falsey():
    assert not make([], [BookLevel(4000.0, 1)])
    assert not make([BookLevel(4001.0, 1)], [BookLevel(4000.0, 1)])


def test_imbalance_sign_follows_dominant_side():
    heavy_bids = make([BookLevel(3999.99, 90), BookLevel(3999.98, 60)], [BookLevel(4000.01, 10), BookLevel(4000.02, 5)])
    heavy_asks = make([BookLevel(3999.99, 10), BookLevel(3999.98, 5)], [BookLevel(4000.01, 90), BookLevel(4000.02, 60)])

    assert heavy_bids.imbalance(levels=2, decay=0.0) > 0.7
    assert heavy_asks.imbalance(levels=2, decay=0.0) < -0.7
    assert heavy_bids.imbalance(levels=0) == 0.0


def test_imbalance_decay_discounts_far_levels():
    near = make([BookLevel(3999.99, 100), BookLevel(3999.98, 1)], [BookLevel(4000.01, 1), BookLevel(4000.02, 100)])
    # Far levels dominate with no decay, near levels dominate with strong decay.
    assert abs(near.imbalance(levels=2, decay=0.0)) < 0.02
    assert near.imbalance(levels=2, decay=8.0) > 0.4


def test_microprice_leans_toward_the_thin_side():
    snap = make([BookLevel(100.0, 10)], [BookLevel(101.0, 1)])
    assert snap.mid == pytest.approx(100.5)
    assert snap.microprice() == pytest.approx((101.0 * 10 + 100.0 * 1) / 11)


def test_side_helpers():
    assert Side.BUY.sign == 1 and Side.SELL.sign == -1
    assert Side.BUY.opposite is Side.SELL
