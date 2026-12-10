"""CSV journal of orders, rejections and closed trades."""

from __future__ import annotations

import csv
from datetime import datetime, timezone
from pathlib import Path

from bot.execution.base import OrderResult
from bot.models import Signal

_FIELDS = [
    "ts",
    "event",
    "side",
    "lots",
    "price",
    "sl",
    "tp",
    "score",
    "spread",
    "pnl",
    "note",
]


class Journal:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._handle = None
        self._writer = None
        if self.path.parent and str(self.path.parent):
            self.path.parent.mkdir(parents=True, exist_ok=True)
        is_new = not self.path.exists() or self.path.stat().st_size == 0
        self._handle = self.path.open("a", newline="", encoding="utf-8")
        self._writer = csv.DictWriter(self._handle, fieldnames=_FIELDS)
        if is_new:
            self._writer.writeheader()
            self._handle.flush()

    def order(self, signal: Signal, result: OrderResult) -> None:
        self._write(
            event="filled" if result.ok else "rejected",
            side=signal.side.value,
            lots=result.lots if result.lots is not None else "",
            price=result.price if result.price is not None else "",
            sl=result.sl if result.sl is not None else "",
            tp=result.tp if result.tp is not None else "",
            score=round(signal.score, 4),
            spread=round(signal.spread, 4),
            note=(result.message or "") + (f" | {signal.reason}" if signal.reason else ""),
        )

    def skipped(self, ts: datetime, reason: str, score: float = 0.0) -> None:
        self._write(ts=ts, event="skipped", score=round(score, 4), note=reason)

    def trade_closed(self, pnl: float, note: str = "") -> None:
        self._write(event="closed", pnl=round(pnl, 2), note=note)

    def close(self) -> None:
        if self._handle is not None:
            self._handle.close()
            self._handle = None

    def _write(
        self,
        ts: datetime | None = None,
        event: str = "",
        side: str = "",
        lots="",
        price="",
        sl="",
        tp="",
        score="",
        spread="",
        pnl="",
        note: str = "",
    ) -> None:
        if self._writer is None:
            return
        moment = ts or datetime.now(timezone.utc)
        self._writer.writerow(
            {
                "ts": moment.astimezone(timezone.utc).isoformat(timespec="milliseconds"),
                "event": event,
                "side": side,
                "lots": lots,
                "price": price,
                "sl": sl,
                "tp": tp,
                "score": score,
                "spread": spread,
                "pnl": pnl,
                "note": note,
            }
        )
        self._handle.flush()
