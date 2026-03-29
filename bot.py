"""
bot.py - Main bot entry point and scheduler loop.
Runs every 30 minutes. Scans all active weather markets, calculates edges,
and places orders when thresholds are met.

Run with: python3 bot.py
Stop with: Ctrl+C  (or detach screen session: Ctrl+A then D)
"""

import schedule
import time
import threading
import logging
import os
from datetime import datetime, timezone

from weather import get_forecast, celsius_to_fahrenheit
from markets import get_weather_markets, parse_market_metadata, get_market_price, get_midpoint_price, get_client as get_clob_client
from strategy import (
    forecast_probability,
    find_edge,
    should_trade,
    kelly_position_size,
    convert_forecast_to_market_unit,
    ENTRY_THRESHOLD,
    MIN_HOURS_TO_RES,
)
from executor import place_buy_order, DRY_RUN
from logger import log_trade, log_scan

# -----------------------------------------------------------------------
# Configuration
# -----------------------------------------------------------------------
BANKROLL        = 200.0   # Total USDC available - update to match your balance
SCAN_INTERVAL   = 30      # Minutes between scans
LOG_LEVEL       = logging.INFO

# -----------------------------------------------------------------------
# Logging setup
# -----------------------------------------------------------------------
logging.basicConfig(
    handlers=[
        logging.FileHandler("bot.log"),
        logging.StreamHandler(),          # Also print to terminal
    ],
    level=LOG_LEVEL,
    format="%(asctime)s %(levelname)s [%(module)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)

# -----------------------------------------------------------------------
# Heartbeat thread (LIVE mode only)
# Polymarket cancels all orders if a heartbeat is not sent within 10s
# once the heartbeat session has been established. We send every 5s.
# -----------------------------------------------------------------------
_heartbeat_stop = threading.Event()


def _heartbeat_loop() -> None:
    """Background thread: sends a heartbeat to CLOB every 5 seconds."""
    hb_id = "weather-bot-hb"
    logger.info("Heartbeat thread started.")
    try:
        client = get_clob_client()
    except Exception as e:
        logger.error(f"Heartbeat: could not create CLOB client: {e}")
        return

    while not _heartbeat_stop.is_set():
        try:
            client.post_heartbeat(hb_id)
        except Exception as e:
            logger.warning(f"Heartbeat failed (will retry): {e}")
            # Re-auth on failure
            try:
                client = get_clob_client()
            except Exception:
                pass
        _heartbeat_stop.wait(5)
    logger.info("Heartbeat thread stopped.")


def start_heartbeat() -> threading.Thread:
    """Starts the heartbeat background thread. No-op in DRY_RUN mode."""
    if DRY_RUN:
        logger.info("DRY_RUN: heartbeat thread not started.")
        return None
    t = threading.Thread(target=_heartbeat_loop, daemon=True, name="heartbeat")
    t.start()
    return t


def stop_heartbeat() -> None:
    _heartbeat_stop.set()


MIN_PRICE_FLOOR   = 0.05   # Fix 4: Skip markets priced below this

# Fix 3: Position tracking - set of token_ids already traded today
_traded_tokens: set = set()
_traded_tokens_date: str = ""


def _reset_position_tracker() -> None:
    """Clears the traded token set at midnight (new trading day)."""
    global _traded_tokens, _traded_tokens_date
    today = datetime.now().strftime("%Y-%m-%d")
    if _traded_tokens_date != today:
        _traded_tokens = set()
        _traded_tokens_date = today
        logger.info(f"Position tracker reset for new day: {today}")


def run_cycle() -> None:
    """
    One full scan cycle:
    1. Fetch all active weather markets
    2. For each market: parse metadata, get forecast, calculate edge
    3. Collect all qualifying signals
    4. Filter: best-bucket-only per city/date, price floor, position tracking
    5. Place orders for remaining signals
    """
    global _traded_tokens

    cycle_start = datetime.now()
    mode_label  = "DRY RUN" if DRY_RUN else "LIVE"
    logger.info(f"=== Scan cycle started [{mode_label}] ===")

    _reset_position_tracker()

    # One authenticated CLOB client for the entire cycle.
    # Avoids a credential round-trip (create_or_derive_api_creds) on every
    # price fetch. The heartbeat thread owns its own separate client so
    # there is no shared mutable state between threads.
    try:
        clob_client = get_clob_client()
    except Exception as e:
        logger.error(f"Failed to create CLOB client for cycle: {e}")
        return

    # Forecast cache: keyed by city, populated on first lookup per cycle.
    # Prevents duplicate Open-Meteo calls when multiple markets share a city.
    forecast_cache: dict = {}

    # Track daily loss limit
    trades_placed = 0
    total_spent   = 0.0
    MAX_DAILY_SPEND = BANKROLL * 0.25  # Never spend more than 25% of bankroll per cycle

    try:
        markets = get_weather_markets()
        logger.info(f"Scanning {len(markets)} weather markets")
    except Exception as e:
        logger.error(f"Failed to fetch markets: {e}")
        return

    # Phase 1: Collect all qualifying signals
    signals = []

    for market in markets:
        slug = market.get("slug", "unknown")

        # Parse city/date/bucket from question
        meta = parse_market_metadata(market)
        if meta is None:
            logger.debug(f"Skipping unparseable market: {slug}")
            log_scan(slug, "?", "?", 0.0, 0.0, 0.0, "SKIP", "unparseable_metadata")
            continue

        city         = meta["city"]
        date_str     = meta["date"]
        bucket_low   = meta["bucket_low"]
        bucket_high  = meta["bucket_high"]
        unit         = meta["unit"]
        question     = meta["question"]
        yes_token_id = meta["yes_token_id"]

        if not yes_token_id:
            logger.debug(f"No YES token ID for {slug}")
            log_scan(slug, city, date_str, 0.0, 0.0, 0.0, "SKIP", "no_yes_token_id")
            continue

        # Fix 3: Skip already-entered markets
        if yes_token_id in _traded_tokens:
            logger.info(f"SKIP (already traded today): {slug} token={yes_token_id[:12]}...")
            log_scan(slug, city, date_str, 0.0, 0.0, 0.0, "SKIP", "already_traded_today")
            continue

        # Get weather forecast for this city/date.
        # Use cache to avoid re-fetching for each market that shares a city.
        if city not in forecast_cache:
            try:
                forecast_cache[city] = get_forecast(city, days=4)
                logger.debug(f"Forecast cached for {city}")
            except ValueError as e:
                logger.debug(f"No forecast for city {city}: {e}")
                forecast_cache[city] = None  # Mark as failed so we don't retry this cycle
            except Exception as e:
                logger.warning(f"Weather API error for {city}: {e}")
                forecast_cache[city] = None

        forecast_data = forecast_cache[city]
        if forecast_data is None:
            log_scan(slug, city, date_str, 0.0, 0.0, 0.0, "SKIP", "no_forecast_available")
            continue

        if date_str not in forecast_data:
            logger.debug(f"Date {date_str} not in forecast window for {city}")
            log_scan(slug, city, date_str, 0.0, 0.0, 0.0, "SKIP", "date_out_of_forecast_window")
            continue

        forecast_celsius = forecast_data[date_str]
        forecast_in_unit = convert_forecast_to_market_unit(forecast_celsius, unit)

        # Calculate forecast probability for this bucket
        # Pass market date so sigma scales with forecast horizon and unit
        prob = forecast_probability(
            forecast_temp=forecast_in_unit,
            bucket_low=bucket_low,
            bucket_high=bucket_high,
            unit=unit,
            market_date=date_str,
        )

        # Fetch current market midpoint price using the cycle-scoped client.
        # On credential expiry mid-cycle, re-auth once and retry.
        market_price = get_midpoint_price(yes_token_id, client=clob_client)
        if market_price is None:
            # Credential may have expired — attempt one re-auth then retry
            try:
                clob_client = get_clob_client()
                market_price = get_midpoint_price(yes_token_id, client=clob_client)
            except Exception:
                pass
        if market_price is None:
            # Fall back to last trade price
            market_price = get_market_price(yes_token_id, client=clob_client)
        if market_price is None:
            logger.debug(f"Could not fetch price for {slug}")
            log_scan(slug, city, date_str, prob, 0.0, 0.0, "SKIP", "no_price_available")
            continue

        # Fix 4: Price floor filter
        if market_price < MIN_PRICE_FLOOR:
            logger.info(
                f"SKIP (price floor): {slug} | mkt={market_price:.3f} < {MIN_PRICE_FLOOR}"
            )
            log_scan(slug, city, date_str, prob, market_price, 0.0,
                     "SKIP", f"price_below_floor ({market_price:.3f} < {MIN_PRICE_FLOOR})")
            continue

        edge = find_edge(prob, market_price)

        logger.info(
            f"{city} {date_str} | bucket=[{bucket_low},{bucket_high}]{unit} | "
            f"forecast={forecast_in_unit:.1f}{unit} | prob={prob:.1%} | "
            f"mkt={market_price:.1%} | edge={edge:+.1%}"
        )

        # Decision logic
        if not should_trade(edge):
            log_scan(slug, city, date_str, prob, market_price, edge,
                     "PASS", f"edge {edge:.1%} < threshold {ENTRY_THRESHOLD:.1%}")
            continue

        # Collect signal
        size = kelly_position_size(BANKROLL, edge, prob, market_price)
        signals.append({
            "slug": slug,
            "city": city,
            "date_str": date_str,
            "bucket_low": bucket_low,
            "bucket_high": bucket_high,
            "unit": unit,
            "question": question,
            "yes_token_id": yes_token_id,
            "forecast_celsius": forecast_celsius,
            "forecast_in_unit": forecast_in_unit,
            "prob": prob,
            "market_price": market_price,
            "edge": edge,
            "size": size,
        })

    # Phase 2: Fix 2 - Best-bucket-only per city/date
    # Group signals by (city, date), keep only the one with highest edge
    best_signals = {}
    for sig in signals:
        key = (sig["city"], sig["date_str"])
        if key not in best_signals or sig["edge"] > best_signals[key]["edge"]:
            best_signals[key] = sig

    filtered = list(best_signals.values())
    if len(signals) != len(filtered):
        logger.info(
            f"Best-bucket filter: {len(signals)} signals -> {len(filtered)} "
            f"(dropped {len(signals) - len(filtered)} correlated bets)"
        )

    # Log dropped signals
    kept_tokens = {s["yes_token_id"] for s in filtered}
    for sig in signals:
        if sig["yes_token_id"] not in kept_tokens:
            log_scan(sig["slug"], sig["city"], sig["date_str"], sig["prob"],
                     sig["market_price"], sig["edge"], "SKIP",
                     "correlated_bucket (not best edge for city/date)")

    # Phase 3: Execute orders for remaining signals
    for sig in filtered:
        # Check daily spend guard
        if total_spent + sig["size"] > MAX_DAILY_SPEND:
            logger.warning(
                f"Daily spend limit reached (${total_spent:.2f} + ${sig['size']:.2f} "
                f"> ${MAX_DAILY_SPEND:.2f}). Stopping this cycle."
            )
            log_scan(sig["slug"], sig["city"], sig["date_str"], sig["prob"],
                     sig["market_price"], sig["edge"], "SKIP", "daily_spend_limit")
            break

        # Place the order
        logger.info(
            f"EDGE FOUND: {sig['slug']} | edge={sig['edge']:.1%} | "
            f"size=${sig['size']:.2f} | price={sig['market_price']:.3f}"
        )
        order_response = place_buy_order(
            token_id=sig["yes_token_id"],
            price=sig["market_price"],
            size_usdc=sig["size"],
        )

        log_trade(
            market_slug=sig["slug"],
            city=sig["city"],
            date=sig["date_str"],
            forecast_temp_c=sig["forecast_celsius"],
            forecast_temp_market_unit=sig["forecast_in_unit"],
            market_unit=sig["unit"],
            bucket_low=sig["bucket_low"],
            bucket_high=sig["bucket_high"],
            forecast_prob=sig["prob"],
            market_price=sig["market_price"],
            edge=sig["edge"],
            size_usdc=sig["size"],
            dry_run=DRY_RUN,
            order_response=order_response,
            question=sig["question"],
        )

        log_scan(sig["slug"], sig["city"], sig["date_str"], sig["prob"],
                 sig["market_price"], sig["edge"],
                 "TRADE", f"size=${sig['size']:.2f} order={order_response.get('id','?')}")

        # Fix 3: Mark token as traded
        _traded_tokens.add(sig["yes_token_id"])

        trades_placed += 1
        total_spent   += sig["size"]

    elapsed = (datetime.now() - cycle_start).total_seconds()
    logger.info(
        f"=== Scan cycle complete: {trades_placed} trade(s), "
        f"${total_spent:.2f} deployed, {elapsed:.1f}s elapsed ==="
    )


def main() -> None:
    logger.info("=" * 60)
    logger.info(f"Polymarket Weather Bot starting")
    logger.info(f"Mode: {'DRY RUN (paper trading)' if DRY_RUN else '*** LIVE TRADING ***'}")
    logger.info(f"Bankroll: ${BANKROLL:.2f} USDC")
    logger.info(f"Scan interval: every {SCAN_INTERVAL} minutes")
    logger.info(f"Entry threshold: edge > {ENTRY_THRESHOLD:.0%}")
    logger.info("=" * 60)

    # Start heartbeat thread (no-op in DRY_RUN)
    start_heartbeat()

    # Run one cycle immediately on start
    run_cycle()

    # Schedule recurring cycles
    schedule.every(SCAN_INTERVAL).minutes.do(run_cycle)

    logger.info(f"Scheduler running. Next scan in {SCAN_INTERVAL} minutes.")
    logger.info("Press Ctrl+C to stop. In screen session: Ctrl+A then D to detach.")

    try:
        while True:
            schedule.run_pending()
            time.sleep(30)
    except KeyboardInterrupt:
        logger.info("Bot stopped by user.")
    except Exception as e:
        logger.error(f"Unexpected error in main loop: {e}", exc_info=True)
    finally:
        stop_heartbeat()
        logger.info("Shutdown complete.")


if __name__ == "__main__":
    main()
