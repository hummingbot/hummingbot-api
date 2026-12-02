import logging
from contextlib import asynccontextmanager
from typing import Any, Awaitable, Callable, Dict, List, Optional

from fastapi import HTTPException
from hummingbot.connector.connector_base import ConnectorBase
from hummingbot.connector.perpetual_derivative_py_base import PerpetualDerivativePyBase
from hummingbot.core.data_type.common import PositionMode

# Create module-specific logger
logger = logging.getLogger(__name__)


def _optional_price(value: Any) -> Optional[float]:
    """A venue price, or None for a blank or the ``"0"`` Binance uses as 'none'."""
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number == 0:
        return None
    return number


def _stored_price(position: Any, name: str) -> Optional[float]:
    """A price the connector kept on the position, when this install stores one."""
    return _optional_price(getattr(position, name, None))


def merge_position_risk(positions: List[Dict], risk_by_key: Dict[tuple, Dict]) -> None:
    """Copy liquidation, mark and margin type onto rows the connector dropped.

    Keyed by ``(trading_pair, position side)``. A row with no matching risk
    line is left alone, so a connector that already filled the prices stays
    as it was.
    """
    for position in positions:
        row = risk_by_key.get((position.get("trading_pair", ""), position.get("side", "")))
        if not isinstance(row, dict):
            continue
        position["liquidation_price"] = _optional_price(row.get("liquidationPrice"))
        position["mark_price"] = _optional_price(row.get("markPrice"))
        margin = row.get("marginType")
        position["margin_type"] = str(margin) if margin else None


async def _attach_binance_risk(connector: Any, positions: List[Dict]) -> None:
    """Read ``v2/positionRisk`` once and attach the prices Position discarded."""
    try:
        rows = await connector._api_get(path_url="v2/positionRisk", is_auth_required=True)
    except Exception as exc:
        logger.warning("Could not read Binance position risk: %s", exc)
        return
    if not isinstance(rows, list):
        return
    index: Dict[tuple, Dict] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        symbol = row.get("symbol")
        if not symbol:
            continue
        try:
            pair = await connector.trading_pair_associated_to_exchange_symbol(symbol)
        except Exception:
            continue
        side = str(row.get("positionSide") or "BOTH")
        index[(pair, side)] = row
    merge_position_risk(positions, index)


def _reads_position_mode(connector: PerpetualDerivativePyBase) -> bool:
    """Whether the connector can ask the exchange for the account's position mode."""
    return (type(connector)._fetch_account_position_mode
            is not PerpetualDerivativePyBase._fetch_account_position_mode)


def _switches_pair_by_pair(connector: PerpetualDerivativePyBase) -> bool:
    """Whether the mode lives on each symbol rather than on the account (bybit).

    Such a connector loops over its registered pairs to switch and cannot report a mode,
    so there is no account-level default the API could address on its own.
    """
    return (type(connector)._execute_set_position_mode
            is not PerpetualDerivativePyBase._execute_set_position_mode
            and not _reads_position_mode(connector))


@asynccontextmanager
async def _exchange_context(connector: PerpetualDerivativePyBase, trading_pair: Optional[str] = None):
    """Lend the connector a listed pair for the duration of an account-level call.

    hummingbot addresses the account through the connector's registered pairs: the base
    switch returns early with none, and bitget derives its product type from the first one.
    The API creates connectors with no pairs, so it supplies one here and takes it back,
    rather than asking the caller for it. The pair list is shared with the order book
    tracker, so the pair must not stay registered without an order book.

    With no trading_pair given, a USDT pair is borrowed only if none is registered.
    """
    pairs = connector._trading_pairs
    pair = trading_pair
    if pair is None and not pairs:
        rules = connector.trading_rules
        pair = next((p for p in rules if p.endswith("-USDT")), next(iter(rules), None))
    borrowed = pair is not None and pair not in pairs
    if borrowed:
        pairs.insert(0, pair)
    try:
        yield
    finally:
        if borrowed and pair in pairs:
            pairs.remove(pair)


async def sync_position_mode(connector: ConnectorBase) -> None:
    """Adopt the exchange's position mode as the connector's local mode, if it can be read."""
    if not isinstance(connector, PerpetualDerivativePyBase) or not _reads_position_mode(connector):
        return
    async with _exchange_context(connector):
        if len(connector.supported_position_modes()) > 1:
            await connector._initialize_position_mode()


class PerpetualTradingService:
    """
    Perpetual-specific trading operations: leverage, position mode and position queries.
    Connector instances are resolved through an injected provider so this service stays
    decoupled from account/credential management.
    """

    def __init__(self, connector_provider: Callable[[str, str], Awaitable[Any]]):
        """
        Initialize the PerpetualTradingService.

        Args:
            connector_provider: Async callable (account_name, connector_name) -> connector instance.
                                Expected to raise HTTPException if the account or connector is not found.
        """
        self._connector_provider = connector_provider

    async def _get_perpetual_connector(self, account_name: str, connector_name: str):
        """
        Get a perpetual connector instance with validation.

        Args:
            account_name: Name of the account
            connector_name: Name of the connector (must be perpetual)

        Returns:
            Perpetual connector instance

        Raises:
            HTTPException: If connector is not perpetual or not found
        """
        if "_perpetual" not in connector_name:
            raise HTTPException(status_code=400, detail=f"Connector '{connector_name}' is not a perpetual connector")
        return await self._connector_provider(account_name, connector_name)

    async def set_leverage(self, account_name: str, connector_name: str,
                           trading_pair: str, leverage: int) -> Dict[str, str]:
        """
        Set leverage for a specific trading pair on a perpetual connector.

        Args:
            account_name: Name of the account
            connector_name: Name of the connector (must be perpetual)
            trading_pair: Trading pair to set leverage for
            leverage: Leverage value (typically 1-125)

        Returns:
            Dictionary with success status and message

        Raises:
            HTTPException: If account/connector not found, not perpetual, or operation fails
        """
        connector = await self._get_perpetual_connector(account_name, connector_name)

        if not hasattr(connector, '_execute_set_leverage'):
            raise HTTPException(status_code=400, detail=f"Connector '{connector_name}' does not support leverage setting")

        try:
            await connector._execute_set_leverage(trading_pair, leverage)
            message = f"Leverage for {trading_pair} set to {leverage} on {connector_name}"
            logger.info(f"Set leverage for {trading_pair} to {leverage} on {connector_name} (Account: {account_name})")
            return {"status": "success", "message": message}

        except Exception as e:
            logger.error(f"Failed to set leverage for {trading_pair} to {leverage}: {e}")
            raise HTTPException(status_code=500, detail=f"Failed to set leverage: {str(e)}")

    async def set_position_mode(self, account_name: str, connector_name: str,
                                position_mode: PositionMode,
                                trading_pair: Optional[str] = None) -> Dict[str, str]:
        """
        Set position mode for a perpetual connector.

        Args:
            account_name: Name of the account
            connector_name: Name of the connector (must be perpetual)
            position_mode: PositionMode.HEDGE or PositionMode.ONEWAY
            trading_pair: Optional scope for exchanges whose mode is not account-wide: the
                product type on bitget (USDT by default), the symbol on bybit. Never registered.

        Returns:
            Dictionary with success status and message

        Raises:
            HTTPException: 400 if the pair is unknown, the mode is unsupported or the exchange
                switches per symbol and none is given; 502 if the exchange did not accept the switch
        """
        connector = await self._get_perpetual_connector(account_name, connector_name)

        if trading_pair and trading_pair not in connector.trading_pairs:
            try:
                await connector.exchange_symbol_associated_to_pair(trading_pair=trading_pair)
            except KeyError:
                raise HTTPException(
                    status_code=400,
                    detail=f"Trading pair '{trading_pair}' is not listed on {connector_name}"
                )

        if not trading_pair and not connector.trading_pairs and _switches_pair_by_pair(connector):
            raise HTTPException(
                status_code=400,
                detail=f"{connector_name} sets the position mode per symbol; pass trading_pair "
                       f"to say which one to switch"
            )

        async with _exchange_context(connector, trading_pair):
            # Validated with the pair in place: bybit's supported_position_modes() depends on
            # the pairs and returns both modes when there are none.
            supported_modes = connector.supported_position_modes()
            if position_mode not in supported_modes:
                supported_values = [mode.value for mode in supported_modes]
                raise HTTPException(
                    status_code=400,
                    detail=f"Position mode '{position_mode.value}' not supported. Supported modes: {supported_values}"
                )

            try:
                # connector.set_position_mode() runs this in the background and cannot report a
                # rejection (e.g. Binance -4068 with open positions). Awaiting it directly does,
                # since the local mode only changes once the exchange confirms.
                await connector._execute_set_position_mode(position_mode)
            except Exception as e:
                logger.error(f"Failed to set position mode to {position_mode.value}: {e}")
                raise HTTPException(status_code=500, detail=f"Failed to set position mode: {str(e)}")

        if connector.position_mode != position_mode:
            raise HTTPException(
                status_code=502,
                detail=f"{connector_name} did not accept position mode {position_mode.value} "
                       f"(still {connector.position_mode.value}); check for open positions or orders "
                       f"and the connector logs"
            )

        message = f"Position mode set to {position_mode.value} on {connector_name}"
        logger.info(f"Set position mode to {position_mode.value} on {connector_name} (Account: {account_name})")
        return {"status": "success", "message": message}

    async def get_position_mode(self, account_name: str, connector_name: str) -> Dict[str, str]:
        """
        Get current position mode for a perpetual connector.

        Args:
            account_name: Name of the account
            connector_name: Name of the connector (must be perpetual)

        Returns:
            Dictionary with current position mode

        Raises:
            HTTPException: If account/connector not found, not perpetual, or operation fails
        """
        connector = await self._get_perpetual_connector(account_name, connector_name)

        if not hasattr(connector, 'position_mode'):
            raise HTTPException(status_code=400, detail=f"Connector '{connector_name}' does not support position mode")

        try:
            # Report the exchange's mode, not a cached one: it may have been changed elsewhere
            await sync_position_mode(connector)
            current_mode = connector.position_mode
            return {
                "position_mode": current_mode.value if current_mode else "UNKNOWN",
                "connector": connector_name,
                "account": account_name
            }

        except Exception as e:
            logger.error(f"Failed to get position mode: {e}")
            raise HTTPException(status_code=500, detail=f"Failed to get position mode: {str(e)}")

    async def get_account_positions(self, account_name: str, connector_name: str) -> List[Dict]:
        """
        Get current positions for a specific perpetual connector.

        Args:
            account_name: Name of the account
            connector_name: Name of the connector (must be perpetual)

        Returns:
            List of position dictionaries

        Raises:
            HTTPException: If account/connector not found or not perpetual
        """
        connector = await self._get_perpetual_connector(account_name, connector_name)

        if not hasattr(connector, 'account_positions'):
            raise HTTPException(status_code=400, detail=f"Connector '{connector_name}' does not support position tracking")

        try:
            # Force position update to ensure current market prices are used
            await connector._update_positions()

            positions = []
            raw_positions = connector.account_positions

            for trading_pair, position_info in raw_positions.items():
                # Convert position data to dict format
                position_dict = {
                    "account_name": account_name,
                    "connector_name": connector_name,
                    "trading_pair": position_info.trading_pair,
                    "side": position_info.position_side.name if hasattr(position_info, 'position_side') else "UNKNOWN",
                    "amount": float(position_info.amount) if hasattr(position_info, 'amount') else 0.0,
                    "entry_price": float(position_info.entry_price) if hasattr(position_info, 'entry_price') else None,
                    "unrealized_pnl": float(position_info.unrealized_pnl) if hasattr(position_info, 'unrealized_pnl') else None,
                    "leverage": float(position_info.leverage) if hasattr(position_info, 'leverage') else None,
                    "liquidation_price": _stored_price(position_info, "liquidation_price"),
                    "mark_price": _stored_price(position_info, "mark_price"),
                }

                # Only include positions with non-zero amounts
                if position_dict["amount"] != 0:
                    positions.append(position_dict)

            # The installed connector builds Position without the liquidation
            # price even though positionRisk already returned it. One extra read
            # fills the gap until that connector is what this process imports.
            if connector_name == "binance_perpetual" and any(
                row.get("liquidation_price") is None for row in positions
            ):
                await _attach_binance_risk(connector, positions)

            return positions

        except Exception as e:
            logger.error(f"Failed to get positions for {connector_name}: {e}")
            raise HTTPException(status_code=500, detail=f"Failed to get positions: {str(e)}")
