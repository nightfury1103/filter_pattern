"""Fetch and validate the Exness stock CFD catalogue."""
from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup

ARTICLE_ID = 17854435814428
BASE_URL = "https://get.exness.help/api/v2/help_center"
HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"}
SYMBOL = re.compile(r"^[A-Z]{1,5}(\.[A-Z])?$")
INDUSTRIES = {
    "consumer discretionary", "consumer staples", "energy", "finance",
    "financials", "healthcare", "health care", "industrial", "industrials",
    "real estate", "technology", "telecommunications", "communication services",
    "materials", "utilities", "basic materials",
}
NON_INDUSTRY_HEADER = re.compile(
    r"\b(?:contract specifications|margin requirements|trading conditions|trading hours|"
    r"trading sessions|faqs?|frequently asked questions|notes|additional information)\b",
    re.IGNORECASE,
)
STOCK_ENTRY = re.compile(r"([A-Z0-9.\-]+)\s*:\s*(.+)")
LOGGER = logging.getLogger(__name__)


def _validate(stocks: list[dict]) -> None:
    symbols = set()
    for stock in stocks:
        symbol = stock["symbol"]
        if not SYMBOL.fullmatch(symbol) or not stock["name"].strip() or not stock["industry"].strip():
            raise ValueError(f"Invalid Exness stock entry: {stock!r}")
        symbols.add(symbol)
    if len(symbols) < 40 or len(symbols) != len(stocks):
        raise ValueError("Invalid Exness stock list size or duplicate symbols")


def _stock_entry(text: str, industry: str) -> dict | None:
    match = STOCK_ENTRY.fullmatch(" ".join(text.split()))
    if match:
        return {"symbol": match[1], "name": match[2], "industry": industry}
    return None


def parse_exness_stocks(body: str) -> list[dict]:
    soup = BeautifulSoup(body, "html.parser")
    active = False
    industry = ""
    section_level = None
    stocks = []
    for icon in soup.select(".accordion-header .icon"):
        icon.decompose()
    for br in soup.find_all("br"):
        br.replace_with("\n")

    block_tags = ["h1", "h2", "h3", "h4", "h5", "h6", "p", "li", "div", "td"]
    for block in soup.find_all(block_tags):
        if "accordion-header" in block.get("class", []):
            # Each panel has its own industry. Read only its stock list so
            # subsequent prose and non-industry panels cannot inherit it.
            industry = ""
            heading = " ".join(block.get_text(" ", strip=True).split()).rstrip(" +:")
            if not active or not heading or NON_INDUSTRY_HEADER.search(heading):
                continue
            content = block.find_next_sibling()
            if content is None or "accordion-content" not in content.get("class", []):
                continue
            for item in content.find_all("li"):
                if not item.find("li") and (stock := _stock_entry(item.get_text(" ", strip=True), heading)):
                    stocks.append(stock)
            continue
        if (
            block.find_parent(class_="accordion-header")
            or "accordion-content" in block.get("class", [])
            or block.find_parent(class_="accordion-content")
        ):
            continue

        # Also support articles with plain headings and lists.
        text = "".join(part for part in block.strings if part.find_parent(block_tags) is block)
        for line in text.splitlines():
            line = " ".join(line.split())
            heading = line.rstrip(" +:")
            if heading.casefold() == "stocks by industry":
                active = True
                section_level = int(block.name[1]) if block.name.startswith("h") else None
                continue
            if not active or not line:
                continue
            if heading.casefold() in INDUSTRIES:
                industry = heading
                continue
            if block.name.startswith("h"):
                level = int(block.name[1])
                if section_level is not None and level > section_level and not NON_INDUSTRY_HEADER.search(heading):
                    industry = heading
                else:
                    active = False
                    industry = ""
                continue
            if block.name == "p" and block.find(["strong", "b"]) and heading == block.get_text(strip=True) and ":" not in line:
                industry = ""
                continue
            if industry and (stock := _stock_entry(line, industry)):
                stocks.append(stock)
    _validate(stocks)
    return stocks


def fetch_exness_stocks(session=None) -> dict:
    client = session if session is not None else requests

    def get(url, **kwargs):
        response = client.get(url, headers=HEADERS, timeout=10, **kwargs)
        response.raise_for_status()
        return response.json()

    for attempt in range(3):
        try:
            try:
                article = get(f"{BASE_URL}/en-us/articles/{ARTICLE_ID}.json")["article"]
                if article["title"] != "Stocks":
                    raise ValueError("Exness Stocks article changed")
            except (requests.HTTPError, KeyError, ValueError) as exc:
                if isinstance(exc, requests.HTTPError) and exc.response is not None and exc.response.status_code not in {404, 410}:
                    raise
                results = get(f"{BASE_URL}/articles/search.json", params={"query": "Stocks"})["results"]
                match = next(row for row in results if row["title"] == "Stocks")
                article = get(f"{BASE_URL}/en-us/articles/{match['id']}.json")["article"]
                article.setdefault("id", match["id"])
            stocks = parse_exness_stocks(article["body"])
            datetime.fromisoformat(article["updated_at"])
            return {
                "source": "live",
                "article_id": article.get("id", ARTICLE_ID),
                "article_updated_at": article["updated_at"],
                "fetched_at": datetime.now(timezone.utc).isoformat(),
                "stocks": stocks,
            }
        except Exception:
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)
    raise RuntimeError("Exness fetch attempts exhausted")


def load_exness_stocks(cache_path: str | Path | None = None, session=None) -> dict:
    """Use a live catalogue, a fresh relay snapshot, or the bundled fallback."""
    try:
        return fetch_exness_stocks(session=session)
    except Exception as exc:
        LOGGER.warning("Exness stock catalogue live fetch failed: %s", exc)
    try:
        path = Path(cache_path or os.environ.get("EXNESS_STOCKS_CACHE") or "data/exness_stocks.json")
        cached = json.loads(path.read_text(encoding="utf-8"))
        _validate(cached["stocks"])
        datetime.fromisoformat(cached["article_updated_at"])
        fetched = datetime.fromisoformat(cached["fetched_at"])
        if not timedelta(0) <= datetime.now(timezone.utc) - fetched < timedelta(days=14):
            raise ValueError("Exness stock catalogue cache is stale or future-dated")
        return {**cached, "source": "relay"}
    except Exception as exc:
        LOGGER.warning("Exness stock catalogue cache unavailable: %s", exc)
    from .exness import EXNESS_US_STOCKS

    return {
        "source": "fallback",
        "article_id": None,
        "article_updated_at": None,
        "fetched_at": None,
        "stocks": [{"symbol": symbol, "name": "", "industry": ""} for symbol in sorted(EXNESS_US_STOCKS)],
    }


def catalog_symbols(catalog: dict) -> set[str]:
    return {stock["symbol"] for stock in catalog["stocks"]}


def catalog_diagnostics(catalog: dict, skipped: list[str]) -> dict:
    from .exness import EXNESS_US_STOCKS

    symbols = catalog_symbols(catalog)
    return {
        **{key: catalog.get(key) for key in ("source", "article_id", "fetched_at", "article_updated_at")},
        "count": len(symbols),
        "symbols": sorted(symbols),
        "added": sorted(symbols - EXNESS_US_STOCKS),
        "removed": sorted(EXNESS_US_STOCKS - symbols),
        "skipped_missing_data": sorted(set(skipped)),
    }
