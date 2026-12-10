import json
import urllib.error

import pytest

from bot.feeds.binance import BinanceL2Feed, parse_book, parse_trades, payload_error

PAYLOAD = {
    "lastUpdateId": 7,
    "E": 1_700_000_000_000,
    "T": 1_700_000_000_100,
    "bids": [["4350.00", "12.5"], ["4349.99", "0.004"], ["4349.98", "0"]],
    "asks": [["4350.01", "3.2"], ["4350.02", "8.75"]],
}

TRADES = [
    {"a": 1, "p": "4350.00", "q": "2.0", "T": 1_700_000_000_000, "m": False},
    {"a": 2, "p": "4350.01", "q": "3.0", "T": 1_700_000_000_500, "m": True},
]


def test_parse_book_maps_both_sides_and_drops_zero_size():
    snap = parse_book(PAYLOAD, "XAUUSD", depth=20)
    assert snap is not None
    assert snap.best_bid == pytest.approx(4350.00)
    assert snap.best_ask == pytest.approx(4350.01)
    # The zero-size level is dropped, the 0.004 size is kept.
    assert [lvl.size for lvl in snap.bids] == [12.5, 0.004]


def test_parse_book_keeps_every_level_the_venue_sent():
    payload = {
        "bids": [[f"{4350 - i * 0.01:.2f}", "1"] for i in range(20)],
        "asks": [[f"{4350.01 + i * 0.01:.2f}", "1"] for i in range(20)],
    }
    snap = parse_book(payload, "XAUUSD", depth=20)
    assert snap is not None
    assert len(snap.bids) == 20 and len(snap.asks) == 20


def test_error_body_is_reported():
    payload = {
        "code": 0,
        "msg": "Service unavailable from a restricted location according to 'b. Eligibility'.",
    }
    assert "restricted location" in (payload_error(payload) or "")
    assert payload_error(PAYLOAD) is None


def test_fetch_raises_on_error_body_instead_of_reporting_no_depth(monkeypatch):
    body = json.dumps(
        {"code": 0, "msg": "Service unavailable from a restricted location"}
    ).encode()

    class Response:
        def read(self):
            return body

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(
        "bot.feeds.binance.urllib.request.urlopen", lambda *a, **k: Response()
    )
    feed = BinanceL2Feed(symbol="XAUUSD", depth=20)
    with pytest.raises(ValueError, match="restricted location"):
        feed.fetch()


# -- aggTrades / taker flow ------------------------------------------------------


def test_parse_trades_splits_taker_volume_on_the_maker_flag():
    flow, last_id = parse_trades(TRADES)
    # m=False -> the taker bought; m=True -> the taker sold.
    assert flow.buy_volume == pytest.approx(2.0)
    assert flow.sell_volume == pytest.approx(3.0)
    assert flow.trades == 2
    assert flow.span_s == pytest.approx(0.5)
    assert flow.delta == pytest.approx(-1.0)
    assert flow.bias == pytest.approx(-0.2)
    assert last_id == 2


def test_parse_trades_skips_prints_already_counted():
    rows = [
        {"a": 5, "p": "4350.00", "q": "1.0", "T": 1000, "m": False},
        {"a": 6, "p": "4350.00", "q": "4.0", "T": 2000, "m": True},
    ]
    flow, last_id = parse_trades(rows, since_id=5)
    assert flow.trades == 1
    assert flow.buy_volume == 0.0
    assert flow.sell_volume == pytest.approx(4.0)
    assert last_id == 6


def test_parse_trades_ignores_malformed_rows():
    flow, last_id = parse_trades([{"a": "x"}, "nonsense", {"a": 3, "q": "0", "T": 1}])
    assert flow.trades == 0 and flow.total == 0.0
    assert last_id is None


def _fake_urlopen(pages, monkeypatch, trades_error=None):
    def fake(request, timeout=None):
        if "aggTrades" in request.full_url:
            if trades_error is not None:
                raise trades_error
            body = json.dumps(pages.pop(0) if pages else [])
        else:
            body = json.dumps(PAYLOAD)

        class Response:
            def read(self):
                return body.encode()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        return Response()

    monkeypatch.setattr("bot.feeds.binance.urllib.request.urlopen", fake)


def test_fetch_seeds_the_trade_cursor_then_attaches_flow(monkeypatch):
    pages = [[TRADES[0]], [TRADES[1]]]
    _fake_urlopen(pages, monkeypatch)
    feed = BinanceL2Feed(symbol="XAUUSD", depth=20)

    first = feed.fetch()
    # The first page only seeds the cursor: old volume is not booked as new.
    assert first.flow is not None and first.flow.total == 0.0
    assert feed._last_trade_id == 1

    second = feed.fetch()
    assert second.flow is not None
    assert second.flow.trades == 1
    assert second.flow.sell_volume == pytest.approx(3.0)
    assert feed._last_trade_id == 2


def test_trades_failure_leaves_the_book_usable(monkeypatch):
    _fake_urlopen([], monkeypatch, trades_error=urllib.error.URLError("no route"))
    feed = BinanceL2Feed(symbol="XAUUSD", depth=20)
    snap = feed.fetch()
    assert snap is not None
    assert snap.best_bid == pytest.approx(4350.00)
    assert snap.flow is None


def test_flow_can_be_switched_off(monkeypatch):
    _fake_urlopen([], monkeypatch)
    feed = BinanceL2Feed(symbol="XAUUSD", depth=20, flow=False)
    snap = feed.fetch()
    assert snap is not None and snap.flow is None
    assert feed._last_trade_id is None
