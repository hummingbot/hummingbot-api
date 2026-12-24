"""
Anonymized trade-volume metrics for hummingbot-api.

Two halves, both feeding the same ``filled_usdt_volume`` metric the Hummingbot client sends:

- ``MarketDataRateProvider`` adapts :class:`MarketDataService` to the rate-provider interface
  hummingbot's ``TradeVolumeMetricCollector`` calls (``await stored_or_live_rate(pair)``).
  The connector collectors created by ``UnifiedConnectorService`` price their fills with it.
- ``VolumeMetricsReporter`` reports what the ``/gateway/swap/*`` and ``/gateway/clmm/*``
  routes do. Those routes call Gateway over HTTP with no connector, so no ``OrderFilled``
  event exists for a collector to see. Executors trade through connectors, which report
  through their own collectors, so nothing here is called for executor activity.

Each action is reported once, when its transaction is CONFIRMED: inline by the route when
Gateway confirmed it in the response, otherwise by ``GatewayTransactionPoller`` when it
moves the row from SUBMITTED to CONFIRMED.
"""
import asyncio
import json
import logging
import platform
from decimal import Decimal
from typing import Optional

import aiohttp
from hummingbot.connector.connector_metrics_collector import CLIENT_VERSION, MetricsCollector
from hummingbot.connector.utils import split_hb_trading_pair
from hummingbot.logger.log_server_client import LogServerClient

from services.gateway_client import check_gateway_error

logger = logging.getLogger(__name__)

VALUATION_TOKEN = "USDT"
METRICS_SERVER_URL_PATH = "/client_metrics"
TRADE_VOLUME_METRIC_NAME = "filled_usdt_volume"


def lp_position_volume_quote(base_fee: Decimal, quote_fee: Decimal, price: Decimal, fee_pct: Decimal) -> Decimal:
    """The swap volume, in quote, that paid the fees an LP position earned.

    Fees are a fixed fraction of the volume that crossed the position, so
    volume = fees_in_quote / fee_rate, the formula ``LPExecutor.filled_amount_quote`` uses.

    :param fee_pct: the pool's fee rate as a PERCENT (Gateway's feePct), e.g. 0.04 for 4 bps
    :raises ValueError: when fee_pct or price is not positive
    """
    if fee_pct <= 0:
        raise ValueError(f"LP volume needs a positive pool fee rate, got fee_pct={fee_pct}")
    if price <= 0:
        raise ValueError(f"LP volume needs a positive price to value base fees, got price={price}")
    return (base_fee * price + quote_fee) / (fee_pct / Decimal("100"))


def trade_volume_metric_request(log_server_url: str, instance_id: str, exchange: str, volume_usdt: Decimal) -> dict:
    """The log-server request that reports ``volume_usdt`` of filled volume on ``exchange``.

    The same request ``TradeVolumeMetricCollector`` sends for connector fills.
    """
    return {
        "url": f"{log_server_url}{METRICS_SERVER_URL_PATH}",
        "method": "POST",
        "request_obj": {
            "headers": {"Content-Type": "application/json"},
            "data": json.dumps({
                "source": "hummingbot",
                "name": TRADE_VOLUME_METRIC_NAME,
                "instance_id": instance_id,
                "exchange": exchange,
                "version": CLIENT_VERSION,
                "system": f"{platform.system()} {platform.release()}({platform.platform()})",
                "value": str(volume_usdt)}),
            "params": {"ddtags": f"instance_id:{instance_id},"
                                 f"client_version:{CLIENT_VERSION},"
                                 f"type:metrics",
                       "ddsource": "hummingbot-client"},
        },
    }


class MarketDataRateProvider:
    """Rate provider for ``TradeVolumeMetricCollector``, backed by the API's ticker pool."""

    def __init__(self, market_data_service):
        self._market_data_service = market_data_service

    async def stored_or_live_rate(self, pair: str) -> Optional[Decimal]:
        base, quote = split_hb_trading_pair(pair)
        return self._market_data_service.get_rate(base, quote)

    async def usdt_value(self, token: str, amount: Decimal) -> Optional[Decimal]:
        """``amount`` of ``token`` in USDT, or None when the pool has no rate for it."""
        rate = await self.stored_or_live_rate(f"{token}-{VALUATION_TOKEN}")
        if rate is None:
            return None
        return amount * rate


async def flush_log_server_client(client: LogServerClient, timeout: float = 10.0):
    """Stop ``client`` and send whatever is still queued, awaiting each send.

    ``LogServerClient.stop()`` only cancels its consumer, so a request queued just before
    shutdown is dropped. Each remaining request is sent here before returning.
    """
    client.stop()
    if client.queue.empty():
        return
    async with aiohttp.ClientSession() as session:
        while not client.queue.empty():
            request = client.queue.get_nowait()
            try:
                await asyncio.wait_for(client.send_log(session, request), timeout)
            except Exception as e:
                logger.warning(f"Could not send queued volume metric on shutdown: {e}")


class VolumeMetricsReporter:
    """Reports the volume of manual Gateway swaps and CLMM fee collections."""

    def __init__(self, rate_provider: MarketDataRateProvider, instance_id: str, enabled: bool):
        self._rate_provider = rate_provider
        self._instance_id = instance_id
        self._enabled = enabled
        self._dispatcher = LogServerClient(log_server_url=MetricsCollector.DEFAULT_METRICS_SERVER_URL)

    def start(self):
        if self._enabled:
            self._dispatcher.start()

    async def stop(self):
        if self._enabled:
            await flush_log_server_client(self._dispatcher)

    def _dispatch(self, exchange: str, volume_usdt: Decimal):
        self._dispatcher.request(trade_volume_metric_request(
            log_server_url=self._dispatcher.log_server_url,
            instance_id=self._instance_id,
            exchange=exchange,
            volume_usdt=volume_usdt,
        ))
        logger.info(f"Reported {volume_usdt} USDT of volume on {exchange}")

    async def report_swap(
        self,
        *,
        gateway_client,
        connector: str,
        transaction_hash: str,
        base: str,
        quote: str,
        base_amount: Decimal,
        quote_amount: Optional[Decimal],
    ):
        """Report a confirmed swap's notional under ``connector/type``.

        ``quote_amount`` is None when only the base leg is known (a swap confirmed by the
        poller keeps the request-side leg). Priced through the quote leg when it is known,
        else through the base leg, the order the connector collector uses.

        Never raises: the swap has already settled, so a reporting problem is logged.
        """
        if not self._enabled:
            return
        try:
            name, trading_type = await gateway_client.resolve_swap_route(connector)
            exchange = f"{name}/{trading_type}"
            volume = None
            if quote_amount is not None and quote_amount > 0:
                volume = await self._rate_provider.usdt_value(quote, quote_amount)
            if volume is None:
                volume = await self._rate_provider.usdt_value(base, base_amount)
            if volume is None:
                logger.warning(f"Swap {transaction_hash} on {exchange}: no USDT rate for {quote} or "
                               f"{base}; its volume is not reported")
                return
            if volume <= 0:
                logger.warning(f"Swap {transaction_hash} on {exchange} has no volume to report "
                               f"(base={base_amount}, quote={quote_amount})")
                return
            self._dispatch(exchange, volume)
        except Exception as e:
            logger.warning(f"Could not report volume for swap {transaction_hash}: {e}", exc_info=True)

    async def report_lp_fees(
        self,
        *,
        gateway_client,
        connector: str,
        network: str,
        pool_address: Optional[str],
        transaction_hash: str,
        base_fee: Decimal,
        quote_fee: Decimal,
    ):
        """Report the volume swapped through a CLMM position, from the fees it collected.

        Volume in quote = fees in quote / pool fee rate (``lp_position_volume_quote``), the
        measure ``LPExecutor.filled_amount_quote`` uses. Each close or collect-fees reports
        the fees that transaction collected, so the two never overlap.

        Never raises: the transaction has already settled, so a reporting problem is logged.
        """
        if not self._enabled:
            return
        exchange = f"{connector.split('/', 1)[0]}/clmm"
        try:
            if base_fee <= 0 and quote_fee <= 0:
                return
            if not pool_address:
                logger.warning(f"LP fees collected in {transaction_hash} on {exchange}: pool unknown, so "
                               "the fee rate is unknown; its volume is not reported")
                return
            pool = check_gateway_error(await gateway_client.clmm_pool_info(
                connector=connector, chain_network=network, pool_address=pool_address))
            fee_pct = pool.get("feePct")
            price = pool.get("price")
            if fee_pct is None or Decimal(str(fee_pct)) <= 0 or price is None or Decimal(str(price)) <= 0:
                logger.warning(f"LP fees collected in {transaction_hash} on {exchange}: pool {pool_address} "
                               f"reports feePct={fee_pct}, price={price}; its volume is not reported")
                return
            volume_quote = lp_position_volume_quote(
                base_fee=base_fee, quote_fee=quote_fee,
                price=Decimal(str(price)), fee_pct=Decimal(str(fee_pct)))
            chain, chain_network = gateway_client.parse_network_id(network)
            quote = await gateway_client.resolve_token_symbol(chain, chain_network, pool["quoteTokenAddress"])
            volume = await self._rate_provider.usdt_value(quote, volume_quote)
            if volume is None:
                logger.warning(f"LP fees collected in {transaction_hash} on {exchange}: no USDT rate for "
                               f"{quote}; {volume_quote} {quote} of volume is not reported")
                return
            self._dispatch(exchange, volume)
        except Exception as e:
            logger.warning(f"Could not report LP volume for {transaction_hash}: {e}", exc_info=True)
