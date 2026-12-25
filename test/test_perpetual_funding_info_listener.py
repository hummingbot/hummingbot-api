"""
Tests that `_start_connector_network` starts the funding info consumers for perpetual connectors.

Trading connectors are started task by task instead of through `start_network()`, which skipped
`PerpetualTrading.start()` and `_listen_for_funding_info()`. The order book tracker still subscribes
to the exchange's funding channel, so its messages piled up in an unbounded asyncio.Queue and the
process grew without limit.

Run with: pytest test/test_perpetual_funding_info_listener.py -v
"""
import asyncio

import pytest

pytest.importorskip("hummingbot")


class FakePerpetualTrading:
    def __init__(self):
        self.started = 0

    def start(self):
        self.started += 1


class FakeSpotConnector:
    """Only the attributes the start path looks at; no perpetual funding pipeline."""

    order_book_tracker = None

    def __init__(self):
        self.stopped = 0

    async def _trading_rules_polling_loop(self):
        await asyncio.Event().wait()

    async def stop_network(self):
        self.stopped += 1


class FakePerpetualConnector(FakeSpotConnector):
    def __init__(self):
        super().__init__()
        self._perpetual_trading = FakePerpetualTrading()
        self._funding_info_listener_task = None
        self.listener_runs = 0

    async def _listen_for_funding_info(self):
        self.listener_runs += 1
        await asyncio.Event().wait()


def _service():
    from services.unified_connector_service import UnifiedConnectorService

    return UnifiedConnectorService.__new__(UnifiedConnectorService)


def _cancel(*tasks):
    for task in tasks:
        if task is not None:
            task.cancel()


@pytest.mark.asyncio
async def test_perpetual_connector_starts_funding_info_consumers():
    connector = FakePerpetualConnector()

    await _service()._start_connector_network(connector)
    await asyncio.sleep(0)

    try:
        assert connector._perpetual_trading.started == 1
        assert connector._funding_info_listener_task is not None
        assert not connector._funding_info_listener_task.done()
        assert connector.listener_runs == 1
    finally:
        _cancel(connector._funding_info_listener_task, connector._trading_rules_polling_task)


@pytest.mark.asyncio
async def test_spot_connector_is_unaffected():
    connector = FakeSpotConnector()

    await _service()._start_connector_network(connector)
    await asyncio.sleep(0)

    try:
        assert not hasattr(connector, "_funding_info_listener_task")
        assert not hasattr(connector, "_perpetual_trading")
    finally:
        _cancel(connector._trading_rules_polling_task)
