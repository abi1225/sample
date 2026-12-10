from datetime import datetime, timezone

import pytest

from bot.config import Config, ConfigError
from bot.feeds.csv_replay import CsvReplayFeed


def write(path, text):
    path.write_text(text.strip() + "\n", encoding="utf-8")
    return path


def test_price_level_layout_groups_rows_into_snapshots(tmp_path):
    path = write(
        tmp_path / "l2.csv",
        """
ts,symbol,level,bid_price,bid_size,ask_price,ask_size
2026-03-03T12:00:00.000Z,XAUUSD,1,4049.99,12,4050.01,9
2026-03-03T12:00:00.000Z,XAUUSD,2,4049.98,20,4050.02,14
2026-03-03T12:00:00.100Z,XAUUSD,1,4050.00,11,4050.02,10
        """,
    )
    snapshots = CsvReplayFeed(path, symbol="XAUUSD").load()
    assert len(snapshots) == 2
    first = snapshots[0]
    assert first.best_bid == pytest.approx(4049.99)
    assert first.best_ask == pytest.approx(4050.01)
    assert len(first.bids) == 2 and len(first.asks) == 2
    assert first.ts == datetime(2026, 3, 3, 12, 0, tzinfo=timezone.utc)
    assert snapshots[1].ts > snapshots[0].ts


def test_side_level_layout(tmp_path):
    path = write(
        tmp_path / "l2_long.csv",
        """
ts,side,price,size
2026-03-03T12:00:00Z,bid,4049.99,12
2026-03-03T12:00:00Z,ask,4050.01,9
        """,
    )
    snapshots = CsvReplayFeed(path).load()
    assert len(snapshots) == 1
    assert snapshots[0].best_bid == pytest.approx(4049.99)
    assert snapshots[0].best_ask == pytest.approx(4050.01)


def test_unknown_columns_raise(tmp_path):
    path = write(tmp_path / "bad.csv", "ts,foo\n2026-03-03T12:00:00Z,1")
    with pytest.raises(Exception):
        CsvReplayFeed(path).load()


def test_stream_ends_without_loop(tmp_path):
    path = write(
        tmp_path / "l2.csv",
        """
ts,side,price,size
2026-03-03T12:00:00Z,bid,4049.99,1
2026-03-03T12:00:00Z,ask,4050.01,1
        """,
    )
    assert len(list(CsvReplayFeed(path, loop=False).stream())) == 1


def test_config_round_trip_and_strict_keys(tmp_path):
    config = Config.load("config.example.toml")
    assert config.symbol.name == "XAUUSD"
    assert config.feed.type in {"mt5", "csv", "databento"}

    with pytest.raises(ConfigError):
        Config.from_dict({"signal": {"not_a_key": 1}})

    broken = tmp_path / "broken.toml"
    broken.write_text("[feed\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        Config.load(broken)
