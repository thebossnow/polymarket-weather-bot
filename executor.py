"""
executor.py - Order placement via Polymarket global CLOB API.
Uses py-clob-client with signature_type=1 (proxy wallet / Magic.link accounts).

IMPORTANT: DRY_RUN = True until paper trading validates your edge.
           Only set DRY_RUN = False after 7+ days of paper-trade verification.
"""

import os
import logging
import concurrent.futures
from dotenv import load_dotenv
from py_clob_client.client import ClobClient
from py_clob_client.clob_types import OrderArgs, OrderType, PartialCreateOrderOptions
from py_clob_client.order_builder.constants import BUY
from set_allowances import set_conditional_allowance

load_dotenv()
logger = logging.getLogger(__name__)

CLOB_HOST = "https://clob.polymarket.com"
CHAIN_ID  = 137  # Polygon Mainnet

# -----------------------------------------------------------------------
# SAFETY FLAG - Change to False ONLY when ready for live trading
# -----------------------------------------------------------------------
DRY_RUN = True


def get_client() -> ClobClient:
    """
    Creates an authenticated CLOB client using proxy wallet credentials.
    signature_type=1 is required for Magic.link / Polymarket proxy wallets.
    """
    pk     = os.getenv("POLYMARKET_PRIVATE_KEY")
    funder = os.getenv("POLYMARKET_FUNDER")
    if not pk or not funder:
        raise EnvironmentError(
            "POLYMARKET_PRIVATE_KEY and POLYMARKET_FUNDER must be set in .env"
        )
    client = ClobClient(
        CLOB_HOST,
        key=pk,
        chain_id=CHAIN_ID,
        signature_type=1,
        funder=funder,
    )
    client.set_api_creds(client.create_or_derive_api_creds())
    return client


def place_buy_order(token_id: str, price: float, size_usdc: float) -> dict:
    """
    Places a GTC limit BUY order for the YES outcome of a market.

    Args:
        token_id:   outcome token ID from market metadata (yes_token_id)
        price:      limit price as probability (0.01 to 0.99)
        size_usdc:  USDC amount to spend

    Returns:
        dict with order details (or simulated response in DRY_RUN mode)
    """
    if not (0.01 <= price <= 0.99):
        logger.error(f"Invalid price {price} - must be between 0.01 and 0.99")
        return {"status": "REJECTED", "reason": "invalid_price"}

    num_shares = size_usdc / price

    if num_shares < 5:
        msg = f"Order too small: {num_shares:.2f} shares (minimum is 5)"
        logger.warning(msg)
        return {"status": "REJECTED", "reason": "below_minimum_shares"}

    if DRY_RUN:
        msg = (
            f"[DRY RUN] Would BUY {num_shares:.2f} shares "
            f"@ ${price:.4f} = ${size_usdc:.2f} USDC "
            f"| token={token_id[:16]}..."
        )
        logger.info(msg)
        print(msg)
        return {
            "orderID": "DRY_RUN",
            "status":  "simulated",
            "token_id": token_id,
            "price":    price,
            "size":     num_shares,
            "size_usdc": size_usdc,
        }

    # Live trading
    client = get_client()
    try:
        # Ensure conditional token allowance is set for this specific token.
        # Must run before order submission; kept sequential (blockchain tx).
        set_conditional_allowance(client, token_id)

        # get_tick_size and get_neg_risk are independent read-only GET
        # requests. Fetch them in parallel to cut pre-order latency roughly
        # in half. Both use the same client object; py-clob-client GET calls
        # are stateless so concurrent reads are safe.
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            fut_tick = pool.submit(client.get_tick_size, token_id)
            fut_neg  = pool.submit(client.get_neg_risk,  token_id)
            tick_size = fut_tick.result()
            neg_risk  = fut_neg.result()

        order_args = OrderArgs(
            price=price,
            size=num_shares,
            side=BUY,
            token_id=token_id,
        )
        options = PartialCreateOrderOptions(tick_size=tick_size, neg_risk=neg_risk)
        resp = client.create_and_post_order(order_args, options)

        logger.info(
            f"Order placed: id={resp.get('orderID')} | "
            f"token={token_id[:16]}... | "
            f"{num_shares:.2f} shares @ ${price:.4f} | "
            f"tick={tick_size} neg_risk={neg_risk} | "
            f"status={resp.get('status')}"
        )
        return resp

    except Exception as e:
        logger.error(f"Order failed for token {token_id[:16]}...: {e}")
        return {"status": "FAILED", "reason": str(e)}


def cancel_order(order_id: str) -> dict:
    """Cancels an open order by ID."""
    if DRY_RUN:
        msg = f"[DRY RUN] Would CANCEL order {order_id}"
        logger.info(msg)
        print(msg)
        return {"status": "simulated_cancel", "orderID": order_id}

    client = get_client()
    try:
        result = client.cancel(order_id)
        logger.info(f"Order cancelled: {order_id}")
        return result
    except Exception as e:
        logger.error(f"Cancel failed for {order_id}: {e}")
        return {"status": "FAILED", "reason": str(e)}


def get_open_orders() -> list:
    """Returns all currently open orders on the account."""
    if DRY_RUN:
        return []
    client = get_client()
    try:
        return client.get_orders()
    except Exception as e:
        logger.error(f"Failed to fetch open orders: {e}")
        return []


if __name__ == "__main__":
    print(f"Executor loaded. DRY_RUN = {DRY_RUN}")
    print("Testing credential loading (no order placed)...")
    try:
        # Just instantiate client to verify credentials load
        client = get_client()
        print("Credentials loaded successfully.")
        print(f"CLOB host: {CLOB_HOST}")
        print(f"Chain ID:  {CHAIN_ID}")
    except EnvironmentError as e:
        print(f"ERROR: {e}")
