from datetime import datetime, timezone

import pytest

from bot.config import Config
from bot.execution.paper import PaperBroker
from bot.models import BookLevel, BookSnapshot, Side


def book(mid: float = 3500.0) -> BookSnapshot:
    return BookSnapshot.build(
        "XAUUSD",
        datetime(2026, 3, 3, 12, 0, tzinfo=timezone.utc),
        [BookLevel(mid - 0.05, 5.0)],
        [BookLevel(mid + 0.05, 5.0)],
    )


def broker() -> PaperBroker:
    return PaperBroker(Config.from_dict({}).symbol, starting_equity=10_000.0)


def test_paper_broker_holds_several_positions():
    paper = broker()
    paper.on_book(book())
    assert paper.market_order(Side.BUY, 0.10, 3.0, 5.0).ok
    assert paper.market_order(Side.BUY, 0.20, 3.0, 5.0).ok

    positions = paper.open_positions()
    assert len(positions) == 2
    assert sum(p.lots for p in positions) == pytest.approx(0.30)

    paper.on_book(book(3500.50))
    assert paper.equity() > 10_000.0  # both longs marked up
    assert paper.close_all("test") == 2
    assert paper.open_positions() == []


def test_paper_broker_fills_each_bracket_once():
    paper = broker()
    paper.on_book(book())
    paper.market_order(Side.BUY, 0.10, 3.0, 5.0)
    paper.market_order(Side.BUY, 0.10, 3.0, 5.0)

    paper.on_book(book(3510.0))  # both take-profits are crossed
    assert paper.open_positions() == []
    assert len(paper.collect_closed_pnl()) == 2
    assert paper.collect_closed_pnl() == []


def test_paper_broker_stop_and_target_are_per_position():
    paper = broker()
    paper.on_book(book())
    paper.market_order(Side.BUY, 0.10, 3.0, 50.0)  # wide target
    paper.on_book(book(3503.50))  # first stop is 3497.06; neither is touched
    assert len(paper.open_positions()) == 1
