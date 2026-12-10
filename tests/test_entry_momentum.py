"""The entry has to be *continuing*, not a one-book spike that is already fading.



Today's detail CSV: all 27 trades exited on ``imbalance_flip`` after a median of

12s, and only 6 of them ever saw the 5.00 target. The pattern is a book that is

one-sided for a book or two, then reverts on the next one - so the score at the

instant of the fill says nothing about the next ten seconds. These tests pin the

countermeasure: over ``entry_momentum_s`` the microprice must have travelled in

the trade's direction, and the score must not have faded.

"""



from dataclasses import replace

from datetime import datetime, timedelta, timezone



import pytest



from bot.config import Config, ConfigError, SignalConfig

from bot.models import BookLevel, BookSnapshot, Side

from bot.strategy.imbalance import ImbalanceStrategy



START = datetime(2026, 11, 30, 5, 0, tzinfo=timezone.utc)

TICK = 0.01





def book(step: int, mid: float, bid_size: float = 100.0, ask_size: float = 5.0) -> BookSnapshot:

    """One book, 300ms after the one before it."""

    bids = [BookLevel(mid - (i + 1) * TICK, bid_size) for i in range(5)]

    asks = [BookLevel(mid + (i + 1) * TICK, ask_size) for i in range(5)]

    return BookSnapshot.build("XAUUSD", START + timedelta(milliseconds=300 * step), bids, asks)





def strategy(**overrides) -> ImbalanceStrategy:

    base = {

        "min_book_events": 5,

        "entry_score": 0.2,

        "cooldown_s": 0.0,

        "vol_sample_s": 0.1,

        "vol_min_buckets": 3,

        "vol_horizon_s": 1.0,

        "tp_cost_mult": 0.0,

        "cost_extra_ticks": 0.0,

        "entry_momentum_s": 5.0,

        "entry_momentum_min_ticks": 8.0,

    }

    base.update(overrides)

    return ImbalanceStrategy(SignalConfig(**base), tick_size=TICK)





def test_flat_microprice_with_a_heavy_bid_is_rejected():

    """Strong imbalance, no movement: the fill that flips three books later."""

    strat = strategy()

    signal = None

    for i in range(40):  # 12s, so the 5s window is covered

        signal = strat.on_book(book(i, 4000.00)) or signal

    assert signal is None

    assert strat.blocked_code == "momentum"

    assert "microprice +0t over 5s" in strat.blocked_reason





def test_microprice_moving_with_the_trade_passes():

    strat = strategy()

    signal = None

    for i in range(40):

        signal = strat.on_book(book(i, 4000.00 + 0.01 * i)) or signal

    assert signal is not None

    assert signal.side is Side.BUY





def test_microprice_moving_against_the_trade_is_rejected():

    """A collapsing book: the bid is heavy but the price is walking away from it."""

    strat = strategy()

    signal = None

    for i in range(40):

        signal = strat.on_book(book(i, 4000.00 - 0.01 * i)) or signal

    assert signal is None

    assert strat.blocked_code == "momentum"





def test_a_fading_score_is_rejected():

    """The microprice has covered the distance, but the imbalance is unwinding.



    That is the late entry: the move already happened and the book is pulling the

    side that produced the score.

    """

    strat = strategy(entry_score=0.1, entry_momentum_min_ticks=4.0)

    # Ten seconds of a very heavy bid drifting up: momentum and score agree.

    for i in range(18):

        strat.on_book(book(i, 4000.00 + 0.01 * i, bid_size=300.0))

    assert strat._score_path  # the window is populated

    # Now the big bid starts to be pulled while the price keeps drifting up.

    blocked = []

    for j in range(6):

        bid_size = 288.0 - 12.0 * j

        signal = strat.on_book(book(18 + j, 4000.18 + 0.01 * j, bid_size=bid_size))

        blocked.append(signal is None)

    assert all(blocked)

    assert strat.blocked_code == "momentum"

    assert "score fading" in strat.blocked_reason





def test_gate_is_off_at_zero():

    strat = strategy(entry_momentum_s=0.0)

    signal = None

    for i in range(12):

        # Alternate one tick so volatility is measurable; net move stays zero.

        signal = strat.on_book(book(i, 4000.00 + 0.01 * (i % 2))) or signal

    assert signal is not None  # a still book still trades when the gate is off

    assert strat.blocked_code is None





def test_window_needs_its_own_warmup():

    strat = strategy(entry_momentum_s=20.0, min_book_events=3, entry_score=0.01)

    for i in range(5):

        strat.on_book(book(i, 4000.00 + 0.01 * i))

    assert strat.blocked_code == "momentum"

    assert "momentum warmup" in strat.blocked_reason





def test_negative_window_is_a_config_error():

    with pytest.raises(ConfigError, match="entry_momentum_s"):

        Config.from_dict({"signal": {"entry_momentum_s": -1.0}})

    with pytest.raises(ConfigError, match="entry_momentum_min_ticks"):

        Config.from_dict({"signal": {"entry_momentum_min_ticks": -5.0}})





def test_live_config_has_the_gate_on():

    cfg = Config.load("config.gold-perp.toml")

    assert cfg.signal.entry_momentum_s == pytest.approx(0.0)

    assert cfg.signal.entry_momentum_min_ticks == pytest.approx(15.0)


