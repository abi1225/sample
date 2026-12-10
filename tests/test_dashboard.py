from datetime import datetime, timezone

import json
import threading
import urllib.error
import urllib.request

import pytest

from bot.config import Config
from bot.models import BookLevel, BookSnapshot
from bot.state import LiveState
from bot.tradelog import FIELDS

import csv


def book():
    return BookSnapshot.build(
        "XAUUSD",
        datetime(2026, 3, 3, 12, 0, tzinfo=timezone.utc),
        [BookLevel(4049.99, 12), BookLevel(4049.98, 20)],
        [BookLevel(4050.01, 9), BookLevel(4050.02, 14)],
    )


def test_state_publish_is_json_ready():
    state = LiveState()
    state.configure(symbol="XAUUSD", mode="paper", feed="csv", risk={"max_daily_loss_pct": 2.0})
    state.set_running(True)
    state.publish(
        snapshot=book(),
        score=-0.42,
        metrics={"imbalance": -0.5, "ofi": -0.3, "microprice": -0.2, "tick_size": 0.01},
        equity=10_045.5,
        position={"side": "SELL", "lots": 0.5, "entry": 4049.4, "sl": 4050.4, "tp": 4048.4, "profit": 6.0},
        realised_pnl=45.5,
        trades_today=4,
        halted=None,
        day_start_equity=10_000.0,
        books=120,
        orders=4,
    )

    snapshot = state.snapshot()
    json.dumps(snapshot)  # must be serialisable for the browser
    assert snapshot["running"] is True
    assert snapshot["book"]["bids"][0] == [4049.99, 12]
    assert snapshot["book"]["asks"][0] == [4050.01, 9]
    assert snapshot["score"] == -0.42
    assert snapshot["spread_ticks"] == pytest.approx(2.0)
    assert snapshot["position"]["side"] == "SELL"
    assert len(snapshot["equity_curve"]) == 1
    assert snapshot["equity_curve"][0][1] == 10_045.5


def test_state_events_are_newest_first_and_bounded():
    state = LiveState(max_events=3)
    for i in range(6):
        state.add_event("OPEN", f"trade {i}")
    events = state.snapshot()["events"]
    assert len(events) == 3
    assert events[0]["text"] == "trade 5"


def test_state_error_stops_and_surfaces():
    state = LiveState()
    state.set_running(True)
    state.set_error("boom")
    snapshot = state.snapshot()
    assert snapshot["error"] == "boom"
    assert snapshot["running"] is False
    assert snapshot["events"][0]["kind"] == "ERROR"


def _post(base: str, payload: dict) -> dict:
    request = urllib.request.Request(
        f"{base}/api/engine",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request) as response:
        return json.loads(response.read())


def _get(base: str, path: str) -> dict:
    with urllib.request.urlopen(f"{base}{path}") as response:
        return json.loads(response.read())


def test_dashboard_mode_lots_and_close_controls():
    config = Config.from_dict(
        {
            "feed": {"type": "csv", "csv_path": "data/sample_xauusd_l2.csv"},
            "logging": {"trade_log": "/tmp/test_dashboard_controls.csv"},
        }
    )
    from bot.dashboard import make_server

    server = make_server(config, host="127.0.0.1", port=0, autostart=False)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        state = _get(base, "/api/state")
        assert state["mode"] == "paper"
        assert state["risk"]["fixed_lots"] == pytest.approx(0.0)

        assert _post(base, {"action": "lots", "lots": 0.07})["ok"] is True
        assert _get(base, "/api/state")["risk"]["fixed_lots"] == pytest.approx(0.07)

        with pytest.raises(urllib.error.HTTPError) as negative:
            _post(base, {"action": "lots", "lots": -1})
        assert negative.value.code == 400

        # Switching while stopped is recorded, and nothing is started behind our back.
        result = _post(base, {"action": "mode", "mode": "live"})
        assert result["changed"] is True
        assert result["restarted"] is False
        assert _get(base, "/api/state")["mode"] == "live"

        with pytest.raises(urllib.error.HTTPError) as bogus:
            _post(base, {"action": "mode", "mode": "bogus"})
        assert bogus.value.code == 400

        with pytest.raises(urllib.error.HTTPError) as stopped:
            _post(base, {"action": "close"})
        assert stopped.value.code == 409
    finally:
        server.shutdown()
        server.server_close()


def test_dashboard_serves_the_trade_history(tmp_path):
    details = tmp_path / "trades_details.csv"
    with details.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(FIELDS))
        writer.writeheader()
        writer.writerow(
            {"trade_id": 1, "side": "BUY", "lots": 0.5, "pnl": 12.5, "exit_ts": "2026-03-03T12:00:00+00:00"}
        )
        writer.writerow(
            {"trade_id": 2, "side": "SELL", "lots": 0.5, "pnl": -2.5, "exit_ts": "2026-03-03T12:05:00+00:00"}
        )

    config = Config.from_dict({"logging": {"trade_log": str(tmp_path / "trades.csv")}})
    from bot.dashboard import make_server

    server = make_server(config, host="127.0.0.1", port=0, autostart=False)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        payload = _get(base, "/api/trades")
        assert payload["ok"] is True
        assert payload["count"] == 2
        assert payload["summary"]["net_pnl"] == pytest.approx(10.0)
        # Newest close first, so the tab reads top-down like the activity feed.
        assert [trade["trade_id"] for trade in payload["trades"]] == [2, 1]
    finally:
        server.shutdown()
        server.server_close()


def test_dashboard_serves_api_and_ui():
    config = Config.from_dict(
        {
            "feed": {"type": "csv", "csv_path": "data/sample_xauusd_l2.csv"},
            "logging": {"trade_log": "/tmp/test_dashboard_trades.csv"},
        }
    )
    from bot.dashboard import make_server

    server = make_server(config, host="127.0.0.1", port=0, autostart=False)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    try:
        with urllib.request.urlopen(f"{base}/api/state") as response:
            payload = json.loads(response.read())
        assert payload["symbol"] == "XAUUSD"
        assert payload["running"] is False

        with urllib.request.urlopen(f"{base}/") as response:
            html = response.read().decode()
        assert "XAUUSD" in html and "styles.css" in html

        with urllib.request.urlopen(f"{base}/styles.css") as response:
            assert "backdrop-filter" in response.read().decode()

        request = urllib.request.Request(
            f"{base}/api/engine",
            data=json.dumps({"action": "stop"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request) as response:
            assert json.loads(response.read())["ok"] is True

        try:
            urllib.request.urlopen(f"{base}/../bot/risk.py")
        except Exception as exc:  # 403/404 both mean traversal is blocked
            assert "403" in str(exc) or "404" in str(exc)
    finally:
        server.shutdown()
        server.server_close()
