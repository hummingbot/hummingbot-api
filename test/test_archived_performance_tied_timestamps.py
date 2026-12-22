"""/archived-bots/{db}/performance must keep a pair's fills in order when timestamps tie.

Each row carries its pair's running totals, and the summary reads each pair's last
row. The frame was put back in time order with pandas' default sort, which is not
stable: fills that share a timestamp (partial fills of one order, or two pairs
filling in the same millisecond) could change places, so a pair's "last row" could
be an earlier running total and the summary dropped the fills and fees after it.

Run with: pytest test/test_archived_performance_tied_timestamps.py -v
"""
import sqlite3

import pytest

pytest.importorskip("pandas")

from utils.hummingbot_database_reader import HummingbotDatabase  # noqa: E402

TRADE_FILL_SCHEMA = """
CREATE TABLE TradeFill (
    config_file_path VARCHAR, strategy VARCHAR, market VARCHAR, symbol VARCHAR,
    base_asset VARCHAR, quote_asset VARCHAR, timestamp BIGINT, order_id VARCHAR,
    trade_type VARCHAR, order_type VARCHAR, price BIGINT, amount BIGINT,
    leverage INTEGER, trade_fee VARCHAR, trade_fee_in_quote BIGINT,
    exchange_trade_id VARCHAR, position VARCHAR
)
"""

PAIRS = ("AAA-USDT", "BBB-USDT")
FILLS_PER_PAIR = 30
TIMESTAMPS = (1_000, 2_000, 3_000)
PRICE, AMOUNT, FEE = 2.0, 1.0, 0.01

# Every fill buys 1 unit at 2.00 and pays 0.01, and each pair has 10 fills on each of
# three timestamps. So whatever the order, a pair ends with volume 60, fees 0.30,
# position 30 and net PnL -0.30 (nothing sold, marked at its own price).
PAIR_VOLUME = FILLS_PER_PAIR * PRICE * AMOUNT
PAIR_FEES = FILLS_PER_PAIR * FEE


@pytest.fixture
def tied_db(tmp_path):
    path = tmp_path / "tied.sqlite"
    connection = sqlite3.connect(path)
    connection.execute(TRADE_FILL_SCHEMA)
    for i in range(FILLS_PER_PAIR * len(PAIRS)):
        pair = PAIRS[i % len(PAIRS)]
        timestamp = TIMESTAMPS[i * len(TIMESTAMPS) // (FILLS_PER_PAIR * len(PAIRS))]
        connection.execute(
            "INSERT INTO TradeFill VALUES ('conf.yml', 'v2', 'gate_io', ?, ?, 'USDT', ?, ?, 'BUY', 'LIMIT', "
            "?, ?, 1, '{}', ?, ?, 'NIL')",
            (pair, pair.split("-")[0], timestamp, f"o-{i}", round(PRICE * 1e6),
             round(AMOUNT * 1e6), round(FEE * 1e6), f"t-{i}"),
        )
    connection.commit()
    connection.close()
    return str(path)


def test_a_pairs_running_totals_stay_in_order(tied_db):
    performance = HummingbotDatabase(tied_db).calculate_trade_based_performance()

    assert performance["timestamp"].is_monotonic_increasing
    for pair in PAIRS:
        rows = performance[performance["trading_pair"] == pair]
        assert rows["cum_volume_quote"].tolist() == pytest.approx(
            [PRICE * AMOUNT * n for n in range(1, FILLS_PER_PAIR + 1)])


def test_the_summary_counts_every_tied_fill(tied_db):
    performance = HummingbotDatabase(tied_db).calculate_trade_based_performance()

    summary = HummingbotDatabase.summarize_trade_based_performance(performance)

    assert summary["total_volume_quote"] == pytest.approx(PAIR_VOLUME * len(PAIRS))
    assert summary["final_net_pnl_quote"] == pytest.approx(-PAIR_FEES * len(PAIRS))
    for row in summary["by_pair"]:
        assert row["volume_quote"] == pytest.approx(PAIR_VOLUME)
        assert row["fees_quote"] == pytest.approx(PAIR_FEES)
        assert row["net_position"] == pytest.approx(FILLS_PER_PAIR * AMOUNT)
