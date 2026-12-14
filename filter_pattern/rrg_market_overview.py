from __future__ import annotations

import logging
import math
import os
import time
from urllib.parse import urlencode

import requests

from .rrg_dashboard import (
    DEFAULT_STOCKCHARTS_AUTH,
    RRG_REQUEST_DAYS,
    STOCKCHARTS_RRG_URL,
    _market_representative_display_symbol,
    _rrg_json,
    _selection_from_points,
    _series_from_stockcharts,
)


_REPRESENTATIVES = (
    ("Commodity", "XAUUSD", "$GOLD"),
    ("Commodity ETF", "DBC", "DBC"),
    ("Crypto", "BTCUSDT", "$BTCUSD"),
    ("Crypto", "ETHUSDT", "$ETHUSD"),
    ("Forex", "DXY", "$USD"),
    ("Index", "US500", "$SPX"),
    ("US stock", "SPY", "SPY"),
)
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://stockcharts.com/freecharts/rrg/",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
}
_BENCHMARK = "$ONE"
_logger = logging.getLogger(__name__)


def fetch_stockcharts_overview() -> tuple[list[dict], list[dict]]:
    """Fetch the fixed representatives for the combined D1 report."""
    rows, diagnostics = [], []
    with requests.Session() as session:
        for market, symbol, stockcharts_symbol in _REPRESENTATIVES:
            points, request = _fetch_trail(session, stockcharts_symbol)
            diagnostics.append(request)
            selection = _selection_from_points(symbol, market, _BENCHMARK, points)
            rows.append({
                "symbol": symbol,
                "display_symbol": _market_representative_display_symbol(market, symbol),
                "market": market,
                "timeframe": "D1",
                "setup": "market",
                "rrg": _rrg_json(selection) if selection else {},
            })
    return rows, diagnostics


def _fetch_trail(session: requests.Session, symbol: str) -> tuple[list[dict], dict]:
    auth = os.getenv("STOCKCHARTS_RRG_AUTH", DEFAULT_STOCKCHARTS_AUTH)
    params = {
        "cmd": "getrrgdata2",
        "auth": auth,
        "f": "json",
        "s": symbol,
        "b": _BENCHMARK,
        "d": str(RRG_REQUEST_DAYS),
        "p": "d",
        "_": str(int(time.time())),
    }
    url = STOCKCHARTS_RRG_URL + "?" + urlencode(params)
    for attempt in range(1, 4):
        response = None
        error = None
        try:
            response = session.get(url, headers=_HEADERS, timeout=10)
            if not 200 <= response.status_code < 300:
                error = f"HTTP {response.status_code}"
            else:
                points = _read_trail(response, symbol)
        except ValueError as exc:
            error = str(exc)
        except requests.RequestException as exc:
            error = type(exc).__name__

        status = response.status_code if response is not None else None
        diagnostic = {
            "symbol": symbol, "benchmark": _BENCHMARK, "period": "d",
            "http_status": status, "attempts": attempt, "ok": error is None, "error": error,
        }
        if error is None:
            return points, diagnostic
        excerpt = response.text if response is not None else ""
        excerpt = (excerpt.replace(auth, "[redacted]") if auth else excerpt)[:200]
        diagnostic["body_excerpt"] = excerpt
        _logger.warning(
            "StockCharts %s attempt %d, HTTP status %s: %s. Body: %s",
            symbol, attempt, status, error, excerpt,
        )
        if attempt < 3:
            time.sleep(2 * attempt)
    return [], diagnostic


def _read_trail(response: requests.Response, symbol: str) -> list[dict]:
    try:
        payload = response.json()
    except ValueError:
        raise ValueError("invalid JSON") from None
    if not isinstance(payload, dict) or payload.get("message") != "success":
        raise ValueError("unexpected JSON response")
    if not isinstance(payload.get("rrgdata"), list):
        raise ValueError("malformed trail")
    try:
        points = _series_from_stockcharts(payload, [symbol]).get(symbol, [])
    except (AttributeError, TypeError, ValueError, OverflowError):
        raise ValueError("malformed trail") from None
    points = [
        point for point in points
        if all(math.isfinite(point[axis]) and point[axis] > 0 for axis in ("x", "y"))
    ]
    if len(points) < 4:
        raise ValueError("no usable trail")
    return points
