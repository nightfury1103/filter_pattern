"""Lightweight StockCharts US stock relay and shared sector mapping."""
from __future__ import annotations

import json
import math
import os
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup

from .exness_catalog import load_exness_stocks
from .rrg_market_overview import _fetch_stockcharts_batch

RRG_TAIL_ROWS = 10
RRG_CHUNK_SIZE = 45

SECTOR_ETFS = {
    "Communication Services": "XLC",
    "Consumer Discretionary": "XLY",
    "Consumer Staples": "XLP",
    "Energy": "XLE",
    "Financials": "XLF",
    "Health Care": "XLV",
    "Industrials": "XLI",
    "Information Technology": "XLK",
    "Materials": "XLB",
    "Real Estate": "XLRE",
    "Utilities": "XLU",
}


def _exness_sector_members(constituents: list[dict], catalog: dict) -> list[dict]:
    """Supplement S&P sector mappings for Exness-listed companies outside the index."""
    sector_by_industry = {sector.lower(): sector for sector in SECTOR_ETFS}
    sector_by_industry.update({
        "finance": "Financials",
        "healthcare": "Health Care",
        "industrial": "Industrials",
        "technology": "Information Technology",
        "telecommunications": "Communication Services",
        "basic materials": "Materials",
    })
    known = {row["Symbol"].replace("-", ".") for row in constituents}
    extra = []
    for stock in catalog["stocks"]:
        sector = sector_by_industry.get(stock.get("industry", "").lower())
        if sector and stock["symbol"] not in known:
            extra.append({"Symbol": stock["symbol"], "GICS Sector": sector})
    return constituents + extra


def _load_sp500_constituents() -> list[dict]:
    response = requests.get(
        "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies",
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=30,
    )
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")
    table = soup.find("table", {"id": "constituents"})
    if table is None:
        raise RuntimeError("Could not find S&P 500 constituents table")
    headers = [th.get_text(" ", strip=True) for th in table.find_all("th")]
    rows = []
    for tr in table.find_all("tr")[1:]:
        cells = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
        if len(cells) == len(headers):
            rows.append(dict(zip(headers, cells)))
    return rows


def _stockcharts_symbol(symbol: str) -> str:
    return symbol.replace(".", "/")


def fetch_us_rrg_snapshot() -> dict:
    catalog = load_exness_stocks()
    try:
        constituents = [
            row for row in _load_sp500_constituents()
            if row.get("Symbol") and row.get("GICS Sector")
        ]
    except Exception:
        constituents = []
    sectors = {
        row["Symbol"].upper().replace("-", ".").replace("/", "."): row["GICS Sector"]
        for row in _exness_sector_members(constituents, catalog)
    }
    symbols = sorted({stock["symbol"] for stock in catalog["stocks"]} | {"SPY"})
    groups = defaultdict(list)
    for symbol in symbols:
        groups[SECTOR_ETFS.get(sectors.get(symbol), "SPY")].append(symbol)

    stocks, errors = {}, {}
    with requests.Session() as session:
        for benchmark, members in groups.items():
            for index in range(0, len(members), RRG_CHUNK_SIZE):
                chunk = members[index:index + RRG_CHUNK_SIZE]
                _, trails, diagnostic = _fetch_stockcharts_batch(
                    session, [_stockcharts_symbol(symbol) for symbol in chunk], benchmark,
                )
                for symbol in chunk:
                    points = trails.get(_stockcharts_symbol(symbol))
                    if points:
                        stocks[symbol] = {
                            "sector": sectors.get(symbol, "US stock"),
                            "benchmark": benchmark,
                            "points": points[-RRG_TAIL_ROWS:],
                        }
                    else:
                        errors[symbol] = diagnostic["error"] or "no usable trail"
                time.sleep(0.08)
    return {
        "schema": 1,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "source": "stockcharts.com",
        "stocks": stocks,
        "errors": errors,
    }


def load_us_rrg_relay() -> tuple[dict, datetime | None]:
    path = os.getenv("STOCKCHARTS_US_RRG_RELAY")
    if not path:
        return {}, None
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        if (
            not isinstance(payload, dict)
            or type(payload.get("schema")) is not int
            or payload["schema"] != 1
            or payload.get("source") != "stockcharts.com"
            or not isinstance(payload.get("stocks"), dict)
            or not isinstance(payload.get("errors"), dict)
        ):
            return {}, None
        fetched_at = datetime.fromisoformat(payload["fetched_at"])
        if fetched_at.tzinfo is None:
            return {}, None
        fetched_at = fetched_at.astimezone(timezone.utc)
        if not timedelta(0) <= datetime.now(timezone.utc) - fetched_at < timedelta(days=3):
            return {}, None
    except (OSError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        return {}, None

    stocks = {}
    for symbol, stock in payload["stocks"].items():
        try:
            sector, benchmark, points = stock["sector"], stock["benchmark"], stock["points"]
            if not all(isinstance(label, str) and label.strip() for label in (sector, benchmark)):
                continue
            if not isinstance(points, list) or len(points) < 4:
                continue
            if not all(
                type(point[axis]) in (int, float)
                and math.isfinite(point[axis]) and point[axis] > 0
                for point in points for axis in ("x", "y")
            ):
                continue
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        stocks[symbol] = stock
    return stocks, fetched_at
