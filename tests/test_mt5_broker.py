"""The live adapter re-anchors SL/TP to the price MT5 actually filled at.

The signal is computed on the Hyperliquid book, so the MT5 quote (and the fill) is a
different price. Brackets anchored to the quote would change the stop distance — and
therefore the risk — on every trade.
"""

from types import SimpleNamespace

import pytest

from bot.config import SymbolConfig
from bot.execution.mt5_broker import MT5Broker
from bot.models import Side


class FakeMT5:
    TRADE_ACTION_DEAL = 1
    TRADE_ACTION_SLTP = 6
    TRADE_RETCODE_DONE = 10009
    ORDER_TYPE_BUY = 0
    ORDER_TYPE_SELL = 1
    ORDER_TIME_GTC = 0
    ORDER_FILLING_FOK = 0
    POSITION_TYPE_BUY = 0
    DEAL_ENTRY_OUT = 1
    DEAL_TYPE_BUY = 0
    DEAL_TYPE_SELL = 1
    DEAL_REASON_SL = 4
    DEAL_REASON_TP = 5

    def __init__(self, bid=2333.00, ask=2333.20, fill=None, sltp_retcode=10009):
        self.bid, self.ask = bid, ask
        self.fill = ask if fill is None else fill
        self.sltp_retcode = sltp_retcode
        self.sent: list[dict] = []
        self.deals: list = []

    # -- terminal ---------------------------------------------------------------
    def symbol_info_tick(self, symbol):
        return SimpleNamespace(bid=self.bid, ask=self.ask, time=0, time_msc=0)

    def positions_get(self, ticket=None, symbol=None):
        return [SimpleNamespace(ticket=ticket, price_open=self.fill)]

    def history_deals_get(self, start, end):
        return self.deals

    def last_error(self):
        return (0, "ok")

    def shutdown(self):
        return True

    def order_send(self, request):
        self.sent.append(dict(request))
        if request["action"] == self.TRADE_ACTION_DEAL:
            return SimpleNamespace(retcode=10009, order=555, price=self.fill, volume=request["volume"], comment="done")
        return SimpleNamespace(retcode=self.sltp_retcode, order=0, price=0.0, volume=0.0, comment="done")


def _broker(fake: FakeMT5) -> MT5Broker:
    broker = MT5Broker(
        SymbolConfig(
            name="XAUUSD",
            broker_symbol="XAUUSD",
            tick_size=0.01,
            tick_value=1.0,
            lot_step=0.01,
            min_lot=0.01,
            max_lot=5.0,
            digits=2,
        )
    )
    broker._mt5 = fake
    broker._filling = fake.ORDER_FILLING_FOK
    return broker


def test_buy_stops_are_measured_from_the_fill_not_the_quote():
    # Quote 2333.20 but the terminal fills 30 points worse, at 2333.50.
    fake = FakeMT5(bid=2333.00, ask=2333.20, fill=2333.50)
    result = _broker(fake).market_order(Side.BUY, 0.01, sl_distance=3.0, tp_distance=5.0)

    assert result.ok and result.price == pytest.approx(2333.50)
    deal, modify = fake.sent
    # No brackets on the initial deal: the fill is fetched first, then SL/TP are
    # attached from the real fill price.
    assert deal["sl"] == pytest.approx(0.0) and deal["tp"] == pytest.approx(0.0)
    # Attached from the fill: $3 stop and $5 target from what we actually paid.
    assert modify["action"] == fake.TRADE_ACTION_SLTP
    assert modify["position"] == 555
    assert modify["sl"] == pytest.approx(2330.50) and modify["tp"] == pytest.approx(2338.50)
    assert result.sl == pytest.approx(2330.50) and result.tp == pytest.approx(2338.50)


def test_sell_stops_are_re_anchored_above_the_fill():
    fake = FakeMT5(bid=2333.00, ask=2333.20, fill=2332.60)
    result = _broker(fake).market_order(Side.SELL, 0.02, sl_distance=3.0, tp_distance=5.0)

    assert result.ok
    modify = fake.sent[1]
    assert modify["sl"] == pytest.approx(2335.60) and modify["tp"] == pytest.approx(2327.60)
    assert result.sl == pytest.approx(2335.60) and result.tp == pytest.approx(2327.60)


def test_failed_modification_keeps_the_provisional_stops_and_still_reports_the_fill():
    # A broker that refuses SLTP changes must not turn a good fill into a failed order.
    fake = FakeMT5(bid=2333.00, ask=2333.20, fill=2333.50, sltp_retcode=10013)
    result = _broker(fake).market_order(Side.BUY, 0.01, sl_distance=3.0, tp_distance=5.0)

    assert result.ok is True
    assert result.price == pytest.approx(2333.50)
    assert result.sl == pytest.approx(0.0) and result.tp == pytest.approx(0.0)
    assert "brackets not attached" in result.message
    assert len([r for r in fake.sent if r["action"] == fake.TRADE_ACTION_SLTP]) == 3


def test_account_calls_after_shutdown_say_why_instead_of_crashing():
    # an engine that stops clears the handle; late account reads must not raise
    # AttributeError on None (that used to mask the real reason for the stop)
    broker = _broker(FakeMT5())
    broker.shutdown()
    with pytest.raises(RuntimeError, match="not connected"):
        broker.equity()
    with pytest.raises(RuntimeError, match="not connected"):
        broker.open_positions()


def test_closed_deals_carry_the_exit_price_and_the_bracket_that_filled():
    fake = FakeMT5()
    broker = _broker(fake)
    fake.deals = [
        SimpleNamespace(
            magic=broker.magic,
            entry=fake.DEAL_ENTRY_OUT,
            ticket=91,
            position_id=555,
            type=fake.DEAL_TYPE_SELL,  # an OUT deal sells, so the position was long
            volume=0.10,
            price=2330.50,
            profit=30.0,
            swap=-0.5,
            commission=-0.2,
            time=1_800_000_000,
            reason=fake.DEAL_REASON_TP,
        ),
        SimpleNamespace(  # an entry deal is not a closure
            magic=broker.magic,
            entry=0,
            ticket=90,
            position_id=555,
            type=fake.DEAL_TYPE_BUY,
            volume=0.10,
            price=2333.50,
            profit=0.0,
            swap=0.0,
            commission=0.0,
            time=1_799_999_000,
            reason=0,
        ),
        SimpleNamespace(  # another EA's deal on the same account
            magic=12345,
            entry=fake.DEAL_ENTRY_OUT,
            ticket=92,
            position_id=777,
            type=fake.DEAL_TYPE_SELL,
            volume=0.10,
            price=2331.00,
            profit=5.0,
            swap=0.0,
            commission=0.0,
            time=1_800_000_000,
            reason=fake.DEAL_REASON_SL,
        ),
    ]

    closed = broker.collect_closed()

    assert len(closed) == 1
    trade = closed[0]
    assert trade.reason == "take_profit"
    assert trade.side is Side.BUY
    assert trade.ticket == 555
    assert trade.exit_price == pytest.approx(2330.50)
    assert trade.pnl == pytest.approx(30.0 - 0.5 - 0.2)
    assert broker.collect_closed() == []  # each deal is reported once


def test_fill_price_falls_back_to_the_reported_price_when_no_position_row():
    fake = FakeMT5(bid=2333.00, ask=2333.20, fill=2333.50)
    broker = _broker(fake)
    fake.positions_get = lambda **kw: []
    assert broker._fill_price(555, 2333.40) == pytest.approx(2333.40)
    fake.positions_get = lambda **kw: []
    assert broker._fill_price(555, 0.0) == pytest.approx(2333.20)


def test_equity_retries_a_brief_ipc_failure(monkeypatch):
    fake = FakeMT5()
    calls = []

    def account_info():
        calls.append(1)
        return None if len(calls) == 1 else SimpleNamespace(equity=10_025.0)

    fake.account_info = account_info
    monkeypatch.setattr("bot.execution.mt5_broker.time.sleep", lambda _seconds: None)
    broker = _broker(fake)

    assert broker.equity() == pytest.approx(10_025.0)
    assert len(calls) == 2
    assert broker.connection_error is None


def test_equity_keeps_the_last_value_when_the_terminal_stops_answering(monkeypatch):
    fake = FakeMT5()
    fake.account_info = lambda: None
    monkeypatch.setattr("bot.execution.mt5_broker.time.sleep", lambda _seconds: None)
    broker = _broker(fake)
    broker._last_equity = 9_999.0

    assert broker.equity() == pytest.approx(9_999.0)
    assert "account_info() failed" in broker.connection_error

    # Within the retry window the stale value is reused without hammering IPC.
    fake.account_info = lambda: (_ for _ in ()).throw(AssertionError("called too soon"))
    assert broker.equity() == pytest.approx(9_999.0)

    # Once the terminal answers again the cache and the error clear.
    broker._equity_retry_after = 0.0
    fake.account_info = lambda: SimpleNamespace(equity=10_010.0)
    assert broker.equity() == pytest.approx(10_010.0)
    assert broker.connection_error is None


def test_equity_reinitializes_after_the_terminal_restarts(monkeypatch):
    fake = FakeMT5()
    state = {"down": True, "initialized": 0}

    def account_info():
        return None if state["down"] else SimpleNamespace(equity=10_020.0)

    def initialize():
        state["initialized"] += 1
        state["down"] = False
        return True

    fake.account_info = account_info
    fake.initialize = initialize
    monkeypatch.setattr("bot.execution.mt5_broker.time.sleep", lambda _seconds: None)
    broker = _broker(fake)
    broker._last_equity = 9_999.0

    assert broker.equity() == pytest.approx(10_020.0)
    assert state["initialized"] == 1
    assert broker.connection_error is None
