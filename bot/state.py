"""Thread-safe live state shared by the engine and the dashboard."""

from __future__ import annotations

import threading
from collections import deque
from datetime import datetime, timezone
from typing import Any

from bot.models import BookSnapshot


def _iso(moment: datetime | None) -> str | None:
    return moment.astimezone(timezone.utc).isoformat(timespec="milliseconds") if moment else None


class LiveState:
    """A small, lock-protected snapshot of what the engine is doing.

    The engine writes, the HTTP dashboard reads. Nothing here is on the trading
    critical path: a reader can never block a decision.
    """

    def __init__(self, max_events: int = 40, max_curve: int = 240) -> None:
        self._lock = threading.RLock()
        self._events: deque[dict[str, Any]] = deque(maxlen=max_events)
        self._curve: deque[list] = deque(maxlen=max_curve)
        self._meta: dict[str, Any] = {"symbol": "XAUUSD", "mode": "paper", "feed": "csv"}
        self._risk: dict[str, Any] = {}
        self._running = False
        self._error: str | None = None
        self._books: dict[str, list[list[float]]] | None = None
        self._score = 0.0
        self._metrics: dict[str, float] = {}
        self._regime: dict[str, Any] = {}
        self._spread_ticks = 0.0
        self._mid = 0.0
        self._broker_price: float | None = None
        self._equity = 0.0
        self._realised = 0.0
        self._trades_today = 0
        self._halted: str | None = None
        self._day_start_equity = 0.0
        self._position: dict[str, Any] | None = None
        self._counts = {"books": 0, "orders": 0}
        self._started_at: datetime | None = None
        self._last_update: datetime | None = None

    # -- writer side ---------------------------------------------------------------
    def configure(self, *, symbol: str, mode: str, feed: str, risk: dict[str, Any] | None = None) -> None:
        with self._lock:
            self._meta = {"symbol": symbol, "mode": mode, "feed": feed}
            self._risk = dict(risk or {})

    def set_controls(self, *, mode: str | None = None, fixed_lots: float | None = None) -> None:
        """Update the knobs the dashboard can change while the engine runs."""
        with self._lock:
            if mode is not None:
                self._meta["mode"] = mode
            if fixed_lots is not None:
                self._risk["fixed_lots"] = fixed_lots

    def set_running(self, running: bool) -> None:
        with self._lock:
            self._running = running
            if running:
                self._started_at = datetime.now(timezone.utc)
                self._error = None
                self._curve.clear()
                self._events.clear()
            self._last_update = datetime.now(timezone.utc)

    def set_error(self, message: str | None) -> None:
        with self._lock:
            self._error = message
            if message:
                self._running = False
                self._events.appendleft(
                    {
                        "ts": _iso(datetime.now(timezone.utc)),
                        "kind": "ERROR",
                        "text": message[:240],
                        "detail": "",
                    }
                )

    def add_event(self, kind: str, text: str, detail: str = "") -> None:
        with self._lock:
            self._events.appendleft(
                {
                    "ts": _iso(datetime.now(timezone.utc)),
                    "kind": kind,
                    "text": text,
                    "detail": detail,
                }
            )

    def publish(
        self,
        *,
        snapshot: BookSnapshot | None,
        score: float,
        metrics: dict[str, float],
        regime: dict[str, Any] | None = None,
        equity: float,
        position: dict[str, Any] | None,
        realised_pnl: float,
        trades_today: int,
        halted: str | None,
        day_start_equity: float,
        books: int,
        orders: int,
        risk: dict[str, Any] | None = None,
        broker_price: float | None = None,
    ) -> None:
        with self._lock:
            self._last_update = datetime.now(timezone.utc)
            self._score = score
            self._metrics = dict(metrics)
            if regime is not None:
                self._regime = dict(regime)
            self._equity = equity
            self._position = position
            self._realised = realised_pnl
            self._trades_today = trades_today
            self._halted = halted
            self._day_start_equity = day_start_equity
            self._counts = {"books": books, "orders": orders}
            if risk is not None:
                self._risk = dict(risk)
            if broker_price is not None:
                self._broker_price = broker_price
            if snapshot is not None and snapshot:
                self._mid = snapshot.mid
                self._spread_ticks = snapshot.spread_ticks(metrics.get("tick_size", 0.01) or 0.01)
                self._books = {
                    "bids": [[lvl.price, lvl.size] for lvl in snapshot.bids],
                    "asks": [[lvl.price, lvl.size] for lvl in snapshot.asks],
                }
                self._curve.append([snapshot.ts.timestamp() * 1000.0, equity])

    # -- reader side ---------------------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "symbol": self._meta["symbol"],
                "mode": self._meta["mode"],
                "feed": self._meta["feed"],
                "risk": dict(self._risk),
                "running": self._running,
                "error": self._error,
                "book": self._books,
                "mid": self._mid,
                "broker_price": self._broker_price,
                "spread_ticks": self._spread_ticks,
                "score": self._score,
                "metrics": dict(self._metrics),
                "regime": dict(self._regime),
                "equity": self._equity,
                "realised_pnl": self._realised,
                "trades_today": self._trades_today,
                "halted": self._halted,
                "day_start_equity": self._day_start_equity,
                "position": dict(self._position) if self._position else None,
                "books": self._counts["books"],
                "orders": self._counts["orders"],
                "started_at": _iso(self._started_at),
                "last_update": _iso(self._last_update),
                "events": list(self._events),
                "equity_curve": list(self._curve),
            }
