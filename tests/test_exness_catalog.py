from datetime import datetime, timedelta, timezone
import json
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
        '<h2>Margin requirements</h2><p>DIS: special margin requirements</p>'
        '<p>GOOG and AXP have different hours.</p><h2>Stocks by industry</h2>'
        '<p><strong>Technology</strong></p><ul>'
        + "".join(f"<li><strong>{symbol}:</strong> Company {symbol}</li>" for symbol in symbols[:-2])
        + '</ul><h3>Finance</h3><p>ANT: Anthropic<br>BRK.B: Berkshire Hathaway</p>'
        '<h2>Trading hours</h2><p>EA: margin notes</p>'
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
    assert "Mozilla" in session.get.call_args.kwargs["headers"]["User-Agent"]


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


def test_relay_cli_writes_catalogue(tmp_path, monkeypatch, article):
    session = Mock()
    session.get.return_value.json.return_value = {"article": article}
    result = catalog.fetch_exness_stocks(session)
    monkeypatch.setattr(fetch_exness_stocks, "fetch_exness_stocks", lambda: result)
    out = tmp_path / "exness_stocks.json"
    assert fetch_exness_stocks.main(["--out", str(out)]) == 0
    assert json.loads(out.read_text()) == result
