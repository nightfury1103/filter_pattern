from __future__ import annotations

import json
import logging
import math
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import requests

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
# Keep the D1 request settings aligned with the standalone RRG dashboard.
_DEFAULT_AUTH = "89768844867688448576149"
_REQUEST_DAYS = 60
_URL = "https://stockcharts.com/d-rrg/rrg"
_FRESH_AGE = timedelta(hours=6)
_MAX_RELAY_AGE = timedelta(days=3)
_logger = logging.getLogger(__name__)


def fetch_stockcharts_snapshot() -> dict:
    """Collect raw responses for the relay using only requests and the standard library."""
    symbols, errors = {}, {}
    with requests.Session() as session:
        for _, _, symbol in _REPRESENTATIVES:
            payload, _, diagnostic = _fetch_stockcharts(session, symbol)
            if diagnostic["ok"]:
                symbols[symbol] = payload
            else:
                errors[symbol] = diagnostic["error"]
    return {
        "schema": 1,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "source": "stockcharts.com",
        "symbols": symbols,
        "errors": errors,
    }


def fetch_stockcharts_overview(
    relay_path: str | Path | None = None,
) -> tuple[list[dict], list[dict], dict]:
    """Fetch D1 representatives, filling gaps with usable relay trails."""
    from .rrg_dashboard import _market_representative_display_symbol, _rrg_json, _selection_from_points

    relay_symbols, relay_status = _load_relay(relay_path)
    rows, diagnostics = [], []
    with requests.Session() as session:
        for market, symbol, stockcharts_symbol in _REPRESENTATIVES:
            points, request = _fetch_trail(session, stockcharts_symbol)
            diagnostics.append(request)
            if not points and stockcharts_symbol in relay_symbols:
                try:
                    points = _points_from_payload(relay_symbols[stockcharts_symbol], stockcharts_symbol)
                except ValueError:
                    pass
                else:
                    relay_status["symbols_used"].append(stockcharts_symbol)
            selection = _selection_from_points(symbol, market, _BENCHMARK, points)
            rows.append({
                "symbol": symbol,
                "display_symbol": _market_representative_display_symbol(market, symbol),
                "market": market,
                "timeframe": "D1",
                "setup": "market",
                "rrg": _rrg_json(selection) if selection else {},
            })
    return rows, diagnostics, relay_status


def _load_relay(path: str | Path | None) -> tuple[dict, dict]:
    status = {"fetched_at": None, "age_seconds": None, "symbols_used": [], "stale": False}
    if path is None:
        return {}, status
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        if (
            not isinstance(payload, dict)
            or type(payload.get("schema")) is not int
            or payload["schema"] != 1
            or payload.get("source") != "stockcharts.com"
            or not isinstance(payload.get("symbols"), dict)
            or not isinstance(payload.get("errors"), dict)
        ):
            return {}, status
        fetched_at = datetime.fromisoformat(payload["fetched_at"])
        if fetched_at.tzinfo is None:
            return {}, status
        fetched_at = fetched_at.astimezone(timezone.utc)
    except (OSError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        return {}, status

    age = datetime.now(timezone.utc) - fetched_at
    status.update(fetched_at=fetched_at.isoformat(), age_seconds=age.total_seconds())
    if timedelta(0) <= age < _MAX_RELAY_AGE:
        status["stale"] = age > _FRESH_AGE
        return payload["symbols"], status
    return {}, status


def _fetch_trail(session: requests.Session, symbol: str) -> tuple[list[dict], dict]:
    _, points, diagnostic = _fetch_stockcharts(session, symbol)
    return points, diagnostic


def _fetch_stockcharts(session: requests.Session, symbol: str) -> tuple[dict, list[dict], dict]:
    payload, trails, diagnostic = _fetch_stockcharts_batch(session, [symbol], _BENCHMARK)
    return payload, trails.get(symbol, []), diagnostic


def _fetch_stockcharts_batch(
    session: requests.Session, symbols: list[str], benchmark: str,
) -> tuple[dict, dict[str, list[dict]], dict]:
    symbol = ",".join(symbols)
    auth = os.getenv("STOCKCHARTS_RRG_AUTH", _DEFAULT_AUTH)
    params = {
        "cmd": "getrrgdata2",
        "auth": auth,
        "f": "json",
        "s": symbol,
        "b": benchmark,
        "d": str(_REQUEST_DAYS),
        "p": "d",
        "_": str(int(time.time())),
    }
    url = _URL + "?" + urlencode(params)
    for attempt in range(1, 4):
        response = None
        error = None
        try:
            response = session.get(url, headers=_HEADERS, timeout=10)
            if not 200 <= response.status_code < 300:
                error = f"HTTP {response.status_code}"
            else:
                try:
                    payload = response.json()
                except ValueError:
                    raise ValueError("invalid JSON") from None
                trails = {}
                for member in symbols:
                    try:
                        trails[member] = _points_from_payload(payload, member)
                    except ValueError:
                        if len(symbols) == 1:
                            raise
                if not trails:
                    raise ValueError("no usable trails")
        except ValueError as exc:
            error = str(exc)
        except requests.RequestException as exc:
            error = type(exc).__name__

        status = response.status_code if response is not None else None
        diagnostic = {
            "symbol": symbol, "benchmark": benchmark, "period": "d",
            "http_status": status, "attempts": attempt, "ok": error is None, "error": error,
        }
        if error is None:
            return payload, trails, diagnostic
        excerpt = response.text if response is not None else ""
        excerpt = (excerpt.replace(auth, "[redacted]") if auth else excerpt)[:200]
        diagnostic["body_excerpt"] = excerpt
        _logger.warning(
            "StockCharts %s attempt %d, HTTP status %s: %s. Body: %s",
            symbol, attempt, status, error, excerpt,
        )
        if attempt < 3:
            time.sleep(2 * attempt)
    return {}, {}, diagnostic


def _points_from_payload(payload: object, symbol: str) -> list[dict]:
    if not isinstance(payload, dict) or payload.get("message") != "success":
        raise ValueError("unexpected JSON response")
    if not isinstance(payload.get("rrgdata"), list):
        raise ValueError("malformed trail")
    points = []
    try:
        for row in payload["rrgdata"]:
            point = (row.get("rrgdata") or {}).get(symbol)
            if not point or point.get("jdkratio") is None or point.get("jdkmom") is None:
                continue
            x, y = float(point["jdkratio"]), float(point["jdkmom"])
            if math.isfinite(x) and math.isfinite(y) and x > 0 and y > 0:
                points.append({
                    "x": x, "y": y, "price": point.get("price"),
                    "start": row.get("start"), "end": row.get("end"),
                })
    except (AttributeError, TypeError, ValueError, OverflowError):
        raise ValueError("malformed trail") from None
    if len(points) < 4:
        raise ValueError("no usable trail")
    return points
