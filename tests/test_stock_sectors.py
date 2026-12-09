from datetime import datetime, timedelta
import json
import re

import pytest

from filter_pattern import rrg_dashboard
from filter_pattern.models import Candle
from filter_pattern.report import result_payload, write_combined_outputs
from filter_pattern.stock_sectors import sector_return_totals, sector_rrg
from filter_pattern.universe import UniverseSymbol


def _row(symbol, market, sector=None):
    row = {
        "symbol": symbol,
        "market": market,
        "tradingview_symbol": symbol,
        "timeframe": "D1",
        "evidence": {"status": "WAITING", "score": 90},
    }
    if sector:
        row["sector"] = sector
    return row


def _sessions():
    return [datetime(2026, 1, 1) + timedelta(days=index) for index in range(30)]


def _return_keys(dates):
    return [f"{a.date().isoformat()}/{b.date().isoformat()}" for a, b in zip(dates, dates[1:])]


def _benchmark(dates):
    history = [{"date": when.date().isoformat(), "close": 100} for when in dates]
    return {"assets": {"US500": {"history": history}, "E1VFVN30": {"history": history}}}


def test_sector_assignment_reuses_market_membership_even_without_rrg_points(tmp_path, monkeypatch):
    monkeypatch.setattr(rrg_dashboard, "_safe_load_sp500_constituents", lambda: [
        {"Symbol": "ABT", "GICS Sector": "Health Care"},
    ])
    monkeypatch.setattr(rrg_dashboard, "_safe_vn_sector_by_symbol", lambda symbols: {
        "ABT": {"sector": "Food & Beverage"},
    })
    monkeypatch.setattr(rrg_dashboard, "_usstock_rrg_references", lambda *_: {})
    monkeypatch.setattr(rrg_dashboard, "_vnstock_rrg_references", lambda *_: {})
    monkeypatch.setattr(rrg_dashboard, "_crypto_rrg_references", lambda *_: {})
    us = _row("ABT", "US stock")
    vn = _row("ABT", "Vietnam stock")
    unknown = _row("QQQ", "US stock")
    crypto = _row("BTCUSDT", "Crypto")
    payload = {"candidates": [us, crypto], "rejected": [vn, unknown], "review_setups": [dict(vn)]}

    rrg_dashboard.attach_rrg_references(payload, tmp_path)

    assert us["sector"] == "Health Care"
    assert vn["sector"] == payload["review_setups"][0]["sector"] == "Food & Beverage"
    assert unknown["sector"] == "Unclassified"
    assert "sector" not in crypto
    assert "rrg" not in us


def test_equal_weight_return_totals_can_be_merged_across_shards():
    dates = _sessions()
    tickers = {"A": 1.01, "B": 1.02, "C": 1.06}
    market = "Vietnam stock"
    universe = [UniverseSymbol(symbol, market, symbol, symbol) for symbol in tickers]
    downloaded = {
        symbol: [
            Candle(when, 1, 1, 1, (100 + ord(symbol)) * growth**index, 1)
            for index, when in enumerate(dates)
        ]
        for symbol, growth in tickers.items()
    }
    payload = {"rejected": [_row(symbol, market, "Industrials") for symbol in tickers]}
    totals = sector_return_totals(universe, downloaded, payload)
    assert totals[market]["Industrials"][_return_keys(dates)[0]] == pytest.approx([0.09, 3])

    shards = [sector_return_totals(part, downloaded, payload) for part in (universe[:1], universe[1:])]
    merged = sector_rrg(shards, _benchmark(dates))[market]["sectors"][0]["series"]
    whole = sector_rrg([totals], _benchmark(dates))[market]["sectors"][0]["series"]
    assert [point["x"] for point in merged] == pytest.approx([point["x"] for point in whole])
    assert [point["y"] for point in merged] == pytest.approx([point["y"] for point in whole])


def test_sector_rrg_computes_four_quadrants_and_five_point_tails():
    dates = _sessions()
    trends = {
        "Leading": (0.002, 0.0005),
        "Weakening": (0.02, -0.0005),
        "Lagging": (-0.002, -0.0005),
        "Improving": (-0.02, 0.0005),
    }
    returns = {
        sector: {key: [initial + index * slope, 1] for index, key in enumerate(_return_keys(dates))}
        for sector, (initial, slope) in trends.items()
    }

    rows = sector_rrg([{"US stock": returns}], _benchmark(dates))["US stock"]["sectors"]

    assert {row["sector"]: row["quadrant"] for row in rows} == {name: name.upper() for name in trends}
    assert all(len(row["series"]) == 5 for row in rows)
    assert all(row["series"][-1]["date"] == dates[-1].date().isoformat() for row in rows)


def test_combined_d1_renders_sector_filter_and_clickable_rrg(tmp_path):
    dates = _sessions()
    source = tmp_path / "shard.json"
    benchmark = tmp_path / "compass.json"
    html_file = tmp_path / "d1" / "index.html"
    results_file = html_file.with_name("results.json")
    payload = result_payload(
        [_row("AAPL", "US stock", "Information Technology"), _row("BTCUSDT", "Crypto")], [], {"timeframe": "D1"},
    )
    payload["sector_returns"] = {
        "US stock": {
            "Information Technology": {key: [0.002 + index * 0.001, 1] for index, key in enumerate(_return_keys(dates))}
        }
    }
    source.write_text(json.dumps(payload))
    benchmark.write_text(json.dumps(_benchmark(dates)))

    write_combined_outputs([source], html_file, results_file, sector_benchmarks_path=benchmark)

    html = html_file.read_text()
    assert '<select id="sectorFilter"' in html
    assert '<option value="all">All sectors</option>' in html
    assert 'data-sector-market="US stock"' in html
    assert 'data-sector="Information Technology"' in html
    assert 'data-sector-action="sector|US stock|Information Technology"' in html
    assert 'data-sector-quadrant="quadrant|US stock|LEADING"' in html
    for quadrant in ("LEADING", "WEAKENING", "LAGGING", "IMPROVING"):
        assert f'data-sector-action="quadrant|US stock|{quadrant}"' in html
    assert 'data-sector=' not in re.search(r'<article [^>]*data-symbol="BTCUSDT"[^>]*>', html).group()
    assert re.search(r'<text class="rrg-small-label" x="40" y="[0-9.]+" text-anchor="end">', html)
    assert json.loads(results_file.read_text())["sector_rrg"]["US stock"]["benchmark"] == "S&P 500"


def test_sector_rrg_skips_non_numeric_and_nan_closes_without_raising():
    dates = _sessions()
    returns = {
        "Information Technology": {
            key: [0.002 + index * 0.001, 1] for index, key in enumerate(_return_keys(dates))
        }
    }
    us_history = [{"date": when.date().isoformat(), "close": 100} for when in dates]
    us_history[0]["close"] = "N/A"
    us_history[1]["close"] = None
    us_history[2]["close"] = float("nan")
    vn_history = [
        {"date": when.date().isoformat(), "close": bad}
        for when, bad in zip(dates, (["bad", None, float("nan"), True] * 8))
    ]
    compass = {"assets": {"US500": {"history": us_history}, "E1VFVN30": {"history": vn_history}}}

    charts = sector_rrg([{"US stock": returns, "Vietnam stock": returns}], compass)

    assert "Vietnam stock" not in charts
    assert len(charts["US stock"]["sectors"][0]["series"]) == 5
    assert charts["US stock"]["sectors"][0]["series"][-1]["date"] == dates[-1].date().isoformat()
    assert sector_rrg([{"US stock": returns}], []) == {}


def test_combined_outputs_ignore_corrupt_or_missing_sector_benchmarks(tmp_path):
    dates = _sessions()
    source = tmp_path / "shard.json"
    payload = result_payload(
        [_row("AAPL", "US stock", "Information Technology")], [], {"timeframe": "D1"},
    )
    payload["sector_returns"] = {
        "US stock": {
            "Information Technology": {key: [0.002 + index * 0.001, 1] for index, key in enumerate(_return_keys(dates))}
        }
    }
    source.write_text(json.dumps(payload))

    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{corrupt")
    bad_close = tmp_path / "bad_close.json"
    bad_close.write_text(json.dumps({
        "assets": {"US500": {"history": [{"date": when.date().isoformat(), "close": "bad"} for when in dates]}}
    }))

    for case, benchmark_path in (
        ("corrupt", corrupt),
        ("missing", tmp_path / "missing.json"),
        ("bad_close", bad_close),
    ):
        html_file = tmp_path / case / "index.html"
        results_file = html_file.with_name("results.json")
        write_combined_outputs([source], html_file, results_file, sector_benchmarks_path=benchmark_path)
        assert "sector_rrg" not in json.loads(results_file.read_text())
        assert 'data-sector-market="US stock"' not in html_file.read_text()
