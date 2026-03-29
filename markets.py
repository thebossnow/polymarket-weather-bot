"""
markets.py - Polymarket global CLOB/Gamma API market discovery and parsing.
Uses Gamma API (no auth) for market metadata and
py-clob-client for authenticated price fetching.
"""

import os
import re
import logging
from datetime import datetime
from dotenv import load_dotenv
from py_clob_client.client import ClobClient

load_dotenv()
logger = logging.getLogger(__name__)

# API endpoints
GAMMA_URL  = "https://gamma-api.polymarket.com/markets"
CLOB_HOST  = "https://clob.polymarket.com"
CHAIN_ID   = 137  # Polygon Mainnet

# Keywords to identify weather/temperature markets
# Based on confirmed Polymarket question format:
# "Will the high temperature in [City] be [X]°F or higher on [date]?"
WEATHER_KEYWORDS = [
    "°f", "°c", "degrees f", "degrees c",
    "temperature", "high temperature",
    "central park", "high temp",
]

# City aliases for matching market questions
# Expanded to match Polymarket's confirmed phrasing patterns
CITY_ALIASES = {
    "new york":         "NYC",
    "new york's":       "NYC",
    "nyc":              "NYC",
    "new york city":    "NYC",
    "central park":     "NYC",
    "chicago":          "Chicago",
    "los angeles":      "LA",
    "miami":            "Miami",
    "denver":           "Denver",
    "london":           "London",
    "washington":       "DC",
    "washington dc":    "DC",
}


def get_client() -> ClobClient:
    """Creates and returns an authenticated CLOB client."""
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
        signature_type=1,   # Proxy wallet mode - required for Magic.link accounts
        funder=funder,
    )
    client.set_api_creds(client.create_or_derive_api_creds())
    return client


def get_weather_markets() -> list:
    """
    Fetches active, unresolved weather markets from the Gamma API.
    Paginates through ALL active markets and filters by temperature keywords.
    Returns a list of market dicts.

    Note: Polymarket weather markets use the "Science" category and contain
    keywords like "°F", "°C", or "high temperature" in the question.
    The 'tag' parameter does not exist - we must scan and keyword-filter.
    """
    import requests

    all_markets = []
    offset = 0
    page_size = 100

    while True:
        params = {
            "active":  "true",
            "closed":  "false",   # Only future/unresolved markets
            "limit":   page_size,
            "offset":  offset,
        }
        try:
            response = requests.get(GAMMA_URL, params=params, timeout=15)
            response.raise_for_status()
            batch = response.json()
        except Exception as e:
            logger.error(f"Failed to fetch markets (offset={offset}): {e}")
            break

        if not batch:
            break

        for m in batch:
            question = m.get("question", "").lower()
            if any(kw in question for kw in WEATHER_KEYWORDS):
                all_markets.append(m)

        if len(batch) < page_size:
            break  # Last page
        offset += page_size

    logger.info(f"Found {len(all_markets)} weather markets (scanned {offset + len(batch)} total)")
    return all_markets


def _parse_json_field(value) -> list:
    """
    Safely parses a field that may be a JSON string or already a list.
    Polymarket Gamma API returns clobTokenIds and outcomes as JSON strings.
    Example: '["123", "456"]' -> ["123", "456"]
    """
    import json
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (json.JSONDecodeError, ValueError):
            return []
    return []


def get_yes_token_id(market: dict) -> str | None:
    """
    Returns the tokenId for the YES outcome of a binary market.
    clobTokenIds[0] = YES token, clobTokenIds[1] = NO token (Polymarket convention).
    Confirmed from live market data: outcomes=["Yes","No"], clobTokenIds=[yes_id, no_id]
    """
    token_ids = _parse_json_field(market.get("clobTokenIds", []))
    outcomes  = _parse_json_field(market.get("outcomes", []))

    # Match by outcome label first
    for i, outcome in enumerate(outcomes):
        if outcome.upper() in ("YES", "TRUE") and i < len(token_ids):
            return str(token_ids[i])

    # Fall back to first token (YES by convention)
    if token_ids:
        return str(token_ids[0])
    return None


def parse_market_metadata(market: dict) -> dict | None:
    """
    Attempts to extract city, date, and temperature bucket from a market question.
    Returns a metadata dict or None if unparseable.
    """
    question = market.get("question", "")
    condition_id = market.get("conditionId", "")

    # Identify city
    city_key = None
    q_lower = question.lower()
    for alias, key in CITY_ALIASES.items():
        if alias in q_lower:
            city_key = key
            break

    if not city_key:
        logger.debug(f"Could not identify city in: {question}")
        return None

    date_str = _extract_date(question)
    if not date_str:
        logger.debug(f"Could not extract date from: {question}")
        return None

    bounds = _extract_temp_bounds(question)
    if not bounds:
        logger.debug(f"Could not extract temp bounds from: {question}")
        return None

    yes_token_id = get_yes_token_id(market)

    return {
        "city":          city_key,
        "date":          date_str,
        "bucket_low":    bounds["low"],
        "bucket_high":   bounds["high"],
        "unit":          bounds["unit"],
        "question":      question,
        "condition_id":  condition_id,
        "yes_token_id":  yes_token_id,
    }


def get_market_price(token_id: str, client: ClobClient = None) -> float | None:
    """
    Fetches the last trade price for a given token ID via the CLOB API.
    Returns float (0.01-0.99) or None on failure.

    Pass a pre-created client (from get_client()) to reuse credentials
    across multiple calls in the same cycle. If None, a new client is
    created internally (backward-compatible, but slower).
    """
    try:
        if client is None:
            client = get_client()
        result = client.get_last_trade_price(token_id)
        if result and "price" in result:
            return float(result["price"])
        return None
    except Exception as e:
        logger.warning(f"Could not fetch price for token {token_id}: {e}")
        return None


def get_midpoint_price(token_id: str, client: ClobClient = None) -> float | None:
    """
    Fetches the midpoint (bid+ask)/2 for a token from the order book.
    More reliable than last trade price in thin markets.
    get_order_book() returns an OrderBookSummary object, not a dict.

    Pass a pre-created client (from get_client()) to reuse credentials
    across multiple calls in the same cycle. If None, a new client is
    created internally (backward-compatible, but slower).
    """
    try:
        if client is None:
            client = get_client()
        book = client.get_order_book(token_id)
        # OrderBookSummary has .bids and .asks as list[OrderSummary]
        # each OrderSummary has .price (str) and .size (str)
        bids = book.bids or []
        asks = book.asks or []
        if bids and asks:
            best_bid = float(bids[0].price)
            best_ask = float(asks[0].price)
            return (best_bid + best_ask) / 2.0
        elif asks:
            return float(asks[0].price)
        elif bids:
            return float(bids[0].price)
        return None
    except Exception as e:
        logger.warning(f"Could not fetch order book for {token_id}: {e}")
        return None


# -----------------------------------------------------------------------
# Date and temperature parsing helpers
# -----------------------------------------------------------------------

def _extract_date(text: str) -> str | None:
    current_year = datetime.now().year

    # ISO format
    m = re.search(r'\b(\d{4}-\d{2}-\d{2})\b', text)
    if m:
        return m.group(1)

    month_map = {
        "jan": 1, "january": 1, "feb": 2, "february": 2,
        "mar": 3, "march": 3, "apr": 4, "april": 4, "may": 5,
        "jun": 6, "june": 6, "jul": 7, "july": 7, "aug": 8, "august": 8,
        "sep": 9, "september": 9, "oct": 10, "october": 10,
        "nov": 11, "november": 11, "dec": 12, "december": 12,
    }

    m = re.search(
        r'\b(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|'
        r'jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|'
        r'nov(?:ember)?|dec(?:ember)?)\s+(\d{1,2})(?:[,\s]+(\d{4}))?\b',
        text.lower()
    )
    if m:
        month_str = m.group(1)
        day       = int(m.group(2))
        year      = int(m.group(3)) if m.group(3) else current_year
        month_num = month_map.get(month_str[:3])
        if month_num:
            try:
                return datetime(year, month_num, day).strftime("%Y-%m-%d")
            except ValueError:
                pass

    return None


def _normalize_dashes(text: str) -> str:
    """
    Replaces all Unicode dash variants with ASCII hyphen-minus (U+002D).
    Polymarket API uses en-dash (U+2013) in range questions like "52-53°F"
    which breaks regex patterns that only match ASCII hyphen.
    """
    dash_chars = [
        '\u2013',  # en-dash (confirmed in Polymarket data)
        '\u2014',  # em-dash
        '\u2012',  # figure dash
        '\u2010',  # hyphen (Unicode)
        '\u2011',  # non-breaking hyphen
        '\u2212',  # minus sign
    ]
    for d in dash_chars:
        text = text.replace(d, '-')
    return text


def _extract_temp_bounds(text: str) -> dict | None:
    t = _normalize_dashes(text.lower())

    if "\u00b0f" in t or "fahrenheit" in t or "degrees f" in t:
        unit = "F"
    elif "\u00b0c" in t or "celsius" in t or "degrees c" in t:
        unit = "C"
    else:
        unit = "F"  # Default for US markets

    # Confirmed Polymarket format: "be 60°F or higher" / "60°F or above" -> low=60, high=None
    m = re.search(r'(?:be\s+)?(-?\d+(?:\.\d+)?)\s*°?[fc]?\s+or\s+(?:higher|above)', t)
    if m:
        return {"low": float(m.group(1)), "high": None, "unit": unit}

    # "be 60°F or lower" / "60°F or below" -> low=None, high=60
    m = re.search(r'(?:be\s+)?(-?\d+(?:\.\d+)?)\s*°?[fc]?\s+or\s+(?:lower|below)', t)
    if m:
        return {"low": None, "high": float(m.group(1)), "unit": unit}

    # Range: "between X°F and Y°F" or "between X and Y" (units optional between numbers)
    m = re.search(r'between\s+(\d+(?:\.\d+)?)(?:\s*°?[fc])?\s+and\s+(\d+(?:\.\d+)?)', t)
    if m:
        return {"low": float(m.group(1)), "high": float(m.group(2)), "unit": unit}

    # Range: "X-Y°F" (e.g. "88-89°f" in slug/question) — must come before standalone pattern
    # Now handles all dash types (normalized above) and optional spaces around dash
    m = re.search(r'(?:^|(?<=\s)|(?<=\())(\d+(?:\.\d+)?)\s*-\s*(\d+(?:\.\d+)?)\s*°?[fc]', t)
    if m:
        return {"low": float(m.group(1)), "high": float(m.group(2)), "unit": unit}

    # Above/exceed/at least/over X
    m = re.search(r'(?:above|exceed|exceeds|at least|over|higher than)\s+(-?\d+(?:\.\d+)?)', t)
    if m:
        return {"low": float(m.group(1)), "high": None, "unit": unit}

    # Below/under/at most/less than X
    m = re.search(r'(?:below|under|at most|less than|lower than)\s+(-?\d+(?:\.\d+)?)', t)
    if m:
        return {"low": None, "high": float(m.group(1)), "unit": unit}

    # Exact degree: "be X°C" or "be X°F" (Polymarket London format)
    # "Will the highest temperature in London be 12°C?" means bucket [12, 13)
    m = re.search(r'(?:be\s+)(\d+(?:\.\d+)?)\s*°[fc]', t)
    if m:
        val = float(m.group(1))
        return {"low": val, "high": val + 1.0, "unit": unit}

    # Standalone "X°F" fallback — anchor left side so we don't grab the second
    # half of "88-89°f". This is the last resort.
    m = re.search(r'(?<!\d)(-?\d+(?:\.\d+)?)\s*°[fc]', t)
    if m:
        return {"low": float(m.group(1)), "high": None, "unit": unit}

    return None


if __name__ == "__main__":
    print("Fetching weather markets from Polymarket Gamma API...")
    try:
        markets = get_weather_markets()
        print(f"\nFound {len(markets)} weather markets:\n")
        for m in markets[:10]:
            meta = parse_market_metadata(m)
            print(f"  conditionId: {m.get('conditionId')}")
            print(f"  Question:    {m.get('question')}")
            print(f"  Parsed:      {meta}")
            print()
    except Exception as e:
        print(f"ERROR: {e}")
