"""A dynamically registered pair gets its trading rule before an executor can use it.

Connectors are created with trading_pairs=[]. Connectors that build trading rules per
pair (xrpl queries the ledger for each pair in self._trading_pairs) therefore start with
an empty trading_rules dict, and subscribing the order book does not build a rule. Adding
a market appended the pair to connector._trading_pairs and stopped there, so an executor
created for that pair died in on_start (validate_sufficient_balance ->
self._trading_rules[trading_pair] -> KeyError: 'USDC-XRP') while the API had answered
201 Created. #208.

These drive the real XrplExchange with only the ledger-query boundary stubbed.
"""
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from hummingbot.connector.exchange.xrpl.xrpl_exchange import XrplExchange
from hummingbot.connector.trading_rule import TradingRule
from xrpl.models.response import ResponseStatus

from services.trading_service import AccountTradingInterface


def _rule(trading_pair: str) -> TradingRule:
    return TradingRule(
        trading_pair, min_order_size=Decimal("0.001"), min_price_increment=Decimal("0.000001"),
        min_base_amount_increment=Decimal("0.000001"), min_notional_size=Decimal("0.000001"))


def _xrpl_connector(trading_required: bool = True) -> XrplExchange:
    """A connector as the API creates it: no pairs, empty rules, ledger queries offline."""
    connector = XrplExchange(
        xrpl_secret_key="",
        wss_node_urls=["wss://xrplcluster.com"],
        max_request_per_minute="12",
        trading_pairs=[],
        trading_required=trading_required,
    )

    async def fake_query_xrpl(request, priority=2, timeout=None):
        return SimpleNamespace(status=ResponseStatus.SUCCESS, result={"account_data": {"TickSize": 15}})

    connector._query_xrpl = fake_query_xrpl
    connector.amm_get_pool_info = AsyncMock(return_value=None)
    connector._update_balances = AsyncMock(return_value=None)
    return connector


def _interface(connector, initialize_order_book=None) -> AccountTradingInterface:
    connector_service = MagicMock()
    connector_service.get_trading_connector = AsyncMock(return_value=connector)
    connector_service.get_account_connectors.return_value = {"xrpl": connector}
    market_data = MagicMock()
    market_data.initialize_order_book = initialize_order_book or AsyncMock(return_value=True)
    return AccountTradingInterface(connector_service, market_data, "master")


async def _created_connector():
    connector = _xrpl_connector()
    # What UnifiedConnectorService._create_and_initialize_trading_connector does at creation.
    await connector._initialize_trading_pair_symbol_map()
    await connector._update_trading_rules()
    assert connector.trading_rules == {}
    return connector


async def test_add_market_builds_the_rule_for_a_dynamically_registered_xrpl_pair():
    connector = await _created_connector()
    interface = _interface(connector)

    await interface.add_market("xrpl", "USDC-XRP")

    assert connector.trading_pairs == ["USDC-XRP"]
    # ExecutorBase.validate_sufficient_balance looks the rule up exactly like this and
    # raised KeyError('USDC-XRP') before the fix.
    rule = connector.trading_rules["USDC-XRP"]
    assert rule.min_price_increment == Decimal("0.000001")
    assert rule.min_base_amount_increment == Decimal("0.000000000000001")


async def test_add_market_loads_rules_for_each_pair_registered_later():
    connector = await _created_connector()
    interface = _interface(connector)

    await interface.add_market("xrpl", "USDC-XRP")
    await interface.add_market("xrpl", "RLUSD-XRP")

    assert connector.trading_pairs == ["USDC-XRP", "RLUSD-XRP"]
    assert set(connector.trading_rules) == {"USDC-XRP", "RLUSD-XRP"}


async def test_a_pair_that_already_has_a_rule_does_not_refetch_rules():
    connector = await _created_connector()
    connector._trading_rules["USDC-XRP"] = _rule("USDC-XRP")
    connector._update_trading_rules = AsyncMock()
    interface = _interface(connector)

    await interface.add_market("xrpl", "USDC-XRP")

    assert connector.trading_pairs == ["USDC-XRP"]
    assert connector._update_trading_rules.await_count == 0


async def test_a_failed_rule_fetch_is_reported_as_503_and_succeeds_on_retry():
    connector = await _created_connector()
    real_update = connector._update_trading_rules
    attempts = 0

    async def flaky_update():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ConnectionError("ledger node unreachable")
        await real_update()

    connector._update_trading_rules = flaky_update
    interface = _interface(connector)

    with pytest.raises(HTTPException) as e:
        await interface.add_market("xrpl", "USDC-XRP")

    # An explicit retryable error instead of a created executor that dies on start.
    assert e.value.status_code == 503
    assert "USDC-XRP" in e.value.detail
    assert "USDC-XRP" not in connector.trading_rules

    await interface.add_market("xrpl", "USDC-XRP")

    assert attempts == 2
    assert "USDC-XRP" in connector.trading_rules


async def test_early_return_with_a_ready_order_book_still_loads_a_missing_rule():
    connector = await _created_connector()
    connector._trading_pairs.append("USDC-XRP")
    connector.order_book_tracker.order_books["USDC-XRP"] = SimpleNamespace(
        snapshot=([["1", "1"]], [["2", "1"]]))
    initialize_order_book = AsyncMock(return_value=True)
    interface = _interface(connector, initialize_order_book=initialize_order_book)
    interface._markets["xrpl"] = {"USDC-XRP"}

    await interface.add_market("xrpl", "USDC-XRP")

    assert initialize_order_book.await_count == 0
    assert "USDC-XRP" in connector.trading_rules


async def test_a_gateway_like_connector_without_trading_rules_is_left_alone():
    connector = SimpleNamespace(_trading_pairs=[])
    interface = _interface(connector)

    await interface.add_market("xrpl", "SOL-USDC")

    assert connector._trading_pairs == ["SOL-USDC"]


async def test_a_data_connector_does_not_fetch_rules():
    connector = _xrpl_connector(trading_required=False)
    connector._update_trading_rules = AsyncMock()
    interface = _interface(connector)

    await interface._register_trading_pair_with_connector(connector, "USDC-XRP", "xrpl")

    assert connector._trading_pairs == ["USDC-XRP"]
    assert connector._update_trading_rules.await_count == 0
