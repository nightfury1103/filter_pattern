import json
from pathlib import Path
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit

import pytest
from requests import Response

from filter_pattern import cli, rrg_market_overview
from filter_pattern.report import result_payload
from scripts import fetch_stockcharts_rrg


SYMBOLS = {"$GOLD", "DBC", "$BTCUSD", "$ETHUSD", "$USD", "$SPX", "SPY"}
NOW = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)


def raw_trail(symbol, start=101):
    return {
        "message": "success",
        "rrgdata": [
            {"end": "2026-12-14", "rrgdata": {symbol: {"jdkratio": start + i, "jdkmom": 102}}}
            for i in range(4)
        ],
        "extra": {"raw": True},
    }


@pytest.fixture
def stockcharts(monkeypatch):
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    monkeypatch.setattr(rrg_market_overview, "datetime", FixedClock)
    session = MagicMock()
    monkeypatch.setattr(rrg_market_overview.requests, "Session", lambda: session)
    monkeypatch.setattr(rrg_market_overview.time, "sleep", lambda _seconds: None)

    def mock_responses(symbols):
        def get(url, **kwargs):
            symbol = parse_qs(urlsplit(url).query)["s"][0]
            response = Response()
            response.encoding = "utf-8"
            response.status_code = 200 if symbol in symbols else 403
            response._content = json.dumps(symbols.get(symbol, {})).encode("utf-8")
            return response

        session.__enter__.return_value.get.side_effect = get
        return session.__enter__.return_value.get

    return mock_responses


@pytest.mark.parametrize("hours", [1, 6, 7, 71, 72, -1])
def test_d1_uses_relay_for_live_gaps_with_age_limit(tmp_path, stockcharts, hours):
    live_get = stockcharts({"SPY": raw_trail("SPY", start=121)})
    fetched_at = NOW - timedelta(hours=hours)
    relay = tmp_path / "relay.json"
    relay.write_text(json.dumps({
        "schema": 1,
        "fetched_at": fetched_at.isoformat(),
        "source": "stockcharts.com",
        "symbols": {
            "$GOLD": raw_trail("$GOLD"),
            "SPY": raw_trail("SPY"),
            "$USD": {"message": "success", "rrgdata": [None]},
        },
        "errors": {},
    }))

    overview, html, debug = build_d1(tmp_path, relay)

    use_relay = 0 <= hours < 72
    rows = {row["symbol"]: row["rrg"] for row in overview["representatives"]}
    assert rows["SPY"]["latest"]["x"] == 124
    if use_relay:
        assert rows["XAUUSD"]["latest"]["x"] == 104
    else:
        assert rows["XAUUSD"] == {}
    assert ("$GOLD (HTTP 403)" in html) == (not use_relay)
    assert "$USD (HTTP 403)" in html
    assert ("StockCharts data as of" in html) == (6 < hours < 72)
    if 6 < hours < 72:
        assert f"StockCharts data as of {fetched_at:%Y-%m-%d %H:%M} UTC" in html
    assert debug["relay"]["fetched_at"] == fetched_at.isoformat()
    assert debug["relay"]["age_seconds"] == hours * 3600
    assert debug["relay"]["symbols_used"] == (["$GOLD"] if use_relay else [])
    assert live_get.call_count == 19


@pytest.mark.parametrize("contents", [None, b"{invalid json", b"\xff", b'{"schema": 2}'])
def test_d1_with_unusable_relay_keeps_unavailable_note(tmp_path, stockcharts, contents):
    stockcharts({})
    relay = tmp_path / "relay.json"
    if contents is not None:
        relay.write_bytes(contents)

    overview, html, debug = build_d1(tmp_path, relay)

    assert not any(row["rrg"] for row in overview["representatives"])
    assert "StockCharts unavailable for: $GOLD (HTTP 403)" in html
    assert "StockCharts data as of" not in html
    assert debug["relay"]["fetched_at"] is None
    assert debug["relay"]["symbols_used"] == []


def build_d1(tmp_path, relay):
    source = tmp_path / "shard.json"
    source.write_text(json.dumps(result_payload([], [], {"timeframe": "D1"})))
    html = tmp_path / "index.html"
    results = tmp_path / "results.json"
    debug = tmp_path / "debug" / "stockcharts.json"
    assert cli.main([
        "combine-report", "--inputs", str(source), "--out", str(html),
        "--results-out", str(results), "--stockcharts-relay", str(relay),
        "--stockcharts-debug", str(debug),
    ]) == 0
    return json.loads(results.read_text())["d1_market_overview"], html.read_text(), json.loads(debug.read_text())


@pytest.mark.parametrize("has_success", [True, False])
def test_fetch_script_writes_raw_schema_and_reports_success(tmp_path, stockcharts, has_success):
    symbols = {"SPY": raw_trail("SPY")} if has_success else {}
    get = stockcharts(symbols)
    output = tmp_path / "stockcharts_rrg.json"

    assert fetch_stockcharts_rrg.main(["--out", str(output)]) == (0 if has_success else 1)

    assert json.loads(output.read_text()) == {
        "schema": 1,
        "fetched_at": NOW.isoformat(),
        "source": "stockcharts.com",
        "symbols": symbols,
        "errors": {symbol: "HTTP 403" for symbol in SYMBOLS - symbols.keys()},
    }
    assert get.call_count == (19 if has_success else 21)


def test_relay_fetches_both_catalogues_independently():
    script = Path("scripts/stockcharts_relay.sh").read_text()
    assert "git archive refs/remotes/origin/main scripts/fetch_stockcharts_rrg.py scripts/fetch_exness_stocks.py" in script
    stockcharts = script.index('if "$python" "$temp_dir/scripts/fetch_stockcharts_rrg.py"')
    exness = script.index('if "$python" "$temp_dir/scripts/fetch_exness_stocks.py"')
    assert "exit" not in script[stockcharts:exness]
    assert script.index("if (( fetched == 0 ))") > exness
    assert 'git add -- "$snapshot"' in script
    assert 'git add -- "$exness_snapshot"' in script
    assert 'git push origin "refs/heads/$branch:refs/heads/$branch"' in script
    assert "flock -n" in script
    assert "--force" not in script
