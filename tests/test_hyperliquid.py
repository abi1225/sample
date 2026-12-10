import json

import pytest

from bot.config import Config
from bot.feeds import build_feed
from bot.feeds.hyperliquid import HyperliquidL2Feed, parse_book

PAYLOAD = {
    "coin": "xyz:GOLD",
    "time": 1795591632560,
    "levels": [
        [
            {"px": "3521.60", "sz": "120.5", "n": 3},
            {"px": "3521.50", "sz": "80.0", "n": 2},
            {"px": "3521.40", "sz": "57.3", "n": 1},
        ],
        [
            {"px": "3521.70", "sz": "100.0", "n": 4},
            {"px": "3521.80", "sz": "70.0", "n": 2},
            {"px": "3521.90", "sz": "64.1", "n": 1},
        ],
    ],
}


def test_parse_book_maps_levels_and_timestamp():
    snap = parse_book(PAYLOAD, "XAUUSD", depth=10)
    assert snap is not None
    assert snap.best_bid == pytest.approx(3521.60)
    assert snap.best_ask == pytest.approx(3521.70)
    assert len(snap.bids) == 3 and len(snap.asks) == 3
    assert snap.ts.tzinfo is not None
    assert snap.ts.timestamp() == pytest.approx(1795591632.560, abs=1e-3)
    assert snap.spread_ticks(0.01) == pytest.approx(10.0)


def test_parse_book_respects_depth_and_shift():
    snap = parse_book(PAYLOAD, "XAUUSD", depth=2, price_shift=-30.0)
    assert len(snap.bids) == 2
    assert snap.best_bid == pytest.approx(3491.60)
    assert snap.best_ask == pytest.approx(3491.70)


def test_parse_book_rejects_junk():
    assert parse_book({"levels": []}, "XAUUSD") is None
    assert parse_book({}, "XAUUSD") is None
    crossed = {
        "levels": [
            [{"px": "3522.00", "sz": "1"}],
            [{"px": "3521.00", "sz": "1"}],
        ]
    }
    assert parse_book(crossed, "XAUUSD") is None


def test_feed_is_built_from_config():
    config = Config.from_dict(
        {"feed": {"type": "hyperliquid", "depth": 10, "poll_interval_ms": 300}}
    )
    feed = build_feed(config.feed, config.symbol)
    assert isinstance(feed, HyperliquidL2Feed)
    assert feed.coin == "xyz:GOLD"
    assert feed.depth == 10


def test_feed_fetch_parses_json(monkeypatch):
    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps(PAYLOAD).encode()

    import bot.feeds.hyperliquid as hl

    monkeypatch.setattr(hl.urllib.request, "urlopen", lambda *a, **k: Response())
    feed = HyperliquidL2Feed()
    snap = feed.fetch()
    assert snap is not None and snap.best_ask == pytest.approx(3521.70)
