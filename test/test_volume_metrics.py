"""Trade volume reaches the anonymized metrics server (hummingbot-api#261).

Nothing was ever sent: the collectors' rate provider had no `stored_or_live_rate`, nothing
ticked the collectors, and the manual Gateway routes have no connector to report through.
These pin the three paths that now report, against a recording stand-in for the
LogServerClient so nothing leaves the process.
"""
import asyncio
import json
import logging
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee
from hummingbot.core.event.events import MarketEvent, OrderFilledEvent
from hummingbot.core.pubsub import PubSub

from models import CLMMClosePositionRequest, CLMMCollectFeesRequest
from routers.gateway_clmm import close_clmm_position, collect_fees_from_clmm_position
from routers.gateway_swap import _record_and_report_swap
from services.gateway_client import GatewayClient
from services.market_data_service import MarketDataService
from services.unified_connector_service import UnifiedConnectorService
from services.volume_metrics import MarketDataRateProvider, VolumeMetricsReporter

PRICES = {"SOL-USDT": Decimal("150"), "USDC-USDT": Decimal("0.999"), "BTC-USDT": Decimal("60000")}


class RecordingLogServerClient:
    """Stands in for LogServerClient: keeps every request instead of sending it."""

    sent = []

    def __init__(self, log_server_url: str):
        self.log_server_url = log_server_url
        self.queue = asyncio.Queue()

    def start(self):
        pass

    def stop(self):
        pass

    def request(self, req):
        RecordingLogServerClient.sent.append(req)


@pytest.fixture
def sent(monkeypatch):
    RecordingLogServerClient.sent = []
    monkeypatch.setattr("hummingbot.connector.connector_metrics_collector.LogServerClient", RecordingLogServerClient)
    monkeypatch.setattr("services.volume_metrics.LogServerClient", RecordingLogServerClient)

    def metrics():
        return [json.loads(req["request_obj"]["data"]) for req in RecordingLogServerClient.sent]
    return metrics


@pytest.fixture
def rate_provider():
    market_data = object.__new__(MarketDataService)
    market_data._prices = dict(PRICES)
    market_data._quote_token = "USDT"
    return MarketDataRateProvider(market_data)


@pytest.fixture
def reporter(sent, rate_provider):
    return VolumeMetricsReporter(rate_provider=rate_provider, instance_id="master_account_hbotapi", enabled=True)


def _gateway_client(**methods) -> GatewayClient:
    client = GatewayClient("http://gateway.invalid")
    client._connector_trading_types = {"jupiter": ["router"], "meteora": ["clmm"]}
    client._token_symbols = {("solana", "mainnet-beta"): {"So111": "SOL", "EPjF": "USDC"}}
    for name, value in methods.items():
        setattr(client, name, AsyncMock(return_value=value))
    return client


# ---------------------------------------------------------------------------
# Connector fills: priced by the ticker-pool adapter, dispatched by the tick loop
# ---------------------------------------------------------------------------

class FakeConnector(PubSub):
    name = "binance"


async def test_a_connector_fill_is_priced_and_dispatched_by_the_tick_loop(sent, rate_provider):
    service = UnifiedConnectorService(secrets_manager=None)
    service.configure_metrics(enabled=True, activation_interval=Decimal("900"), rate_provider=rate_provider)
    connector = FakeConnector()
    service._initialize_metrics(connector, "master_account", "binance", "master_account:binance")

    # 0.01 BTC at 60,000 USDC: priced through the quote leg, USDC -> USDT.
    connector.trigger_event(MarketEvent.OrderFilled, OrderFilledEvent(
        timestamp=0, order_id="o1", trading_pair="BTC-USDC", trade_type=TradeType.BUY,
        order_type=OrderType.LIMIT, price=Decimal("60000"), amount=Decimal("0.01"),
        trade_fee=AddedToCostTradeFee(),
    ))
    service.start()
    try:
        for _ in range(50):
            if sent():
                break
            await asyncio.sleep(0.01)
    finally:
        await service.stop_all()

    [metric] = sent()
    assert metric["exchange"] == "binance"
    assert metric["instance_id"] == "master_account_hbotapi"
    assert Decimal(metric["value"]) == Decimal("599.4")


# ---------------------------------------------------------------------------
# /gateway/swap/*: reported once, on confirmation, under connector/type
# ---------------------------------------------------------------------------

async def _record_swap(reporter, result):
    return await _record_and_report_swap(
        result=result,
        swap_service=SimpleNamespace(record_swap=AsyncMock()),
        accounts_service=SimpleNamespace(gateway_client=_gateway_client()),
        volume_reporter=reporter,
        connector="jupiter",
        network="solana-mainnet-beta",
        wallet_address="WALLET",
        trading_pair="SOL-USDC",
        base="SOL",
        quote="USDC",
        side="SELL",
        requested_amount=Decimal("1"),
        requested_slippage_pct=None,
    )


async def test_a_confirmed_swap_reports_its_notional_under_the_protocol_label(sent, reporter):
    await _record_swap(reporter, {"signature": "SIG", "status": 1,
                                  "data": {"amountIn": "1", "amountOut": "150"}})

    [metric] = sent()
    assert metric["exchange"] == "jupiter/router"
    assert Decimal(metric["value"]) == Decimal("149.85")  # 150 USDC at 0.999


async def test_a_submitted_swap_is_left_for_the_poller(sent, reporter):
    # Reporting it here too would count it twice once the poller confirms it.
    await _record_swap(reporter, {"signature": "SIG", "status": 0})
    assert sent() == []


async def test_a_swap_with_no_usdt_rate_is_skipped_with_a_warning(sent, reporter, caplog):
    with caplog.at_level(logging.WARNING, logger="services.volume_metrics"):
        await reporter.report_swap(
            gateway_client=_gateway_client(), connector="jupiter", transaction_hash="SIG",
            base="BONK", quote="WIF", base_amount=Decimal("1"), quote_amount=Decimal("1"))

    assert sent() == []
    assert "no USDT rate" in caplog.text


# ---------------------------------------------------------------------------
# /gateway/clmm/*: fees / fee rate, in USDT
# ---------------------------------------------------------------------------

POOL_INFO = {"address": "POOL", "baseTokenAddress": "So111", "quoteTokenAddress": "EPjF",
             "feePct": 0.25, "price": 150}


def _clmm_service():
    return SimpleNamespace(
        get_position_wallet=AsyncMock(return_value="WALLET"),
        get_position_pool_address=AsyncMock(return_value="POOL"),
        record_close=AsyncMock(),
        record_collect_fees=AsyncMock(),
    )


async def test_a_confirmed_close_reports_fees_over_fee_rate_in_usdt(sent, reporter):
    gateway_client = _gateway_client(
        clmm_positions_owned=[{"address": "POS", "poolAddress": "POOL", "price": 150,
                               "baseFeeAmount": 0.01, "quoteFeeAmount": 0.5}],
        clmm_close_position={"signature": "SIG", "status": 1,
                             "data": {"baseFeeAmountCollected": 0.01, "quoteFeeAmountCollected": 0.5}},
        clmm_pool_info=POOL_INFO,
    )
    await close_clmm_position(
        CLMMClosePositionRequest(connector="meteora", network="solana-mainnet-beta", position_address="POS"),
        accounts_service=SimpleNamespace(gateway_client=gateway_client),
        clmm_service=_clmm_service(),
        volume_reporter=reporter,
    )

    # (0.01 SOL * 150 + 0.5 USDC) / 0.25% = 800 USDC swapped through the position;
    # at 0.999 USDT per USDC that is 799.2 USDT.
    [metric] = sent()
    assert metric["exchange"] == "meteora/clmm"
    assert Decimal(metric["value"]) == Decimal("799.2")
    gateway_client.clmm_pool_info.assert_awaited_once_with(
        connector="meteora", chain_network="solana-mainnet-beta", pool_address="POOL")


async def test_collect_fees_with_an_unknown_fee_rate_is_skipped_with_a_warning(sent, reporter, caplog):
    gateway_client = _gateway_client(
        clmm_positions_owned=[],
        clmm_collect_fees={"signature": "SIG", "status": 1,
                           "data": {"baseFeeAmountCollected": 0.01, "quoteFeeAmountCollected": 0.5}},
        clmm_pool_info={**POOL_INFO, "feePct": None},
    )
    with caplog.at_level(logging.WARNING, logger="services.volume_metrics"):
        response = await collect_fees_from_clmm_position(
            CLMMCollectFeesRequest(connector="meteora", network="solana-mainnet-beta", position_address="POS"),
            accounts_service=SimpleNamespace(gateway_client=gateway_client),
            clmm_service=_clmm_service(),
            volume_reporter=reporter,
        )

    assert response.status == "confirmed"
    assert sent() == []
    assert "feePct=None" in caplog.text
