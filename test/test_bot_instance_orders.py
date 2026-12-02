"""A running bot's resting orders are read from its own sqlite.

Finished rows stay in the table and must not come back. The read does not
touch OrderStatus, so a database without that table still answers.
"""

import sqlite3

import pytest

from utils.bot_instance_orders import read_instance_orders, resolve_instance_db


def _write_db(path):
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE "Order" (
            id TEXT PRIMARY KEY,
            market TEXT,
            symbol TEXT,
            order_type TEXT,
            amount INTEGER,
            price INTEGER,
            leverage INTEGER,
            last_status TEXT,
            exchange_order_id TEXT,
            position TEXT,
            creation_timestamp INTEGER
        );
        """
    )
    connection.executemany(
        """INSERT INTO "Order" VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        [
            (
                "buy-open",
                "binance_perpetual",
                "BTC-USDC",
                "LIMIT_MAKER",
                5000,
                59323700000,
                3,
                "BuyOrderCreated",
                "87090412294",
                "OPEN",
                3000,
            ),
            (
                "sell-open",
                "binance_perpetual",
                "BTC-USDC",
                "LIMIT_MAKER",
                4000,
                60000000000,
                3,
                "SellOrderCreated",
                "87090412295",
                "OPEN",
                4000,
            ),
            (
                "buy-cancelled",
                "binance_perpetual",
                "BTC-USDC",
                "LIMIT_MAKER",
                7000,
                59025800000,
                3,
                "OrderCancelled",
                "87090412290",
                "OPEN",
                2000,
            ),
            (
                "buy-filled",
                "binance_perpetual",
                "BTC-USDC",
                "LIMIT_MAKER",
                10000,
                58608900000,
                3,
                "BuyOrderCompleted",
                "87090412283",
                "OPEN",
                1000,
            ),
        ],
    )
    connection.commit()
    connection.close()


def test_only_resting_orders_come_back_unscaled(tmp_path):
    bot = "bot_20261202"
    data = tmp_path / bot / "data"
    data.mkdir(parents=True)
    _write_db(data / f"{bot}.sqlite")

    book = read_instance_orders(bot, instances_root=str(tmp_path))

    assert book["database_present"] is True
    assert "recent_orders" not in book
    assert [order["client_order_id"] for order in book["open_orders"]] == [
        "sell-open",
        "buy-open",
    ]
    opened = book["open_orders"][1]
    assert opened["amount"] == pytest.approx(0.005)
    assert opened["price"] == pytest.approx(59323.7)
    assert opened["side"] == "BUY"
    assert opened["exchange_order_id"] == "87090412294"
    assert book["open_orders"][0]["side"] == "SELL"


def test_missing_database_is_an_empty_book(tmp_path):
    book = read_instance_orders("not_started", instances_root=str(tmp_path))
    assert book["database_present"] is False
    assert book["open_orders"] == []


def test_bot_name_cannot_leave_the_instances_directory(tmp_path):
    with pytest.raises(ValueError):
        resolve_instance_db("../secret", str(tmp_path))
    with pytest.raises(ValueError):
        resolve_instance_db("a/b", str(tmp_path))
