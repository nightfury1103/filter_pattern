import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests
import yaml
from bs4 import BeautifulSoup

from filter_pattern import report, rrg_dashboard, stockcharts_us_rrg
from tests.test_report_chart import _candidate


NOW = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)


def points():
    return [{"x": 100 + i / 5, "y": 101 + i / 5, "end": "2026-12-14"} for i in range(4)]


def relay_data(hours):
    return {
        "schema": 1,
        "fetched_at": (NOW - timedelta(hours=hours)).isoformat(),
        "source": "stockcharts.com",
        "stocks": {
            "AAPL": {"sector": "Information Technology", "benchmark": "XLK", "points": points()},
            "SPY": {"sector": "US stock", "benchmark": "SPY", "points": points()},
        },
        "errors": {},
    }


@pytest.fixture
def forbidden(monkeypatch, tmp_path):
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    monkeypatch.setattr(stockcharts_us_rrg, "datetime", FixedClock)
    monkeypatch.setattr(rrg_dashboard, "datetime", FixedClock)
    monkeypatch.setattr(rrg_dashboard, "_safe_load_sp500_constituents", lambda: [
        {"Symbol": "AAPL", "GICS Sector": "Financials"},
        {"Symbol": "MSFT", "GICS Sector": "Information Technology"},
    ])
    response = requests.Response()
    response.status_code = 403
    response.url = "https://stockcharts.com/d-rrg/rrg"
    get = Mock(return_value=response)
    monkeypatch.setattr(rrg_dashboard.requests, "get", get)
    path = tmp_path / "stockcharts_us_rrg.json"
    monkeypatch.setenv("STOCKCHARTS_US_RRG_RELAY", str(path))
    return path, get


@pytest.mark.parametrize("hours", [1, 7])
def test_d1_renders_us_stock_relay_chart_and_text(tmp_path, forbidden, hours):
    path, get = forbidden
    path.write_text(json.dumps(relay_data(hours)))
    candidate = _candidate("AAPL", "irb", 90, "TRIGGERED")
    chart = tmp_path / "pattern.jpg"
    chart.write_bytes(b"pattern")
    candidate["chart_path"] = str(chart)
    missing = _candidate("MSFT", "irb", 90, "TRIGGERED")
    payload = report.result_payload([candidate, missing], [], {"timeframe": "D1"})

    rrg_dashboard.attach_rrg_references(payload, tmp_path, "D1")
    assert get.call_count == 1
    reference = payload["rrg_reference"]
    assert reference["us_live_count"] == 0
    assert reference["us_relay_count"] == 1
    assert reference["us_missing_symbols"] == ["MSFT"]
    assert reference["market_representatives"][0]["rrg"]["benchmark"] == "SPY"
    rrg = payload["candidates"][0]["rrg"]
    assert rrg["benchmark"] == "XLK"
    assert rrg["sector"] == "Information Technology"
    assert Path(rrg["rrg_chart_path"]).is_file()
    result = tmp_path / "results.json"
    result.write_text(json.dumps(payload))
    html = report.write_html_report(result, tmp_path / "index.html").read_text()
    card = BeautifulSoup(html, "html.parser").select_one('article[data-symbol="AAPL"]')
    assert card.select_one('.chart-pair img[src*="rrg-reference/"]')
    assert card.select_one('.chart-pair img[src*="pattern.jpg"]')
    assert "RRG Confidence" in card.get_text()
    assert "Information Technology vs XLK" in card.get_text()
    assert "RRG Supportive Reference" in card.get_text()
    assert ("StockCharts data as of" in card.get_text()) == (hours > 6)
    if hours > 6:
        assert f"StockCharts data as of {NOW - timedelta(hours=hours):%Y-%m-%d %H:%M} UTC" in card.get_text()


@pytest.mark.parametrize("case", ["stale", "future", "corrupt", "missing", "bad_points", "naive"])
def test_unusable_relay_degrades(forbidden, case):
    path, get = forbidden
    payload = relay_data(72 if case == "stale" else -1 if case == "future" else 1)
    if case == "bad_points":
        payload["stocks"]["AAPL"]["points"][0]["x"] = float("nan")
    if case == "naive":
        payload["fetched_at"] = NOW.replace(tzinfo=None).isoformat()
    if case == "corrupt":
        path.write_text("{ invalid")
    elif case != "missing":
        path.write_text(json.dumps(payload))
    assert rrg_dashboard._usstock_rrg_references(["AAPL", "MSFT"], {
        "AAPL": "Financials", "MSFT": "Information Technology",
    }) == {}
    assert get.call_count == 1


def test_live_wins_and_first_403_keeps_previous_chunks(forbidden, monkeypatch):
    path, get = forbidden
    path.write_text(json.dumps(relay_data(1)))
    good = requests.Response()
    good.status_code = 200
    good._content = json.dumps({"rrgdata": [
        {"rrgdata": {"AAPL": {"jdkratio": 120 + i, "jdkmom": 101}}}
        for i in range(4)
    ]}).encode()
    get.side_effect = [good, get.return_value]
    monkeypatch.setattr(rrg_dashboard, "RRG_CHUNK_SIZE", 1)
    selections = rrg_dashboard._usstock_rrg_references(
        ["AAPL", "MSFT", "SPY"], {"AAPL": "Financials", "MSFT": "Financials"},
    )
    assert get.call_count == 2
    assert selections["AAPL"].latest["x"] == 123
    assert selections["AAPL"].benchmark == "XLF"
    assert selections["AAPL"].relay_fetched_at is None
    assert selections["SPY"].relay_fetched_at is not None
    assert "MSFT" not in selections


@pytest.mark.parametrize("sp500_available", [True, False])
@pytest.mark.parametrize("success", [True, False])
def test_script_runs_without_scientific_packages(tmp_path, sp500_available, success):
    output = tmp_path / "stockcharts_us_rrg.json"
    code = r'''
import importlib.abc
import json
import runpy
import sys
from urllib.parse import parse_qs, urlsplit

class BlockScientificImports(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".")[0] in {"pandas", "numpy", "matplotlib"}:
            raise ImportError(fullname)

sys.meta_path.insert(0, BlockScientificImports())
import requests
from filter_pattern import exness_catalog, stockcharts_us_rrg as relay
from filter_pattern import rrg_market_overview

available, success, output = sys.argv[1:]
def fetch_catalogue(session=None):
    return {"stocks": [
        {"symbol": "AAPL", "industry": "technology"},
        {"symbol": "MSFT", "industry": "technology"},
        {"symbol": "BABA", "industry": "consumer discretionary"},
        {"symbol": "BRK.B", "industry": "finance"},
        {"symbol": "UNKNOWN", "industry": "unknown"},
    ]}
exness_catalog.fetch_exness_stocks = fetch_catalogue

def wikipedia(*args, **kwargs):
    response = requests.Response()
    response.status_code = 200 if available == "True" else 403
    response._content = b'<table id="constituents"><tr><th>Symbol</th><th>GICS Sector</th></tr><tr><td>AAPL</td><td>Financials</td></tr></table>'
    return response
requests.get = wikipedia
relay.RRG_CHUNK_SIZE = 1
relay.time.sleep = lambda seconds: None
calls = []
class Session:
    def __enter__(self):
        return self
    def __exit__(self, *args):
        pass
    def get(self, url, headers, timeout):
        query = parse_qs(urlsplit(url).query)
        symbol, benchmark = query["s"][0], query["b"][0]
        calls.append((symbol, benchmark))
        assert "Chrome/" in headers["User-Agent"]
        assert timeout == 10
        response = requests.Response()
        response.status_code = 200 if success == "True" and symbol != "UNKNOWN" else 403
        response._content = json.dumps({"message": "success", "rrgdata": [
            {"rrgdata": {symbol: {"jdkratio": 100+i, "jdkmom": 101}}}
            for i in range(12)
        ]}).encode()
        return response
requests.Session = Session
sys.argv = ["scripts/fetch_stockcharts_us_rrg.py", "--out", output]
try:
    runpy.run_path(sys.argv[0], run_name="__main__")
except SystemExit as exc:
    assert exc.code == (0 if success == "True" else 1)
else:
    raise AssertionError("expected exit status")
expected = {"AAPL": "XLF" if available == "True" else "XLK", "MSFT": "XLK",
            "BABA": "XLY", "BRK/B": "XLF", "UNKNOWN": "SPY", "SPY": "SPY"}
assert dict(calls) == expected
assert len(calls) == (8 if success == "True" else 18)
assert not any(module.split(".")[0] in {"pandas", "numpy", "matplotlib"} for module in sys.modules)
'''
    result = subprocess.run(
        [sys.executable, "-c", code, str(sp500_available), str(success), str(output)],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(output.read_text())
    assert payload["schema"] == 1 and payload["source"] == "stockcharts.com"
    assert datetime.fromisoformat(payload["fetched_at"]).utcoffset() == timedelta(0)
    if success:
        assert set(payload["stocks"]) == {"AAPL", "MSFT", "BABA", "BRK.B", "SPY"}
        assert set(payload["errors"]) == {"UNKNOWN"}
        assert all(len(stock["points"]) == 10 for stock in payload["stocks"].values())
    else:
        assert payload["stocks"] == {}
        assert len(payload["errors"]) == 6


@pytest.mark.parametrize("successful", ["market", "exness", "us", "none"])
def test_three_relay_fetches_are_independent(tmp_path, successful):
    repo = tmp_path / "clone"
    repo.mkdir()
    scripts = tmp_path / "bin"
    scripts.mkdir()
    fake_git = scripts / "git"
    fake_git.write_text("""#!/bin/bash
case "$1" in
    rev-parse) echo "$PWD" ;;
    status) ;;
    show-ref) exit 0 ;;
    archive) tar -cf - --files-from /dev/null ;;
    diff) exit 1 ;;
    *) ;;
esac
""")
    fake_git.chmod(0o755)
    fake_python = scripts / "python"
    fake_python.write_text("""#!/bin/bash
case "$1" in
    */fetch_stockcharts_rrg.py) name=market ;;
    */fetch_exness_stocks.py) name=exness ;;
    */fetch_stockcharts_us_rrg.py) name=us ;;
esac
echo "$name" >> "$FETCH_LOG"
if [[ "$name" == "$SUCCESSFUL" ]]; then
    echo fresh > "$3"
else
    exit 1
fi
""")
    fake_python.chmod(0o755)
    fetch_log = tmp_path / "fetch.log"
    expected = {"market": "stockcharts_rrg.json", "exness": "exness_stocks.json", "us": "stockcharts_us_rrg.json"}
    for filename in expected.values():
        (repo / filename).write_text("old\n")
    result = subprocess.run(
        ["bash", "scripts/stockcharts_relay.sh", str(repo), str(fake_python)],
        env={**os.environ, "PATH": f"{scripts}:{os.environ['PATH']}", "TMPDIR": str(tmp_path),
             "FETCH_LOG": str(fetch_log), "SUCCESSFUL": successful},
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == (1 if successful == "none" else 0), result.stderr
    assert fetch_log.read_text().splitlines() == ["market", "exness", "us"]
    for name, filename in expected.items():
        assert (repo / filename).read_text().strip() == ("fresh" if name == successful else "old")


@pytest.mark.parametrize("missing", ["exness_stocks.json", "stockcharts_us_rrg.json", "both"])
def test_d1_workflow_restores_relay_files_independently(tmp_path, missing):
    steps = yaml.safe_load(Path(".github/workflows/scanner-pages-v2.yml").read_text())["jobs"]["scan_d1_shard"]["steps"]
    step = next(step for step in steps if step["name"] == "Fetch Exness stock relay data")
    assert step["continue-on-error"] is True
    assert step["if"] == "matrix.shard.id == 'us-stock'"
    assert steps.index(step) < next(i for i, step in enumerate(steps) if step["name"] == "Scan D1 shard")
    fake_git = tmp_path / "git"
    fake_git.write_text("""#!/bin/bash
if [[ "$1" == "fetch" ]]; then exit 0; fi
file=${2#FETCH_HEAD:}
if [[ "$MISSING" == "$file" || "$MISSING" == "both" ]]; then exit 1; fi
echo '{}'
""")
    fake_git.chmod(0o755)
    env_file = tmp_path / "github-env"
    env_file.touch()
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", step["run"]],
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "RUNNER_TEMP": str(tmp_path),
             "GITHUB_ENV": str(env_file), "MISSING": missing},
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    for filename, variable in [("exness_stocks.json", "EXNESS_STOCKS_CACHE"), ("stockcharts_us_rrg.json", "STOCKCHARTS_US_RRG_RELAY")]:
        available = missing not in (filename, "both")
        assert (tmp_path / filename).exists() == available
        assert (variable + "=" in env_file.read_text()) == available
