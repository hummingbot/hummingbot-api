"""Read a running bot's resting orders from the sqlite its container writes.

Condor's trading-order endpoints read the API process's own connector. A
deployed bot is a different process and records orders only in
``bots/instances/<name>/data/<name>.sqlite``. This reader opens that file
read-only and returns orders that are still open. Finished rows stay in the
table and are not loaded.
"""

from __future__ import annotations

import os
import re
import sqlite3
from typing import Optional

_BOT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,200}$")
_OPEN_STATUSES = ("BuyOrderCreated", "SellOrderCreated")
_SCALE = 1_000_000

# last_status stays at the create event until the order is filled, cancelled,
# or completed, so this is the resting set. Side comes from that status; there
# is no join to OrderStatus.
_OPEN_ORDERS_SQL = """
SELECT
  id,
  market,
  symbol,
  order_type,
  amount,
  price,
  leverage,
  last_status,
  exchange_order_id,
  position,
  creation_timestamp
FROM "Order"
WHERE last_status IN ('BuyOrderCreated', 'SellOrderCreated')
"""


def _side(last_status: str) -> str:
    if last_status.startswith("Buy"):
        return "BUY"
    if last_status.startswith("Sell"):
        return "SELL"
    return ""


def resolve_instance_db(bot_name: str, instances_root: str) -> str:
    """Absolute path of the bot's sqlite, confined to ``instances_root``."""
    if not _BOT_NAME.fullmatch(bot_name):
        raise ValueError(f"Invalid bot name '{bot_name}'")
    root = os.path.realpath(instances_root)
    path = os.path.realpath(os.path.join(root, bot_name, "data", f"{bot_name}.sqlite"))
    if os.path.commonpath([root, path]) != root:
        raise ValueError(f"Invalid bot name '{bot_name}'")
    return path


def read_instance_orders(
    bot_name: str,
    *,
    instances_root: Optional[str] = None,
) -> dict:
    """Resting orders only, with amount and price unscaled.

    A missing database is an empty book (``database_present`` false), not an
    error: a bot can be up for a moment before it creates the file.
    """
    if instances_root is None:
        from utils.file_system import fs_util

        instances_root = fs_util._get_full_path("instances")

    path = resolve_instance_db(bot_name, instances_root)
    if not os.path.isfile(path):
        return {
            "bot_name": bot_name,
            "database_present": False,
            "open_orders": [],
        }

    uri = f"file:{path}?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=2)
    connection.row_factory = sqlite3.Row
    try:
        rows = connection.execute(_OPEN_ORDERS_SQL).fetchall()
    finally:
        connection.close()

    open_orders = []
    for row in rows:
        status = row["last_status"] or ""
        open_orders.append(
            {
                "client_order_id": row["id"],
                "connector_name": row["market"],
                "trading_pair": row["symbol"],
                "order_type": row["order_type"],
                "side": _side(status),
                "amount": (row["amount"] or 0) / _SCALE,
                "price": (row["price"] or 0) / _SCALE,
                "leverage": row["leverage"] or 1,
                "status": status,
                "exchange_order_id": row["exchange_order_id"],
                "position": row["position"],
                "creation_timestamp": row["creation_timestamp"] or 0,
                "open": status in _OPEN_STATUSES,
            }
        )
    open_orders.sort(key=lambda order: order["price"], reverse=True)
    return {
        "bot_name": bot_name,
        "database_present": True,
        "open_orders": open_orders,
    }
