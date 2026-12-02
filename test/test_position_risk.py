"""Liquidation and mark prices survive the trip off Binance positionRisk."""

from services.perpetual_trading_service import _optional_price, merge_position_risk


def test_zero_is_not_a_liquidation_price():
    assert _optional_price("0") is None
    assert _optional_price("") is None
    assert _optional_price(None) is None
    assert _optional_price("40123.4") == 40123.4


def test_risk_row_fills_the_prices_the_connector_dropped():
    positions = [
        {
            "trading_pair": "BTC-USDC",
            "side": "BOTH",
            "amount": 0.01,
            "liquidation_price": None,
            "mark_price": None,
        }
    ]
    merge_position_risk(
        positions,
        {
            ("BTC-USDC", "BOTH"): {
                "liquidationPrice": "41234.5",
                "markPrice": "59339.1",
                "marginType": "cross",
            }
        },
    )
    assert positions[0]["liquidation_price"] == 41234.5
    assert positions[0]["mark_price"] == 59339.1
    assert positions[0]["margin_type"] == "cross"


def test_an_unmatched_row_is_left_alone():
    positions = [{"trading_pair": "ETH-USDT", "side": "LONG", "liquidation_price": None}]
    merge_position_risk(positions, {})
    assert positions[0]["liquidation_price"] is None
    assert "margin_type" not in positions[0]
