"""Rent a close does not give back is reported, and counted in the position's PnL (#248).

Opening a Raydium CLMM position locks 0.01836676 SOL of rent; closing it refunds
0.00356616 SOL, because the position NFT's mint and metadata accounts are burned rather
than closed. The remaining 0.0148006 SOL is a real cost of the position, and on a small
one it is the largest cost there is — yet the API returned the two figures side by side,
never their difference, described `position_rent` as "refunded on close", and built
`pnl_summary` from token amounts and fees alone.

These tests pin three things: the difference is its own field on both position tables,
it is only ever a measured value (never a zero standing in for "unknown"), and it reaches
`total_pnl_quote` exactly when the pair itself can price the native token.
"""
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from database.repositories.gateway_amm_repository import GatewayAMMRepository
from database.repositories.gateway_clmm_repository import (
    WRAPPED_SOL_MINT,
    GatewayCLMMRepository,
    native_token_price_in_quote,
    unrecovered_position_rent,
)
from models.gateway_trading import CLMMOpenPositionResponse

# The mainnet figures from the issue (open Z8uXxer..., close 53VkDGG...).
RENT_LOCKED = Decimal("0.01836676")
RENT_REFUNDED = Decimal("0.00356616")
RENT_UNRECOVERED = Decimal("0.0148006")
SOL_PRICE = 106.0


def _position(**overrides):
    """A closed Raydium SOL-USDC position whose liquidity came back unchanged."""
    fields = dict(
        position_address="9xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin",
        pool_address="3ucNos4NbumPLZNWztqGHNFFgkHeRMBQAVemeeomsUxv",
        network="solana-mainnet-beta",
        connector="raydium",
        wallet_address="82SggYRE2Vo4jN4a2pk3aQ4SET4ctafZJGbowmCqyHx5",
        trading_pair="SOL-USDC",
        base_token="SOL",
        quote_token="USDC",
        created_at=datetime(2026, 10, 22, 3, 0, tzinfo=timezone.utc),
        closed_at=datetime(2026, 10, 22, 4, 0, tzinfo=timezone.utc),
        status="CLOSED",
        lower_price=Decimal("100"),
        upper_price=Decimal("112"),
        lower_bin_id=None,
        upper_bin_id=None,
        entry_price=Decimal(str(SOL_PRICE)),
        current_price=Decimal(str(SOL_PRICE)),
        percentage=Decimal("0.12"),
        initial_base_token_amount=Decimal("0.01"),
        initial_quote_token_amount=Decimal("1.11"),
        position_rent=RENT_LOCKED,
        position_rent_refunded=RENT_REFUNDED,
        base_token_amount=Decimal("0.01"),
        quote_token_amount=Decimal("1.11"),
        in_range="IN_RANGE",
        base_fee_collected=Decimal("0"),
        quote_fee_collected=Decimal("0"),
        base_fee_pending=Decimal("0"),
        quote_fee_pending=Decimal("0"),
        last_updated=datetime(2026, 10, 22, 4, 0, tzinfo=timezone.utc),
    )
    fields.update(overrides)
    return SimpleNamespace(**fields)


def _to_dict(**overrides):
    return GatewayCLMMRepository(session=None).position_to_dict(_position(**overrides))


def test_the_unrecovered_rent_is_its_own_field():
    result = _to_dict()

    assert result["position_rent"] == pytest.approx(0.01836676)
    assert result["position_rent_refunded"] == pytest.approx(0.00356616)
    assert result["position_rent_unrecovered"] == pytest.approx(0.0148006)


def test_the_difference_is_exact_in_decimal():
    assert unrecovered_position_rent("CLOSED", RENT_LOCKED, RENT_REFUNDED) == RENT_UNRECOVERED
    # Floats, as the executor path hands them over, must not smear the last digits.
    assert unrecovered_position_rent("CLOSED", 0.01836676, 0.00356616) == RENT_UNRECOVERED


def test_a_full_refund_reports_zero_not_none():
    """Meteora returns everything: zero is a measurement, and must be shown as one."""
    result = _to_dict(connector="meteora", position_rent=Decimal("0.05788"),
                      position_rent_refunded=Decimal("0.05788"))

    assert result["position_rent_unrecovered"] == 0.0
    assert result["pnl_summary"]["unrecovered_rent_quote"] == 0.0
    assert result["pnl_summary"]["total_pnl_quote"] == 0.0


@pytest.mark.parametrize("rent, refunded", [
    (RENT_LOCKED, None),     # still open, or closed before the refund was measured
    (None, RENT_REFUNDED),   # opened elsewhere: the lock was never seen
    (None, None),            # a chain without rent
])
def test_unmeasured_rent_is_none_and_leaves_pnl_alone(rent, refunded):
    result = _to_dict(position_rent=rent, position_rent_refunded=refunded)

    assert result["position_rent_unrecovered"] is None
    assert result["pnl_summary"]["unrecovered_rent_quote"] is None
    assert result["pnl_summary"]["total_pnl_quote"] == 0.0


def test_a_position_not_yet_marked_closed_reports_no_loss():
    """A confirmed close stores the refund before the poller marks the row CLOSED."""
    result = _to_dict(status="OPEN", closed_at=None)

    assert result["position_rent_refunded"] == pytest.approx(0.00356616)
    assert result["position_rent_unrecovered"] is None
    assert result["pnl_summary"]["unrecovered_rent_quote"] is None
    assert result["pnl_summary"]["total_pnl_quote"] == 0.0


def test_unrecovered_rent_is_subtracted_from_pnl():
    """The issue's case: same liquidity out as in, so the whole PnL is the rent."""
    with_rent = _to_dict()["pnl_summary"]
    without_rent = _to_dict(position_rent=None, position_rent_refunded=None)["pnl_summary"]

    rent_quote = float(RENT_UNRECOVERED) * SOL_PRICE  # ~1.57 USDC
    assert with_rent["unrecovered_rent_quote"] == pytest.approx(rent_quote)
    assert without_rent["total_pnl_quote"] == 0.0
    assert with_rent["total_pnl_quote"] == pytest.approx(-rent_quote)
    assert with_rent["total_pnl_pct"] == pytest.approx(-rent_quote / with_rent["initial_value_quote"] * 100,
                                                       abs=1e-4)
    # Only the bottom line moves: the liquidity and fee figures describe tokens, not rent.
    for key in ("initial_value_quote", "current_lp_value_quote", "total_fees_value_quote",
                "current_total_value_quote", "hodl_value_quote", "impermanent_loss_quote"):
        assert with_rent[key] == without_rent[key]


def test_rent_is_valued_at_one_when_the_native_token_is_the_quote():
    result = _to_dict(trading_pair="JUP-SOL", base_token="JUP", quote_token="SOL",
                      entry_price=Decimal("0.004"), current_price=Decimal("0.004"),
                      initial_base_token_amount=Decimal("100"), initial_quote_token_amount=Decimal("0.4"),
                      base_token_amount=Decimal("100"), quote_token_amount=Decimal("0.4"))

    assert result["pnl_summary"]["unrecovered_rent_quote"] == pytest.approx(0.0148006)
    assert result["pnl_summary"]["total_pnl_quote"] == pytest.approx(-0.0148006)


def test_a_pair_without_the_native_token_reports_rent_but_does_not_guess_its_value():
    """JUP-USDC carries no SOL price, so PnL stays in tokens and the field says so."""
    result = _to_dict(trading_pair="JUP-USDC", base_token="JUP", quote_token="USDC",
                      entry_price=Decimal("0.42"), current_price=Decimal("0.42"))

    assert result["position_rent_unrecovered"] == pytest.approx(0.0148006)
    assert result["pnl_summary"]["unrecovered_rent_quote"] is None
    assert result["pnl_summary"]["total_pnl_quote"] == 0.0


@pytest.mark.parametrize("network, base, quote, price, expected", [
    ("solana-mainnet-beta", "SOL", "USDC", 106.0, 106.0),
    ("solana-mainnet-beta", "wsol", "USDC", 106.0, 106.0),
    # Tokens Gateway could not resolve to a symbol are stored by address.
    ("solana-mainnet-beta", WRAPPED_SOL_MINT, "USDC", 106.0, 106.0),
    ("solana-mainnet-beta", "JUP", "SOL", 0.004, 1.0),
    ("solana-mainnet-beta", "JUP", "USDC", 0.42, None),
    ("solana-mainnet-beta", "SOL", "USDC", None, None),
    ("ethereum-mainnet", "WETH", "USDC", 3000.0, 3000.0),
    ("ethereum-mainnet", "SOL", "USDC", 106.0, None),   # SOL is not ethereum's native token
    ("madeupchain-mainnet", "SOL", "USDC", 106.0, None),
    (None, "SOL", "USDC", 106.0, None),
])
def test_native_token_price_in_quote(network, base, quote, price, expected):
    assert native_token_price_in_quote(network, base, quote, price) == expected


def test_amm_positions_report_the_same_field():
    position = SimpleNamespace(
        position_address="9xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin",
        pool_address="2sf5NYcY4zUPXUSmG6f66mskb24t5F8S11pC1Nz5nQT3",
        connector="meteora", network="solana-mainnet-beta",
        wallet_address="82SggYRE2Vo4jN4a2pk3aQ4SET4ctafZJGbowmCqyHx5",
        trading_pair="SOL-USDC", base_token="SOL", quote_token="USDC", status="CLOSED",
        created_at=None, closed_at=None,
        initial_base_token_amount=Decimal("0.01"), initial_quote_token_amount=Decimal("1.11"),
        base_token_amount=Decimal("0"), quote_token_amount=Decimal("0"), lp_token_amount=None,
        position_rent=RENT_LOCKED, position_rent_refunded=RENT_REFUNDED,
        entry_price=Decimal("106"), current_price=Decimal("106"),
    )
    repository = GatewayAMMRepository(session=None)

    assert repository.position_to_dict(position)["position_rent_unrecovered"] == pytest.approx(0.0148006)

    position.status = "OPEN"  # e.g. liquidity added back to a position closed before
    assert repository.position_to_dict(position)["position_rent_unrecovered"] is None

    position.status, position.position_rent_refunded = "CLOSED", None
    assert repository.position_to_dict(position)["position_rent_unrecovered"] is None


def test_position_rent_is_not_documented_as_refunded_in_full():
    description = CLMMOpenPositionResponse.model_fields["position_rent"].description

    assert "(refunded on close)" not in description
    assert "position_rent_refunded" in description
