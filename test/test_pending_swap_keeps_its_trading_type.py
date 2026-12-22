"""A swap that confirms after the route answered reports under the type it was sent to.

`record_swap` files a swap under its bare venue name, so `raydium/amm` and `raydium/clmm`
list together. The transaction poller reported a late confirmation from that bare name,
and the reporter resolved the type again in Gateway's preference order (router, else
clmm, else amm): a `raydium/amm` swap was reported as `raydium/clmm`, a `uniswap/clmm`
swap as `uniswap/router`. The same swap confirmed inline was labelled correctly, so the
label depended on how fast the chain answered.

These drive the real service, poller and reporter over an in-memory repository, with a
recording stand-in for the LogServerClient so nothing leaves the process.
"""
import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.gateway_client import GatewayClient
from services.gateway_swap_service import GatewaySwapService
from services.gateway_transaction_poller import GatewayTransactionPoller
from services.market_data_service import MarketDataService
from services.volume_metrics import MarketDataRateProvider, VolumeMetricsReporter


class RecordingLogServerClient:
    """Stands in for LogServerClient: keeps every request instead of sending it."""

    def __init__(self, log_server_url: str):
        self.log_server_url = log_server_url
        self.queue = asyncio.Queue()
        self.sent = []

    def request(self, req):
        self.sent.append(json.loads(req["request_obj"]["data"]))


class InMemorySwapRepository:
    """The three repository calls the service makes, over a list of rows."""

    rows = []

    def __init__(self, session):
        pass

    async def create_swap(self, swap_data):
        self.rows.append(SimpleNamespace(timestamp=datetime.now(timezone.utc), **swap_data))

    async def get_pending_swaps(self, limit=100):
        return [row for row in self.rows if row.status == "SUBMITTED"]

    async def update_swap_status(self, transaction_hash, status, **_):
        for row in self.rows:
            if row.transaction_hash == transaction_hash:
                row.status = status


@pytest.fixture
def swap_service(monkeypatch):
    @asynccontextmanager
    async def session_context():
        yield None

    InMemorySwapRepository.rows = []
    monkeypatch.setattr(GatewaySwapService, "repository_class", InMemorySwapRepository)
    return GatewaySwapService(SimpleNamespace(get_session_context=session_context))


@pytest.fixture
def poller(monkeypatch, swap_service):
    monkeypatch.setattr("services.volume_metrics.LogServerClient", RecordingLogServerClient)
    market_data = object.__new__(MarketDataService)
    market_data._prices = {"SOL-USDT": Decimal("150"), "ETH-USDT": Decimal("3000")}
    market_data._quote_token = "USDT"

    gateway_client = GatewayClient("http://gateway.invalid")
    gateway_client._connector_trading_types = {
        "jupiter": ["router"],
        "raydium": ["amm", "clmm"],
        "uniswap": ["router", "amm", "clmm"],
    }
    gateway_client.ping = AsyncMock(return_value=True)
    gateway_client.poll_transaction = AsyncMock(return_value={"txStatus": 1})

    poller = object.__new__(GatewayTransactionPoller)
    poller.max_retry_age = 3600
    poller.gateway_client = gateway_client
    poller.swap_service = swap_service
    poller.volume_reporter = VolumeMetricsReporter(
        rate_provider=MarketDataRateProvider(market_data), instance_id="master_account_hbotapi", enabled=True)
    return poller


async def _submit_then_confirm(poller, connector, network, base):
    """Record a swap as the route does while it is still pending, then let the poller confirm it."""
    await poller.swap_service.record_swap(
        transaction_hash="TX", network=network, connector=connector, wallet_address="WALLET",
        trading_pair=f"{base}-USDC", base_token=base, quote_token="USDC", side="SELL",
        input_amount=Decimal("2"), output_amount=Decimal("0"), price=Decimal("0"),
        slippage_pct=None, gas_fee=None, gas_token=None, status="SUBMITTED", pool_address=None,
    )
    for swap in await poller.swap_service.get_pending_swaps():
        await poller._poll_swap_transaction(swap)
    return poller.volume_reporter._dispatcher.sent


@pytest.mark.asyncio
@pytest.mark.parametrize("connector, network, base, exchange, volume", [
    # Typed: the type the caller named, not the first of Gateway's preference order.
    ("raydium/amm", "solana-mainnet-beta", "SOL", "raydium/amm", "300"),
    ("uniswap/clmm", "ethereum-mainnet", "ETH", "uniswap/clmm", "6000"),
    ("uniswap/amm", "ethereum-mainnet", "ETH", "uniswap/amm", "6000"),
    # Bare: the caller left the type to Gateway's preference order, as the swap itself did.
    ("raydium", "solana-mainnet-beta", "SOL", "raydium/clmm", "300"),
    ("jupiter", "solana-mainnet-beta", "SOL", "jupiter/router", "300"),
])
async def test_a_swap_the_poller_confirms_reports_under_the_type_it_was_sent_to(
        poller, connector, network, base, exchange, volume):
    sent = await _submit_then_confirm(poller, connector, network, base)

    assert [(metric["exchange"], Decimal(metric["value"])) for metric in sent] == [(exchange, Decimal(volume))]


@pytest.mark.asyncio
async def test_the_row_still_files_under_the_bare_venue_name(poller):
    await _submit_then_confirm(poller, "raydium/amm", "solana-mainnet-beta", "SOL")

    row = InMemorySwapRepository.rows[0]
    assert (row.connector, row.trading_type, row.status) == ("raydium", "amm", "CONFIRMED")
