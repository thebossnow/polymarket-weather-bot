"""
weather.py - Open-Meteo weather forecast fetcher
Fetches GFS/ECMWF ensemble max daily temperature for target cities.
No API key required (non-commercial use, CC BY 4.0).

Includes retry with exponential backoff and a secondary endpoint fallback
to handle transient SSL/rate-limit failures common on VPS IPs.
"""

import logging
import time
import requests
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

# Target cities with coordinates and timezone
CITIES = {
    "NYC":     {"lat": 40.7128, "lon": -74.0060,  "tz": "America/New_York"},
    "Chicago": {"lat": 41.8781, "lon": -87.6298,  "tz": "America/Chicago"},
    "LA":      {"lat": 34.0522, "lon": -118.2437, "tz": "America/Los_Angeles"},
    "Miami":   {"lat": 25.7617, "lon": -80.1918,  "tz": "America/New_York"},
    "Denver":  {"lat": 39.7392, "lon": -104.9903, "tz": "America/Denver"},
    "DC":      {"lat": 38.9072, "lon": -77.0369,  "tz": "America/New_York"},
    "London":  {"lat": 51.5074, "lon": -0.1278,   "tz": "Europe/London"},
}

# Primary and fallback endpoints. The secondary uses a different CDN edge,
# which can work around transient SSL/rate-limit blocks on specific IPs.
OPEN_METEO_URLS = [
    "https://api.open-meteo.com/v1/forecast",
    "https://ensemble-api.open-meteo.com/v1/forecast",
]

# Retry config
MAX_RETRIES    = 3
BACKOFF_BASE_S = 1.0   # 1s, 2s, 4s


def _fetch_with_retry(params: dict) -> dict:
    """
    Attempts to fetch forecast data with retry + exponential backoff.
    Tries each endpoint in OPEN_METEO_URLS before giving up.
    Returns parsed JSON dict on success, raises on total failure.
    """
    last_exc = None

    for url in OPEN_METEO_URLS:
        for attempt in range(MAX_RETRIES):
            try:
                response = requests.get(url, params=params, timeout=10)
                response.raise_for_status()
                return response.json()
            except (requests.exceptions.SSLError,
                    requests.exceptions.ConnectionError,
                    requests.exceptions.Timeout) as e:
                last_exc = e
                wait = BACKOFF_BASE_S * (2 ** attempt)
                logger.debug(
                    f"Weather API attempt {attempt + 1}/{MAX_RETRIES} failed "
                    f"({url}): {type(e).__name__}. Retrying in {wait:.1f}s..."
                )
                time.sleep(wait)
            except requests.exceptions.HTTPError as e:
                # Non-transient HTTP errors (4xx) should not be retried
                if e.response is not None and e.response.status_code < 500:
                    raise
                last_exc = e
                wait = BACKOFF_BASE_S * (2 ** attempt)
                logger.debug(
                    f"Weather API attempt {attempt + 1}/{MAX_RETRIES} "
                    f"server error ({url}): {e}. Retrying in {wait:.1f}s..."
                )
                time.sleep(wait)

        logger.warning(f"All {MAX_RETRIES} retries exhausted for {url}")

    raise requests.exceptions.ConnectionError(
        f"Weather API unreachable after {MAX_RETRIES} retries "
        f"across {len(OPEN_METEO_URLS)} endpoints: {last_exc}"
    )


def get_forecast(city_name: str, days: int = 3) -> dict:
    """
    Returns a dict of {date_str: temp_celsius} for the next `days` days.
    Example: {'2026-03-24': 12.3, '2026-03-25': 9.8, '2026-03-26': 11.1}
    Raises ValueError if city not found. Raises requests.ConnectionError after
    all retries exhausted.
    """
    if city_name not in CITIES:
        raise ValueError(f"Unknown city: {city_name}. Available: {list(CITIES.keys())}")

    city = CITIES[city_name]
    params = {
        "latitude":         city["lat"],
        "longitude":        city["lon"],
        "daily":            "temperature_2m_max",
        "temperature_unit": "celsius",
        "timezone":         city["tz"],
        "forecast_days":    days,
    }

    data = _fetch_with_retry(params)

    dates = data["daily"]["time"]
    temps = data["daily"]["temperature_2m_max"]
    return dict(zip(dates, temps))


def get_forecast_fahrenheit(city_name: str, days: int = 3) -> dict:
    """Same as get_forecast but returns temperatures in Fahrenheit."""
    celsius_data = get_forecast(city_name, days)
    return {date: (temp * 9 / 5) + 32 for date, temp in celsius_data.items()}


def celsius_to_fahrenheit(c: float) -> float:
    return (c * 9 / 5) + 32


def fahrenheit_to_celsius(f: float) -> float:
    return (f - 32) * 5 / 9


if __name__ == "__main__":
    for city in CITIES:
        print(f"\n{city}:")
        try:
            forecast_c = get_forecast(city)
            forecast_f = get_forecast_fahrenheit(city)
            for date in forecast_c:
                print(f"  {date}: {forecast_c[date]:.1f}C / {forecast_f[date]:.1f}F")
        except Exception as e:
            print(f"  ERROR: {e}")
