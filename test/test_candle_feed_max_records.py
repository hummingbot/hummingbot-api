"""
Regression tests: a cached candle feed must not cap later requests at the first caller's size.

The feed key is (connector, trading_pair, interval) and ignores max_records, while a feed's
buffer is sized once from the max_records it was created with. Before the fix, a first request
for 3 candles left a 3-record feed cached, and every later request for 40 got only 3 until the
feed sat unused long enough to be cleaned up.

Replacing a feed must not strand requests still waiting on the old one, and a waiting request's
timeout cleanup must not stop the replacement.

Run with: pytest test/test_candle_feed_max_records.py -v
"""
import asyncio
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from hummingbot.data_feed.candles_feed.data_types import CandlesConfig

from config import settings
from models.market_data import CandlesConfigRequest
from routers.market_data import get_candles
from services.market_data_service import MarketDataService


class FakeCandleFeed:
    def __init__(self, config: CandlesConfig):
        self.config = config
        self.max_records = config.max_records
        self.started = False
        self.stopped = False
        self.ready = False
        self.candles_df = pd.DataFrame({"timestamp": range(config.max_records), "close": [1.0] * config.max_records})

    async def initialize_exchange_data(self):
        await asyncio.sleep(0)

    async def fetch_candles(self, end_time=None, limit=50):
        await asyncio.sleep(0)
        return np.zeros((limit, 6))

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True


class FakeCandlesFactory:
    _candles_map = {"binance": FakeCandleFeed}

    def __init__(self):
        self.created = []

    def get_candle(self, config: CandlesConfig) -> FakeCandleFeed:
        feed = FakeCandleFeed(config)
        self.created.append(feed)
        return feed


@pytest.fixture
def factory(monkeypatch):
    fake = FakeCandlesFactory()
    monkeypatch.setattr("services.market_data_service.CandlesFactory", fake)
    monkeypatch.setattr("routers.market_data.CandlesFactory", fake)
    return fake


@pytest.fixture
def service():
    return MarketDataService(connector_service=None)


def config(max_records: int) -> CandlesConfig:
    return CandlesConfig(connector="binance", trading_pair="BTC-USDT", interval="4h", max_records=max_records)


def request_for(service: MarketDataService):
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(market_data_service=service)))


def candles_request(max_records: int) -> CandlesConfigRequest:
    return CandlesConfigRequest(connector_name="binance", trading_pair="BTC-USDT", interval="4h", max_records=max_records)


async def wait_until(predicate, attempts: int = 200):
    for _ in range(attempts):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition never became true")


# ==================== Feed replacement ====================

async def test_larger_request_replaces_a_smaller_cached_feed(service, factory):
    small = await service.get_candles_feed(config(3))
    large = await service.get_candles_feed(config(40))

    assert large is not small
    assert large.max_records == 40
    assert large.started is True
    assert small.stopped is True, "the replaced feed must be stopped, or its subscription leaks"
    assert len(service._candle_feeds) == 1


async def test_smaller_or_equal_request_reuses_the_cached_feed(service, factory):
    first = await service.get_candles_feed(config(40))

    assert await service.get_candles_feed(config(3)) is first
    assert await service.get_candles_feed(config(40)) is first
    assert len(factory.created) == 1
    assert first.stopped is False


async def test_concurrent_larger_requests_replace_the_feed_once(service, factory):
    await service.get_candles_feed(config(3))

    feeds = await asyncio.gather(*(service.get_candles_feed(config(40)) for _ in range(5)))

    assert len(factory.created) == 2
    assert all(feed is feeds[0] for feed in feeds)
    referenced = {id(feed) for feed in service._candle_feeds.values()}
    orphans = [f for f in factory.created if f.started and not f.stopped and id(f) not in referenced]
    assert orphans == []


async def test_replacement_is_recorded_in_feed_configs(service, factory):
    await service.get_candles_feed(config(3))
    await service.get_candles_feed(config(40))

    (_, recorded), = service._feed_configs.values()
    assert recorded.max_records == 40


# ==================== Identity-guarded cleanup ====================

async def test_stopping_a_replaced_feed_leaves_the_replacement_running(service, factory):
    small = await service.get_candles_feed(config(3))
    large = await service.get_candles_feed(config(40))

    service.stop_candle_feed(config(3), feed=small)

    assert large.stopped is False
    assert service.get_registered_candle_feed(config(40)) is large


async def test_stopping_the_registered_feed_by_identity_still_works(service, factory):
    feed = await service.get_candles_feed(config(40))

    service.stop_candle_feed(config(40), feed=feed)

    assert feed.stopped is True
    assert service.get_registered_candle_feed(config(40)) is None


# ==================== Requests waiting on a feed that gets replaced ====================

async def test_waiting_request_follows_the_replacement(service, factory, monkeypatch):
    monkeypatch.setattr(settings.market_data, "candles_ready_timeout", 5)

    small_request = asyncio.create_task(get_candles(request_for(service), candles_request(3)))
    await wait_until(lambda: len(factory.created) == 1)

    large_request = asyncio.create_task(get_candles(request_for(service), candles_request(40)))
    await wait_until(lambda: len(factory.created) == 2)
    factory.created[1].ready = True

    small_rows, large_rows = await asyncio.gather(small_request, large_request)

    assert len(small_rows) == 3
    assert len(large_rows) == 40
    assert factory.created[0].stopped is True
    assert factory.created[1].stopped is False
