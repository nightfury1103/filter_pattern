from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests

from filter_pattern import exness_catalog as catalog
from filter_pattern.exness import EXNESS_US_STOCKS
from scripts import fetch_exness_stocks


@pytest.fixture
def article():
    symbols = sorted(EXNESS_US_STOCKS - {"AXP", "DIS", "EA", "FDX", "GOOG"}) + ["ANT", "BRK.B"]
    body = (
        '<div class="accordion"><div class="accordion-item">'
        '<div class="accordion-header"><strong>Margin requirements</strong> <span class="icon">+</span></div>'
        '<div class="accordion-content"><ul><li>DIS: special margin requirements</li></ul></div></div></div>'
        '<p>GOOG and AXP have different hours.</p><h2>  Stocks   BY industry </h2>'
        '<div class="accordion"><div class="accordion-item">'
        '<div class="accordion-header"><strong> Technology </strong> <span class="icon">+</span></div>'
        '<div class="accordion-content"><ul>'
        + "".join(f'<li>{symbol}: <a href="#company">Company {symbol}</a></li>' for symbol in symbols[:-2])
        + '</ul></div></div></div>'
        '<div class="accordion"><div class="accordion-item">'
        '<div class="accordion-header"><strong> Finance </strong> +</div>'
        '<div class="accordion-content"><ul><li>BRK.B: Berkshire Hathaway</li></ul></div></div></div>'
        '<div class="accordion"><div class="accordion-item">'
        '<div class="accordion-header"><strong> Artificial   Intelligence </strong><span class="icon">+</span></div>'
        '<div class="accordion-content"><ul><li>ANT: Anthropic</li></ul></div></div></div>'
        '<p>USD: prose after an industry panel</p>'
        '<div class="accordion"><div class="accordion-item">'
        '<div class="accordion-header"><strong> Trading HOURS for stocks </strong><span class="icon">+</span></div>'
        '<div class="accordion-content"><ul><li>EA: margin notes</li></ul><p>JPY: more notes</p></div></div></div>'
        '<h2>Other sections</h2><div class="accordion"><div class="accordion-item">'
        '<div class="accordion-header">Technology <span class="icon">+</span></div>'
        '<div class="accordion-content"><ul><li>FDX: prose after the section</li></ul></div></div></div>'
    )
    return {"id": catalog.ARTICLE_ID, "title": "Stocks", "updated_at": "2026-12-21T00:00:00Z", "body": body}


def test_parse_article_and_fetch_metadata(article):
    session = Mock()
    session.get.return_value.json.return_value = {"article": article}
    result = catalog.fetch_exness_stocks(session)
    symbols = catalog.catalog_symbols(result)
    assert symbols == EXNESS_US_STOCKS - {"AXP", "DIS", "EA", "FDX", "GOOG"} | {"ANT", "BRK.B"}
    assert result["article_updated_at"] == article["updated_at"]
    assert result["source"] == "live"
    assert {"symbol": "BRK.B", "name": "Berkshire Hathaway", "industry": "Finance"} in result["stocks"]
    assert {"symbol": "ANT", "name": "Anthropic", "industry": "Artificial Intelligence"} in result["stocks"]
    assert "Mozilla" in session.get.call_args.kwargs["headers"]["User-Agent"]


def test_parse_real_article_snapshot():
    snapshot = json.loads((Path(__file__).parent / "fixtures" / "exness_stocks_article.json").read_text(encoding="utf-8"))
    stocks = catalog.parse_exness_stocks(snapshot["article"]["body"])
    symbols = {stock["symbol"] for stock in stocks}
    assert len(symbols) >= 85
    assert {"AMZN", "AAPL", "MSFT", "NVDA", "XOM", "JPM"} <= symbols
    assert symbols.isdisjoint({"USD", "CFD", "HMR", "BMO", "AMC", "JPY", "THB"})


@pytest.mark.parametrize("body", ["<h2>Stocks by industry</h2><h3>Technology</h3><p>AAPL: Apple</p>",
                                 "<h2>Stocks by industry</h2><h3>Technology</h3>" + "<p>INVALID: bad</p>" * 40])
def test_reject_invalid_lists(body):
    with pytest.raises(ValueError):
        catalog.parse_exness_stocks(body)


def test_retry_and_search_for_moved_article(monkeypatch, article):
    session = Mock()
    missing = requests.Response()
    missing.status_code = 404
    missing.url = "https://get.exness.help/"
    error = Mock()
    error.raise_for_status.side_effect = requests.HTTPError(response=missing)
    search = Mock()
    search.json.return_value = {"results": [{"title": "Stocks trading", "id": 1}, {"title": "Stocks", "id": 2}]}
    replacement = Mock()
    replacement.json.return_value = {"article": {**article, "id": 2}}
    session.get.side_effect = [requests.ConnectionError(), error, search, replacement]
    sleep = Mock()
    monkeypatch.setattr(catalog.time, "sleep", sleep)
    assert catalog.fetch_exness_stocks(session)["article_id"] == 2
    assert session.get.call_args_list[2].kwargs["params"] == {"query": "Stocks"}
    sleep.assert_called_once_with(1)


def test_three_attempts(monkeypatch):
    session = Mock()
    session.get.side_effect = requests.ConnectionError()
    sleep = Mock()
    monkeypatch.setattr(catalog.time, "sleep", sleep)
    with pytest.raises(requests.ConnectionError):
        catalog.fetch_exness_stocks(session)
    assert session.get.call_count == 3
    assert [call.args[0] for call in sleep.call_args_list] == [1, 2]


def test_live_relay_and_stale_fallback(tmp_path, monkeypatch, article):
    session = Mock()
    session.get.return_value.json.return_value = {"article": article}
    live = catalog.fetch_exness_stocks(session)
    cache = tmp_path / "exness_stocks.json"
    cache.write_text(json.dumps(live))
    monkeypatch.setenv("EXNESS_STOCKS_CACHE", str(cache))
    fetch = Mock(return_value=live)
    monkeypatch.setattr(catalog, "fetch_exness_stocks", fetch)
    assert catalog.load_exness_stocks() == live
    fetch.side_effect = requests.ConnectionError()
    assert catalog.load_exness_stocks()["source"] == "relay"
    cache.write_text(json.dumps({**live, "fetched_at": (datetime.now(timezone.utc) - timedelta(days=14)).isoformat()}))
    fallback = catalog.load_exness_stocks()
    assert fallback["source"] == "fallback"
    assert catalog.catalog_symbols(fallback) == EXNESS_US_STOCKS
    cache.write_text(json.dumps({**live, "article_updated_at": 123}))
    assert catalog.load_exness_stocks()["source"] == "fallback"
    cache.write_text(json.dumps({**live, "stocks": [{"symbol": "BAD!", "name": "bad", "industry": "Energy"}]}))
    assert catalog.load_exness_stocks()["source"] == "fallback"


@pytest.mark.parametrize("cache_type", ["non-json", "future-dated"])
def test_unusable_cache_falls_back(tmp_path, monkeypatch, article, cache_type):
    session = Mock()
    session.get.return_value.json.return_value = {"article": article}
    valid = catalog.fetch_exness_stocks(session)
    cache = tmp_path / "exness_stocks.json"
    if cache_type == "non-json":
        cache.write_text("not JSON")
    else:
        cache.write_text(json.dumps({
            **valid, "fetched_at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
        }))
    monkeypatch.setattr(catalog, "fetch_exness_stocks", Mock(side_effect=requests.ConnectionError()))
    fallback = catalog.load_exness_stocks(cache)
    assert fallback["source"] == "fallback"
    assert catalog.catalog_symbols(fallback) == EXNESS_US_STOCKS


def test_relay_cli_writes_catalogue(tmp_path, monkeypatch, article):
    session = Mock()
    session.get.return_value.json.return_value = {"article": article}
    result = catalog.fetch_exness_stocks(session)
    monkeypatch.setattr(fetch_exness_stocks, "fetch_exness_stocks", lambda: result)
    out = tmp_path / "exness_stocks.json"
    assert fetch_exness_stocks.main(["--out", str(out)]) == 0
    assert json.loads(out.read_text()) == result
