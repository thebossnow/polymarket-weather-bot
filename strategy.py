"""
strategy.py - Edge calculation, probability estimation, and position sizing.
Uses fractional Kelly criterion for conservative position sizing.

Sigma (forecast uncertainty) scales with forecast horizon and adjusts for
temperature unit so that Celsius and Fahrenheit markets are treated
equivalently in probability space.
"""

import logging
from datetime import datetime, date
from weather import celsius_to_fahrenheit, fahrenheit_to_celsius

logger = logging.getLogger(__name__)

# -----------------------------------------------------------------------
# Tunable parameters - adjust based on your paper-trading results
# -----------------------------------------------------------------------
ENTRY_THRESHOLD   = 0.15   # Only trade if forecast edge > 15%
EXIT_THRESHOLD    = 0.05   # Exit/cancel if edge drops below 5%
MAX_POSITION_USDC = 25.0   # Hard cap: max USDC per single trade
MIN_POSITION_USDC = 5.0    # Minimum meaningful trade size
KELLY_FRACTION    = 0.15   # 15% fractional Kelly (conservative)
MIN_HOURS_TO_RES  = 2.0    # Skip markets resolving in < 2 hours

# -----------------------------------------------------------------------
# Dynamic sigma (forecast uncertainty in Fahrenheit)
# Based on NWS/ECMWF verification: 1-day MAE ~2-3F, 3-day ~4-5F.
# Keys are days-ahead (0 = today, 1 = tomorrow, etc.)
# -----------------------------------------------------------------------
SIGMA_BY_HORIZON_F = {
    0: 2.0,    # Same-day: very tight
    1: 2.5,    # Tomorrow: NWS MAE ~2-3F
    2: 3.5,    # 2 days out
    3: 5.0,    # 3 days out (original default)
}
SIGMA_DEFAULT_F = 5.0  # Fallback for 4+ days


def _get_sigma(market_date_str: str, unit: str = "F") -> float:
    """
    Returns the appropriate sigma (std dev) for a market based on:
    1. Forecast horizon (days until market date)
    2. Temperature unit (C markets get sigma scaled by 1/1.8)

    Args:
        market_date_str: ISO date string (YYYY-MM-DD) of the market
        unit: "F" or "C"

    Returns:
        sigma in the market's native unit
    """
    try:
        market_date = datetime.strptime(market_date_str, "%Y-%m-%d").date()
        days_ahead = (market_date - date.today()).days
        days_ahead = max(0, days_ahead)  # Clamp: same-day or past = 0
    except (ValueError, TypeError):
        days_ahead = 2  # Conservative default if date parse fails

    sigma_f = SIGMA_BY_HORIZON_F.get(days_ahead, SIGMA_DEFAULT_F)

    if unit.upper() == "C":
        # Convert Fahrenheit sigma to Celsius: divide by 1.8
        return sigma_f / 1.8

    return sigma_f


def forecast_probability(forecast_temp: float, bucket_low: float | None,
                          bucket_high: float | None, unit: str = "F",
                          model_uncertainty_deg: float = None,
                          market_date: str = None) -> float:
    """
    Estimates the probability that the actual temperature falls within the
    bucket [bucket_low, bucket_high] given a point forecast.

    Uses a simple normal distribution centered on forecast_temp with
    standard deviation determined dynamically by forecast horizon and unit.

    Args:
        forecast_temp:        forecast temperature (in the same unit as bucket)
        bucket_low:           lower bound of bucket (None = -infinity)
        bucket_high:          upper bound of bucket (None = +infinity)
        unit:                 "F" or "C"
        model_uncertainty_deg: override sigma (degrees). If None, computed
                              dynamically from market_date and unit.
        market_date:          ISO date string for dynamic sigma calculation

    Returns:
        probability float in [0.0, 1.0]
    """
    import math

    if model_uncertainty_deg is not None:
        sigma = model_uncertainty_deg
    elif market_date is not None:
        sigma = _get_sigma(market_date, unit)
    else:
        # Fallback: use unit-aware default (assumes ~2 day horizon)
        sigma = 3.5 if unit.upper() == "F" else 3.5 / 1.8

    mu = forecast_temp

    def normal_cdf(x: float) -> float:
        """Standard normal CDF using math.erf."""
        return 0.5 * (1.0 + math.erf((x - mu) / (sigma * math.sqrt(2))))

    low_p  = normal_cdf(bucket_low)  if bucket_low  is not None else 0.0
    high_p = normal_cdf(bucket_high) if bucket_high is not None else 1.0

    prob = high_p - low_p
    # Clamp to valid probability range
    return max(0.001, min(0.999, prob))


def find_edge(forecast_prob: float, market_price: float) -> float:
    """
    Edge = forecast probability minus market-implied probability.
    Positive edge means market is underpricing our forecast outcome.
    """
    return forecast_prob - market_price


def should_trade(edge: float) -> bool:
    """Returns True if edge exceeds the entry threshold."""
    return edge >= ENTRY_THRESHOLD


def should_exit(edge: float) -> bool:
    """Returns True if edge has dropped below the exit threshold."""
    return edge < EXIT_THRESHOLD


def kelly_position_size(bankroll: float, edge: float, win_prob: float,
                        market_price: float = 0.5) -> float:
    """
    Calculates position size using fractional Kelly criterion.

    Kelly fraction = (b*p - q) / b
      where b = (1/market_price - 1)  <- payout odds from market price
            p = win_prob              <- our forecast probability
            q = 1 - win_prob

    market_price must be passed for correct odds calculation.
    Using win_prob for b is a common mistake that collapses kelly to ~0.

    Returns USDC amount to spend, clamped to [MIN_POSITION_USDC, MAX_POSITION_USDC].
    Returns 0 if kelly is negative (bet has no edge) or inputs are degenerate.
    """
    if win_prob <= 0.0 or win_prob >= 1.0 or bankroll <= 0.0:
        return 0.0
    if market_price <= 0.0 or market_price >= 1.0:
        return 0.0

    lose_prob = 1.0 - win_prob

    # b = net payout odds: how much you win per dollar risked if correct
    # At market_price=0.50 you risk $0.50 to win $1.00, so b=1.0 (even money)
    b = (1.0 / market_price) - 1.0
    if b <= 0.0:
        return 0.0

    kelly_full = (b * win_prob - lose_prob) / b
    if kelly_full <= 0.0:
        logger.debug(f"Negative Kelly ({kelly_full:.3f}) at prob={win_prob:.3f} price={market_price:.3f}, skipping")
        return 0.0

    position = bankroll * kelly_full * KELLY_FRACTION

    # Clamp to allowed range
    position = max(MIN_POSITION_USDC, min(MAX_POSITION_USDC, position))
    return round(position, 2)


def convert_forecast_to_market_unit(forecast_celsius: float, market_unit: str) -> float:
    """Converts Open-Meteo Celsius forecast to the unit used by the market."""
    if market_unit.upper() == "F":
        return celsius_to_fahrenheit(forecast_celsius)
    return forecast_celsius  # Already Celsius


if __name__ == "__main__":
    # Quick smoke test
    print("Strategy module test")
    print("-" * 40)

    # Example: forecast says 65F, market is bucket "above 60F" priced at 0.40
    forecast_f    = 65.0
    bucket_low_f  = 60.0
    bucket_high_f = None
    market_price  = 0.40

    prob = forecast_probability(forecast_f, bucket_low_f, bucket_high_f, unit="F")
    edge = find_edge(prob, market_price)
    trade = should_trade(edge)
    size  = kelly_position_size(bankroll=200.0, edge=edge, win_prob=prob)

    print(f"Forecast: {forecast_f}F")
    print(f"Bucket: >{bucket_low_f}F")
    print(f"Forecast prob: {prob:.1%}")
    print(f"Market price: {market_price:.1%}")
    print(f"Edge: {edge:.1%}")
    print(f"Should trade: {trade}")
    print(f"Position size: ${size:.2f} USDC")
