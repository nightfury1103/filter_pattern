from __future__ import annotations

import base64
import hashlib
import json
import re
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree

import pytest
from requests import Response

from filter_pattern import report, rrg_market_overview
from filter_pattern.chart import _minimum_body_height, _price_label, _date_formatter, _session_positions, render_chart
from filter_pattern.detector import detect_vcp
from filter_pattern.models import Candle, ScanResult, SymbolSpec
from filter_pattern.report import (
    REVIEW_FULL_CARD_LIMIT,
    apply_watchlist_changes,
    materialize_combined_assets,
    result_payload,
    write_combined_outputs,
    validate_published_site,
    write_combined_html_report,
    write_combined_results_json,
    write_html_report,
    write_site_index,
    write_watchlist_state,
)
from tests.test_detector import make_config, make_series


def test_chart_and_report_smoke(tmp_path: Path) -> None:
    cfg = make_config()
    candles = make_series([20, 12, 6], current_close=96, late_volume=80_000)
    evidence = detect_vcp(candles, cfg)
    symbol = SymbolSpec(
        symbol="AAPL",
        market="US stock",
        tradingview_symbol="NASDAQ:AAPL",
        csv_path=tmp_path / "aapl.csv",
    )
    result = ScanResult(symbol=symbol, timeframe="D1", evidence=evidence)

    chart_path = render_chart(result, candles, tmp_path / "charts", cfg)
    result = ScanResult(symbol=symbol, timeframe="D1", evidence=evidence, chart_path=str(chart_path))
    row = result.to_json()
    row["direction_authority"] = {
        "bias": "WATCH LONG",
        "phase": "Accumulation / Recovery",
        "trend_score": -12.5,
        "momentum_score": 45.0,
        "confidence": 62.0,
        "setup_direction": "short",
        "decision": "BLOCK_SHORT_ACCUMULATION_RISK",
        "decision_label": "Block short: accumulation/recovery risk",
        "trade_filter": "Block shorts: improving from weak state",
        "reasons": ["20-bar return: +8.0%"],
    }
    payload = result_payload([row], [], {"timeframe": "D1"})
    results_path = tmp_path / "results.json"
    results_path.write_text(json.dumps(payload))

    report_path = write_html_report(results_path, tmp_path / "index.html")

    assert chart_path.exists()
    assert chart_path.suffix == ".jpg"
    assert chart_path.stat().st_size > 0
    preview_path = chart_path.parent / "preview" / chart_path.name
    assert preview_path.exists()
    assert preview_path.stat().st_size < chart_path.stat().st_size
    assert report_path.exists()
    html = report_path.read_text()
    assert "AAPL" in html
    assert 'href="charts/AAPL_minervini-vcp_all.jpg"' in html
    assert 'data-src="charts/preview/AAPL_minervini-vcp_all.jpg"' in html
    assert "Scanned Universe (1 symbols)" in html
    assert 'id="marketFilter"' in html
    assert 'id="techniqueFilter"' in html
    assert 'id="setupFilter"' in html
    assert 'id="filterCount"' in html
    assert 'id="coverageSection"' in html
    assert "applyFilters();" in html
    assert 'data-filterable="true"' in html
    assert "color-scheme: light dark;" in html
    assert "@media (prefers-color-scheme: dark)" in html
    assert "Block short: accumulation/recovery risk" in html
    assert "Accumulation / Recovery" in html


def test_report_renders_rrg_confidence_reference_beside_candidate_chart(tmp_path: Path) -> None:
    cfg = make_config()
    candles = make_series([20, 12, 6], current_close=96, late_volume=80_000)
    evidence = detect_vcp(candles, cfg)
    symbol = SymbolSpec(
        symbol="MSFT",
        market="US stock",
        tradingview_symbol="NASDAQ:MSFT",
        csv_path=tmp_path / "msft.csv",
    )
    chart_path = render_chart(ScanResult(symbol=symbol, timeframe="D1", evidence=evidence), candles, tmp_path / "charts", cfg)
    rrg_path = tmp_path / "rrg" / "msft-rrg-proof.jpg"
    rrg_path.parent.mkdir()
    rrg_path.write_bytes(b"fake jpg")
    row = ScanResult(symbol=symbol, timeframe="D1", evidence=evidence, chart_path=str(chart_path)).to_json()
    row["rrg"] = {
        "benchmark": "XLK",
        "sector": "Information Technology",
        "rrg_chart_path": str(rrg_path),
        "stock_intent": {"quadrant": "LAGGING", "dx1": 0.5, "dy1": 0.4, "dy2": 0.2},
        "confidence": {"label": "RRG Early Reference", "tone": "early", "blocks_pattern": False},
    }
    payload = result_payload([row], [], {"timeframe": "D1"})
    results_path = tmp_path / "results.json"
    results_path.write_text(json.dumps(payload))

    report_path = write_html_report(results_path, tmp_path / "index.html")
    html = report_path.read_text()

    assert "RRG Confidence" in html
    assert "RRG Early Reference" in html
    assert "Information Technology vs XLK" in html
    assert "msft-rrg-proof.jpg" in html


def _overview_representative(
    symbol: str,
    market: str,
    quadrant: str | None,
    *,
    display_symbol: str | None = None,
    dx: float = 0.4,
    dy: float = 0.5,
) -> dict:
    if quadrant is None:
        return {
            "symbol": symbol,
            "display_symbol": display_symbol or symbol,
            "market": market,
            "timeframe": "D1",
            "setup": "market",
            "evidence": {"status": "RRG_MARKET_UNAVAILABLE", "score": 0},
            "rrg": {},
        }
    latest = {
        "x": 101.0 if quadrant in {"LEADING", "WEAKENING"} else 99.0,
        "y": 101.0 if quadrant in {"LEADING", "IMPROVING"} else 99.0,
    }
    return {
        "symbol": symbol,
        "display_symbol": display_symbol or symbol,
        "market": market,
        "timeframe": "D1",
        "setup": "market",
        "evidence": {"status": "RRG_MARKET_REPRESENTATIVE", "score": 0},
        "rrg": {
            "latest": latest,
            "stock_intent": {"quadrant": quadrant, "dx1": dx, "dy1": dy},
            "rrg_series": [
                {"x": latest["x"] - dx, "y": latest["y"] - dy, "end": "2026-08-16"},
                {**latest, "end": "2026-08-17"},
            ],
        },
    }


def test_rrg_market_status_aggregates_same_mixed_partial_and_unavailable() -> None:
    btc = _overview_representative("BTCUSDT", "Crypto", "LEADING", display_symbol="BTCUSD")
    eth_leading = _overview_representative("ETHUSDT", "Crypto", "LEADING", display_symbol="ETHUSD")
    eth_lagging = _overview_representative("ETHUSDT", "Crypto", "LAGGING", display_symbol="ETHUSD")
    eth_missing = _overview_representative("ETHUSDT", "Crypto", None, display_symbol="ETHUSD")

    normalize = lambda rows: report._rrg_overview_items(rows, include_unavailable=True)
    assert report._rrg_market_status(normalize([btc, eth_leading])) == "LEADING"
    assert report._rrg_market_status(normalize([btc, eth_lagging])) == "MIXED"
    assert report._rrg_market_status(normalize([btc, eth_missing])) == "PARTIAL"
    assert report._rrg_market_status(normalize([eth_missing])) == "UNAVAILABLE"


def test_rrg_overview_renders_representative_status_cards_without_long_lists() -> None:
    representatives = [
        _overview_representative("SPY", "US stock", "LEADING", dx=0.8, dy=0.7),
        _overview_representative("BTCUSDT", "Crypto", "LEADING", display_symbol="BTCUSD"),
        _overview_representative(
            "ETHUSDT",
            "Crypto",
            "WEAKENING",
            display_symbol="ETHUSD",
            dx=0.3,
            dy=-0.4,
        ),
        _overview_representative("DXY", "Forex", None),
    ]
    html = report._rrg_market_overview_section(
        {"rrg_reference": {"market_representatives": representatives}},
        [],
    )

    assert 'class="market-status-grid"' in html
    assert 'data-market-status="LEADING"' in html
    assert 'data-market-status="MIXED"' in html
    assert 'data-market-status="UNAVAILABLE"' in html
    assert "BTCUSD" in html
    assert "ETHUSD" in html
    assert "DXY" in html
    assert "4</strong><span>Representative trails" not in html
    assert "3</strong><span>Representative trails" in html
    assert 'class="quadrant-grid"' not in html
    assert 'class="market-rrg-grid"' not in html


def test_rrg_focus_shells_share_representatives_and_fit_their_own_axis() -> None:
    metal = _overview_representative('XAU"<&', "Commodity", "IMPROVING", display_symbol="XAUUSD")
    metal["rrg"]["rrg_series"] = [
        {"x": 99.02, "y": 99.83, "end": "2026-08-15"},
        {"x": 99.46, "y": 99.94, "end": "2026-08-16"},
        {"x": 100.09, "y": 100.12, "end": "2026-08-17"},
    ]
    btc = _overview_representative("BTCUSDT", "Crypto", "LEADING", display_symbol="BTCUSD")
    btc["rrg"]["rrg_series"] = [{"x": 123.5, "y": 112}, {"x": 124, "y": 112.5}]
    eth = _overview_representative("ETHUSDT", "Crypto", "WEAKENING")
    missing = _overview_representative("DXY", "Forex", None)
    no_trail = _overview_representative("DBC", "Commodity", "LEADING")
    no_trail["rrg"] = {"stock_intent": {"quadrant": "LEADING"}}
    payload = {
        "rrg_reference": {"market_representatives": [btc]},
        "d1_market_overview": {
            "representatives": [btc, eth, metal, missing, no_trail],
            "unavailable": ["DXY"],
            "stockcharts_as_of": "2026-08-17T18:30:00+00:00",
        },
    }
    html = report._rrg_market_overview_section(payload, [btc])
    metal_key = 'symbol|Commodity|XAU&quot;&lt;&amp;'
    hint = "Click a market or symbol to see only its trail."
    assert f"observed movement. {hint}</p>" in html
    unavailable_html = report._rrg_market_overview_section(
        {"rrg_reference": {"market_representatives": [missing, no_trail]}}, []
    )
    assert "Market RRG Overview" in unavailable_html
    assert hint not in unavailable_html
    assert f'<button type="button" class="market-status-symbol" data-rrg-focus="{metal_key}"' in html
    assert 'data-rrg-focus="market|Commodity"' in html
    assert 'data-rrg-focus="market|Crypto"' in html
    assert 'data-rrg-focus="market|Forex"' not in html
    assert 'data-rrg-focus="symbol|Forex|DXY"' not in html
    assert 'data-rrg-focus="symbol|Commodity|DBC"' not in html
    assert 'id="rrgChartMode" class="filter-count" aria-live="polite"' in html
    assert '<button id="rrgShowAll" type="button" hidden>' in html

    all_svg = ElementTree.fromstring(re.search(r'data-rrg-market="all".*?(<svg.*?</svg>)', html, re.S)[1])
    assert all_svg.attrib["role"] == "group"
    group = all_svg.find('./g[@aria-label="Show only XAUUSD"]')
    assert group.attrib == {
        "role": "button", "tabindex": "0", "aria-label": "Show only XAUUSD",
        "data-rrg-focus": 'symbol|Commodity|XAU"<&', "data-rrg-focus-name": "XAUUSD",
    }
    assert int(group.find('./circle[@class="rrg-focus-hit"]').attrib["r"]) > 6
    for child in ('path[@class="rrg-tail rrg-history-tail"]', 'path[@class="rrg-tail rrg-direction-head"]',
                  'circle[@class="rrg-dot"]', 'text[@class="rrg-label"]'):
        assert group.find(f"./{child}") is not None

    shells = dict(re.findall(r'data-rrg-focus-shell="([^"]+)"(.*?)</svg>', html, re.S))
    assert set(shells) == {metal_key, "symbol|Crypto|BTCUSDT", "symbol|Crypto|ETHUSDT", "market|Crypto"}
    assert shells[metal_key].startswith(' data-rrg-focus-alias="market|Commodity" hidden>')
    assert '<strong>XAUUSD RRG</strong>' in shells[metal_key]
    assert '<strong>Crypto RRG</strong>' in shells["market|Crypto"]
    for shell in shells.values():
        header = shell.split(">", 1)[0]
        assert header.endswith(" hidden")
        assert "data-rrg-market" not in header
    assert html.count("StockCharts data as of 2026-08-17 18:30 UTC") == 5
    assert "Latest RRG row: 2026-08-17" in shells[metal_key]

    svg = ElementTree.fromstring("<svg" + shells[metal_key].split("<svg", 1)[1] + "</svg>")
    assert len(svg.findall('./circle[@class="rrg-history-dot"]')) == 2
    tip = svg.find('./circle[@class="rrg-dot"]')
    first = svg.find('./circle[@class="rrg-history-dot"]')
    assert abs(float(tip.attrib["cx"]) - float(first.attrib["cx"])) > 0.8 * 890
    assert abs(float(tip.attrib["cy"]) - float(first.attrib["cy"])) > 0.8 * 458
    for shell, representatives in ((shells[metal_key], [metal]), (shells["market|Crypto"], [btc, eth])):
        chart = ElementTree.fromstring("<svg" + shell.split("<svg", 1)[1] + "</svg>")
        grid = chart.findall('./line[@class="rrg-gridline"]')
        ticks = chart.findall('./text[@class="rrg-small-label"]')
        for coord, anchor, start, extent in (("x", "middle", 72, 890), ("y", "end", 502, -458)):
            axis_ticks = [tick for tick in ticks if tick.attrib["text-anchor"] == anchor]
            lines = [line for line in grid if line.attrib[f"{coord}1"] == line.attrib[f"{coord}2"]]
            labels = [tick.text for tick in axis_ticks]
            values = [Decimal(label) for label in labels]
            assert 4 <= len(labels) == len(set(labels)) <= 8
            assert Decimal("100") in values
            assert len({value.as_tuple().exponent for value in values}) == 1
            step = values[1] - values[0]
            assert step.scaleb(-step.adjusted()) in {Decimal("1"), Decimal("2"), Decimal("2.5"), Decimal("5")}
            assert all(right - left == step for left, right in zip(values, values[1:]))
            assert all(value % step == 0 for value in values)
            points = [point[coord] for row in representatives for point in row["rrg"]["rrg_series"]]
            low, high = report._rrg_focus_axis_bounds([100, *points])
            assert len(axis_ticks) == len(lines)
            for tick, line, value in zip(axis_ticks, lines, values):
                position = start + (float(value) - low) / (high - low) * extent
                assert float(line.attrib[f"{coord}1"]) == pytest.approx(position, abs=0.051)
                assert float(tick.attrib[coord]) == pytest.approx(position + (4 if coord == "y" else 0), abs=0.051)
    assert report._rrg_focus_axis_bounds([100.0, 100.0]) == (99.9, 100.1)
    assert report._rrg_focus_axis_bounds([100.0, 123.5, 124.0]) == (98.8, 125.2)
    markers = re.findall(r'<marker id="([^"]+)"', html)
    assert len(markers) == len(set(markers))
    assert set(re.findall(r'marker-end="url\(#([^"]+)\)"', html)) <= set(markers)
    legacy_crypto = report._rrg_overview_chart_svg(
        report._rrg_market_representative_items(payload, []), "Crypto", "Daily RRG Chart - Crypto",
        "Detailed daily RRG for the selected market", hidden=True,
    )
    assert legacy_crypto in html


def test_rrg_focus_ticks_keep_trailing_decimals_and_cover_a_flat_trail() -> None:
    assert report._rrg_focus_ticks(99.9, 100.1) == [
        (99.9, "99.90"), (99.95, "99.95"), (100.0, "100.00"), (100.05, "100.05"), (100.1, "100.10"),
    ]
    assert report._rrg_focus_ticks(99.95, 102.45) == [
        (100.0, "100.0"), (100.5, "100.5"), (101.0, "101.0"), (101.5, "101.5"), (102.0, "102.0"),
    ]


def test_rrg_chart_fades_history_and_emphasizes_only_the_final_arrow() -> None:
    item = report._rrg_overview_items(
        [_overview_representative("SPY", "US stock", "LEADING", dx=0.8, dy=0.7)]
    )[0]
    item["series"] = [(99.2, 99.1), (100.0, 100.2), (101.0, 101.0)]

    html = report._rrg_overview_chart_svg([item])

    assert html.count('class="rrg-tail rrg-history-tail"') == 1
    assert html.count('class="rrg-tail rrg-direction-head"') == 1
    assert html.count("marker-end=") == 1
    assert 'markerWidth="7.2"' in html
    assert 'markerHeight="7.2"' in html
    assert "SPY direction: previous to current" in html


def test_rrg_chart_single_point_has_endpoint_without_direction_arrow() -> None:
    item = report._rrg_overview_items(
        [_overview_representative("SPY", "US stock", "LEADING")]
    )[0]
    item["series"] = [(101.0, 101.0)]

    html = report._rrg_overview_chart_svg([item])

    assert 'class="rrg-dot"' in html
    assert 'class="rrg-tail rrg-history-tail"' not in html
    assert 'class="rrg-tail rrg-direction-head"' not in html
    assert "marker-end=" not in html


def test_report_renders_market_rrg_overview(tmp_path: Path) -> None:
    first = _candidate("BTCUSDT", "bb", 86, "WAITING")
    first.update({"market": "Crypto", "timeframe": "D1"})
    first["rrg"] = {
        "benchmark": "$ONE",
        "sector": "Crypto",
        "latest": {"x": 103.2, "y": 104.1},
        "rrg_series": [
            {"x": 101.6, "y": 102.5, "end": "2026-06-01"},
            {"x": 102.4, "y": 103.1, "end": "2026-06-02"},
            {"x": 103.2, "y": 104.1, "end": "2026-06-03"},
        ],
        "stock_intent": {"quadrant": "LEADING", "dx1": 0.7, "dy1": 0.9},
        "confidence": {"label": "RRG Supportive Reference"},
    }
    second = _candidate("XAUUSD", "compression", 78, "WAITING")
    second.update({"market": "Commodity", "timeframe": "D1"})
    second["rrg"] = {
        "benchmark": "$ONE",
        "sector": "Commodity",
        "latest": {"x": 96.3, "y": 97.4},
        "rrg_series": [
            {"x": 97.1, "y": 98.2, "end": "2026-06-01"},
            {"x": 96.8, "y": 97.8, "end": "2026-06-02"},
            {"x": 96.3, "y": 97.4, "end": "2026-06-03"},
        ],
        "stock_intent": {"quadrant": "LAGGING", "dx1": -0.2, "dy1": -0.4},
        "confidence": {"label": "RRG Warning Reference"},
    }
    payload = result_payload([first, second], [], {"timeframe": "D1"})
    results_path = tmp_path / "results.json"
    results_path.write_text(json.dumps(payload))

    report_path = write_html_report(results_path, tmp_path / "index.html")
    html = report_path.read_text()

    assert "Market RRG Overview" in html
    assert "Daily RRG Chart" in html
    assert "Latest RRG row: 2026-06-03" in html
    assert 'class="rrg-svg"' in html
    assert "Leading" in html
    assert "Lagging" in html
    assert "BTCUSDT" in html
    assert "XAUUSD" in html
    assert "Support / risk" in html
    assert "Crypto" in html
    assert "Commodity" in html


def test_report_rrg_overview_uses_representatives_and_switches_market_charts(tmp_path: Path) -> None:
    crypto = _candidate("BTCUSDT", "bb", 86, "WAITING")
    crypto.update({"market": "Crypto", "timeframe": "D1"})
    crypto["rrg"] = {
        "benchmark": "$ONE",
        "sector": "Crypto",
        "latest": {"x": 103.2, "y": 104.1},
        "rrg_series": [
            {"x": 101.6, "y": 102.5, "end": "2026-06-01"},
            {"x": 102.4, "y": 103.1, "end": "2026-06-02"},
            {"x": 103.2, "y": 104.1, "end": "2026-06-03"},
        ],
        "stock_intent": {"quadrant": "LEADING", "dx1": 0.8, "dy1": 1.0},
        "confidence": {"label": "RRG Supportive Reference"},
    }
    crypto_alt = _candidate("SOLUSDT", "vcp", 79, "WAITING")
    crypto_alt.update({"market": "Crypto", "timeframe": "D1"})
    crypto_alt["rrg"] = {
        "benchmark": "$ONE",
        "sector": "Crypto",
        "latest": {"x": 99.2, "y": 101.4},
        "rrg_series": [
            {"x": 98.7, "y": 100.7, "end": "2026-06-01"},
            {"x": 98.9, "y": 101.0, "end": "2026-06-02"},
            {"x": 99.2, "y": 101.4, "end": "2026-06-03"},
        ],
        "stock_intent": {"quadrant": "IMPROVING", "dx1": 0.3, "dy1": 0.4},
        "confidence": {"label": "RRG Early Reference"},
    }
    commodity = _candidate("XAUUSD", "compression", 78, "WAITING")
    commodity.update({"market": "Commodity", "timeframe": "D1"})
    commodity["rrg"] = {
        "benchmark": "$ONE",
        "sector": "Commodity",
        "latest": {"x": 96.3, "y": 97.4},
        "rrg_series": [
            {"x": 97.1, "y": 98.2, "end": "2026-06-01"},
            {"x": 96.8, "y": 97.8, "end": "2026-06-02"},
            {"x": 96.3, "y": 97.4, "end": "2026-06-03"},
        ],
        "stock_intent": {"quadrant": "LAGGING", "dx1": -0.5, "dy1": -0.4},
        "confidence": {"label": "RRG Warning Reference"},
    }
    payload = result_payload([crypto, crypto_alt, commodity], [], {"timeframe": "D1"})
    payload["rrg_reference"] = {
        "market_representatives": [
            {
                "symbol": "SPY",
                "market": "US stock",
                "timeframe": "D1",
                "rrg": {
                    "benchmark": "SPY",
                    "sector": "US stock",
                    "latest": {"x": 101.4, "y": 101.2},
                    "rrg_series": [
                        {"x": 99.0, "y": 98.6, "end": "2026-06-01"},
                        {"x": 100.2, "y": 100.1, "end": "2026-06-02"},
                        {"x": 101.4, "y": 101.2, "end": "2026-06-03"},
                    ],
                    "stock_intent": {"quadrant": "LEADING", "dx1": 1.2, "dy1": 1.1},
                },
            },
            {
                "symbol": "BTCUSDT",
                "display_symbol": "BTCUSD",
                "market": "Crypto",
                "timeframe": "D1",
                "rrg": {
                    "benchmark": "$ONE",
                    "sector": "Crypto",
                    "latest": {"x": 101.3, "y": 99.8},
                    "rrg_series": [
                        {"x": 101.7, "y": 102.1, "end": "2026-06-01"},
                        {"x": 102.0, "y": 100.2, "end": "2026-06-02"},
                        {"x": 101.3, "y": 99.8, "end": "2026-06-03"},
                    ],
                    "stock_intent": {"quadrant": "WEAKENING", "dx1": -0.7, "dy1": -0.4},
                },
            },
            {
                "symbol": "ETHUSDT",
                "display_symbol": "ETHUSD",
                "market": "Crypto",
                "timeframe": "D1",
                "rrg": {
                    "benchmark": "$ONE",
                    "sector": "Crypto",
                    "latest": {"x": 100.8, "y": 100.5},
                    "rrg_series": [
                        {"x": 99.4, "y": 99.7, "end": "2026-06-01"},
                        {"x": 100.0, "y": 100.1, "end": "2026-06-02"},
                        {"x": 100.8, "y": 100.5, "end": "2026-06-03"},
                    ],
                    "stock_intent": {"quadrant": "LEADING", "dx1": 0.8, "dy1": 0.4},
                },
            },
        ]
    }
    results_path = tmp_path / "results.json"
    results_path.write_text(json.dumps(payload))

    report_path = write_html_report(results_path, tmp_path / "index.html")
    html = report_path.read_text()

    all_chart_start = html.index('data-rrg-market="all"')
    crypto_chart_start = html.index('data-rrg-market="Crypto"')
    all_chart_html = html[all_chart_start:crypto_chart_start]
    assert "SPY" in all_chart_html
    assert "BTCUSD" in all_chart_html
    assert "ETHUSD" in all_chart_html
    assert 'data-rrg-market="Crypto"' in html
    crypto_chart_start = html.index('data-rrg-market="Crypto"')
    crypto_chart_end = html.index("</svg>", crypto_chart_start)
    crypto_chart_html = html[crypto_chart_start:crypto_chart_end]
    assert "BTCUSD" in crypto_chart_html
    assert "ETHUSD" in crypto_chart_html
    assert "SOLUSDT" not in crypto_chart_html
    assert 'id="rrgChartMode"' in html
    assert "function updateRrgOverview" in html
    assert "updateRrgOverview(market);" in html
    assert "marker-end=" in html
    assert 'class="rrg-tail rrg-direction-head"' in html
    assert html.index('class="rrg-tail rrg-history-tail"') < html.index('class="rrg-tail rrg-direction-head"')


def test_report_uses_full_width_chart_layout_without_right_side_panel(tmp_path: Path) -> None:
    cfg = make_config()
    candles = make_series([20, 12, 6], current_close=96, late_volume=80_000)
    evidence = detect_vcp(candles, cfg)
    symbol = SymbolSpec(
        symbol="MSFT",
        market="US stock",
        tradingview_symbol="NASDAQ:MSFT",
        csv_path=tmp_path / "msft.csv",
    )
    chart_path = render_chart(ScanResult(symbol=symbol, timeframe="D1", evidence=evidence), candles, tmp_path / "charts", cfg)
    row = ScanResult(symbol=symbol, timeframe="D1", evidence=evidence, chart_path=str(chart_path)).to_json()
    payload = result_payload([row], [], {"timeframe": "D1"})
    results_path = tmp_path / "results.json"
    results_path.write_text(json.dumps(payload))

    report_path = write_html_report(results_path, tmp_path / "index.html")
    html = report_path.read_text()

    assert 'class="side-panel"' not in html
    assert "Setup Distribution" not in html
    assert ".layout { display: block;" in html
    assert ".card-content {\n      display: block;" in html


def test_chart_x_axis_uses_trading_sessions_without_weekend_gap() -> None:
    candles = [
        Candle(datetime=datetime(2026, 5, 1), open=10, high=11, low=9, close=10.5, volume=100),
        Candle(datetime=datetime(2026, 5, 4), open=10.5, high=12, low=10, close=11.5, volume=120),
        Candle(datetime=datetime(2026, 5, 5), open=11.5, high=12, low=11, close=11.8, volume=110),
    ]

    positions = _session_positions(candles)
    formatter = _date_formatter("D1", candles)

    assert positions == [0.0, 1.0, 2.0]
    assert formatter(0, 0) == "2026-05-01"
    assert formatter(1, 1) == "2026-05-04"
    assert formatter(2, 2) == "2026-05-05"


def test_tiny_price_chart_uses_adaptive_candle_body_and_labels(tmp_path: Path) -> None:
    candles = [
        Candle(
            datetime=datetime(2026, 5, 1) + timedelta(days=day - 1),
            open=0.00001000 + day * 0.00000002,
            high=0.00001060 + day * 0.00000002,
            low=0.00000970 + day * 0.00000002,
            close=0.00001015 + day * 0.00000002,
            volume=1_000_000 + day * 10_000,
        )
        for day in range(1, 35)
    ]
    cfg = make_config()
    evidence = replace(
        detect_vcp(make_series([20, 12, 6], current_close=96, late_volume=80_000), cfg),
        pivot=0.000011,
        current_close=candles[-1].close,
        contractions=[],
    )
    symbol = SymbolSpec(
        symbol="SHIBUSDT",
        market="Crypto",
        tradingview_symbol="BINANCE:SHIBUSDT",
        csv_path=tmp_path / "shib.csv",
    )
    result = ScanResult(symbol=symbol, timeframe="D1", evidence=evidence)

    body_floor = _minimum_body_height(candles)
    chart_path = render_chart(result, candles, tmp_path / "charts", cfg)

    assert body_floor < candles[-1].close * 0.01
    assert _price_label(candles[-1].close) != "0.00"
    assert chart_path.exists()
    assert chart_path.stat().st_size > 0


def test_combined_report_merges_multiple_results_and_adds_filters(tmp_path: Path) -> None:
    cfg = make_config()
    candles = make_series([20, 12, 6], current_close=96, late_volume=80_000)
    evidence = detect_vcp(candles, cfg)
    symbol = SymbolSpec(
        symbol="AAPL",
        market="US stock",
        tradingview_symbol="NASDAQ:AAPL",
        csv_path=tmp_path / "aapl.csv",
    )
    vcp_result = ScanResult(symbol=symbol, timeframe="D1", evidence=evidence, technique="minervini-vcp", setup="all")
    ema_result = ScanResult(
        symbol=symbol,
        timeframe="D1",
        evidence=evidence,
        technique="experimental-ema21-compression",
        setup="all",
    )
    first_payload = result_payload([vcp_result.to_json()], [], {"timeframe": "D1", "technique": "minervini-vcp"})
    second_payload = result_payload(
        [ema_result.to_json()],
        [],
        {"timeframe": "D1", "technique": "experimental-ema21-compression"},
    )
    first_path = tmp_path / "vcp.json"
    second_path = tmp_path / "ema.json"
    first_path.write_text(json.dumps(first_payload))
    second_path.write_text(json.dumps(second_payload))

    report_path = write_combined_html_report([first_path, second_path], tmp_path / "combined.html")
    html = report_path.read_text()

    assert "AAPL" in html
    assert "experimental-ema21-compression" in html
    assert "minervini-vcp" in html
    assert 'id="techniqueFilter"' in html
    assert 'id="setupFilter"' in html
    assert html.count('data-status="qualified"') == 2


def test_report_adds_symbol_dedup_filter_mode(tmp_path: Path) -> None:
    first = _candidate("AAPL", "bb", 81, "WAITING")
    second = _candidate("AAPL", "sb", 88, "WAITING")
    third = _candidate("MSFT", "bb", 82, "WAITING")
    for row in (first, second, third):
        row["evidence"]["distance_to_pivot_pct"] = 15
    payload = result_payload([first, second, third], [], {"timeframe": "D1", "technique": "nhathoai"})
    results_path = tmp_path / "results.json"
    results_path.write_text(json.dumps(payload))

    report_path = write_html_report(results_path, tmp_path / "index.html")
    html = report_path.read_text()

    assert 'id="dedupFilter"' in html
    assert '<option value="off">All pattern matches</option>' in html
    assert '<option value="symbol">One chart per symbol</option>' in html
    assert html.count('data-symbol="AAPL"') == 2
    assert html.count('data-symbol="MSFT"') == 1
    assert "function dedupRank(node)" in html
    assert "const selectedDedupCards = new Set();" in html
    assert "dedupFilter.addEventListener('change', applyFilters);" in html


def test_combined_results_preserve_market_rrg_representatives() -> None:
    unavailable_spy = _overview_representative("SPY", "US stock", None)
    available_spy = _overview_representative("SPY", "US stock", "LEADING")
    btc = _overview_representative("BTCUSDT", "Crypto", "LEADING", display_symbol="BTCUSD")
    eth = _overview_representative("ETHUSDT", "Crypto", None, display_symbol="ETHUSD")
    first = result_payload([], [], {"timeframe": "D1"})
    first["rrg_reference"] = {
        "enabled": True,
        "status": "attached",
        "attached_count": 2,
        "errors": ["temporary provider warning"],
        "market_representatives": [unavailable_spy, btc],
    }
    second = result_payload([], [], {"timeframe": "D1"})
    second["rrg_reference"] = {
        "enabled": True,
        "status": "attached",
        "attached_count": 1,
        "errors": ["temporary provider warning", "second warning"],
        "market_representatives": [available_spy, eth],
    }

    combined = report._combined_payload([first, second], ["first.json", "second.json"])
    reference = combined["rrg_reference"]
    representatives = {
        (row["market"], row["symbol"]): row
        for row in reference["market_representatives"]
    }

    assert list(representatives) == [
        ("Crypto", "BTCUSDT"),
        ("Crypto", "ETHUSDT"),
        ("US stock", "SPY"),
    ]
    assert representatives[("US stock", "SPY")]["rrg"]["stock_intent"]["quadrant"] == "LEADING"
    assert representatives[("Crypto", "ETHUSDT")]["rrg"] == {}
    assert reference["attached_count"] == 3
    assert reference["errors"] == ["temporary provider warning", "second warning"]


def test_combined_results_preserve_review_rrg_references(tmp_path: Path) -> None:
    review_row = _candidate("ATOMUSDT", "irb", 60, "rejected")
    review_row.update(
        {
            "market": "Crypto",
            "tradingview_symbol": "BINANCE:ATOMUSDT.P",
            "csv_path": "ccxt:ATOMUSDT",
            "chart_path": str(tmp_path / "crypto" / "charts" / "atomusdt.jpg"),
        }
    )
    review_row["evidence"].update(
        {
            "qualified": False,
            "pivot": 2.19,
            "current_close": 2.105,
            "distance_to_pivot_pct": 3.88,
            "reasons": ["Pattern: IRB", "Direction: Long"],
            "failures": ["Inner block break is not triggered or close enough"],
        }
    )
    payload = result_payload([], [review_row], {"timeframe": "D1", "technique": "nhathoai"})
    payload["review_setups"][0]["rrg"] = {
        "benchmark": "$ONE",
        "sector": "Crypto",
        "rrg_chart_path": str(tmp_path / "crypto" / "rrg-reference" / "atomusdt-rrg-proof.jpg"),
        "stock_intent": {"quadrant": "IMPROVING", "dx1": 0.4, "dy1": 0.6},
        "confidence": {"label": "RRG Early Reference", "tone": "early", "blocks_pattern": False},
    }
    first_path = tmp_path / "crypto" / "results.json"
    first_path.parent.mkdir(parents=True)
    first_path.write_text(json.dumps(payload))

    combined_results = write_combined_results_json([first_path], tmp_path / "combined" / "results.json")
    combined_payload = json.loads(combined_results.read_text())

    assert combined_payload["review_setups"][0]["rrg"]["rrg_chart_path"].endswith("atomusdt-rrg-proof.jpg")


def test_combined_results_can_materialize_shard_assets(tmp_path: Path) -> None:
    shard_dir = tmp_path / "public" / "d1-shards" / "d1-shard-crypto"
    chart_path = shard_dir / "charts" / "atomusdt.jpg"
    preview_path = shard_dir / "charts" / "preview" / "atomusdt.jpg"
    rrg_path = shard_dir / "rrg-reference" / "atomusdt-rrg-proof.jpg"
    chart_path.parent.mkdir(parents=True)
    preview_path.parent.mkdir(parents=True)
    rrg_path.parent.mkdir(parents=True)
    chart_path.write_bytes(b"full chart")
    preview_path.write_bytes(b"preview chart")
    rrg_path.write_bytes(b"rrg chart")

    row = _candidate("ATOMUSDT", "irb", 60, "WAITING")
    row.update({"market": "Crypto", "chart_path": str(chart_path)})
    row["rrg"] = {
        "benchmark": "$ONE",
        "sector": "Crypto",
        "rrg_chart_path": str(rrg_path),
        "stock_intent": {"quadrant": "IMPROVING", "dx1": 0.4, "dy1": 0.6},
        "confidence": {"label": "RRG Early Reference", "tone": "early", "blocks_pattern": False},
    }
    source_results = shard_dir / "results.json"
    source_results.write_text(json.dumps(result_payload([row], [], {"timeframe": "D1"})))

    combined_results = write_combined_results_json(
        [source_results],
        tmp_path / "public" / "d1" / "results.json",
        copy_assets=True,
        asset_root=tmp_path / "public" / "d1",
    )
    combined_payload = json.loads(combined_results.read_text())
    chart_hash = hashlib.sha256(b"full chart").hexdigest()[:12]
    rrg_hash = hashlib.sha256(b"rrg chart").hexdigest()[:12]
    copied_chart = (
        tmp_path / "public" / "d1" / "assets" / "d1-shard-crypto" / "charts" / f"atomusdt.{chart_hash}.jpg"
    )
    copied_preview = copied_chart.parent / "preview" / copied_chart.name
    copied_rrg = (
        tmp_path
        / "public"
        / "d1"
        / "assets"
        / "d1-shard-crypto"
        / "rrg-reference"
        / f"atomusdt-rrg-proof.{rrg_hash}.jpg"
    )

    assert copied_chart.exists()
    assert copied_preview.exists()
    assert copied_rrg.exists()
    assert combined_payload["candidates"][0]["chart_path"] == str(copied_chart)
    assert combined_payload["candidates"][0]["rrg"]["rrg_chart_path"] == str(copied_rrg)


def test_materialized_asset_url_changes_when_chart_content_changes(tmp_path: Path) -> None:
    shard_dir = tmp_path / "public" / "d1-shards" / "d1-shard-us-stock"
    chart_path = shard_dir / "charts" / "AAPL.jpg"
    preview_path = shard_dir / "charts" / "preview" / "AAPL.jpg"
    chart_path.parent.mkdir(parents=True)
    preview_path.parent.mkdir(parents=True)
    chart_path.write_bytes(b"old chart")
    preview_path.write_bytes(b"old preview")
    row = _candidate("AAPL", "dd", 84, "WAITING")
    row["chart_path"] = str(chart_path)
    source_path = shard_dir / "results.json"
    source_path.write_text(json.dumps(result_payload([row], [], {"timeframe": "D1"})))

    first_path = write_combined_results_json(
        [source_path], tmp_path / "first" / "results.json", copy_assets=True, asset_root=tmp_path / "first"
    )
    first_url = json.loads(first_path.read_text())["candidates"][0]["chart_path"]

    chart_path.write_bytes(b"new chart")
    preview_path.write_bytes(b"new preview")
    second_path = write_combined_results_json(
        [source_path], tmp_path / "second" / "results.json", copy_assets=True, asset_root=tmp_path / "second"
    )
    second_url = json.loads(second_path.read_text())["candidates"][0]["chart_path"]

    assert first_url != second_url
    assert "?" not in first_url
    assert Path(first_url).exists()
    assert Path(second_url).exists()


def test_materialized_assets_publish_full_candidates_and_preview_only_reviews(tmp_path: Path) -> None:
    shard_dir = tmp_path / "public" / "d1-shards" / "d1-shard-crypto"

    def chart_files(name: str, content: bytes) -> Path:
        chart_path = shard_dir / "charts" / f"{name}.jpg"
        preview_path = chart_path.parent / "preview" / chart_path.name
        chart_path.parent.mkdir(parents=True, exist_ok=True)
        preview_path.parent.mkdir(parents=True, exist_ok=True)
        chart_path.write_bytes(content)
        preview_path.write_bytes(b"preview " + content)
        return chart_path

    full_chart = chart_files("full", b"full chart")
    compact_chart = chart_files("compact", b"compact chart")
    unused_chart = chart_files("unused", b"unused chart")
    compact_rrg = shard_dir / "rrg-reference" / "compact-rrg.jpg"
    compact_rrg.parent.mkdir(parents=True)
    compact_rrg.write_bytes(b"compact rrg")

    candidate = _candidate("FULL", "dd", 90, "WAITING")
    candidate["chart_path"] = str(full_chart)
    reviews = [_candidate(f"SYM{index}", "dd", 60, "FAILED") for index in range(REVIEW_FULL_CARD_LIMIT + 1)]
    reviews[-1]["chart_path"] = str(compact_chart)
    reviews[-1]["rrg"] = {"rrg_chart_path": str(compact_rrg)}
    unused = _candidate("UNUSED", "dd", 60, "FAILED")
    unused["chart_path"] = str(unused_chart)
    payload = result_payload([candidate], [], {"timeframe": "D1"})
    payload["review_setups"] = reviews
    payload["rejected"] = [unused]

    output_dir = tmp_path / "public" / "d1"
    materialize_combined_assets(payload, output_dir)

    full_hash = hashlib.sha256(b"full chart").hexdigest()[:12]
    compact_hash = hashlib.sha256(b"compact chart").hexdigest()[:12]
    full_destination = output_dir / "assets" / "d1-shard-crypto" / "charts" / f"full.{full_hash}.jpg"
    compact_full_destination = (
        output_dir / "assets" / "d1-shard-crypto" / "charts" / f"compact.{compact_hash}.jpg"
    )
    compact_preview_destination = compact_full_destination.parent / "preview" / compact_full_destination.name

    assert full_destination.exists()
    assert (full_destination.parent / "preview" / full_destination.name).exists()
    assert payload["candidates"][0]["chart_path"] == str(full_destination)
    assert not compact_full_destination.exists()
    assert compact_preview_destination.exists()
    assert compact_preview_destination.read_bytes() == b"preview compact chart"
    assert payload["review_setups"][-1]["chart_path"] == str(compact_preview_destination)
    assert Path(payload["review_setups"][-1]["rrg"]["rrg_chart_path"]).exists()
    assert payload["rejected"][0]["chart_path"] == ""


def test_validate_published_site_checks_html_and_results_assets(tmp_path: Path) -> None:
    site_root = tmp_path / "public"
    report_dir = site_root / "d1"
    asset_path = report_dir / "assets" / "chart.abc123.jpg"
    asset_path.parent.mkdir(parents=True)
    asset_path.write_bytes(b"preview")
    (report_dir / "index.html").write_text(
        '<a href="assets/chart.abc123.jpg"><img data-src="/d1/assets/chart.abc123.jpg"></a>'
    )
    (report_dir / "results.json").write_text(
        json.dumps({"review_setups": [{"chart_path": "public/d1/assets/chart.abc123.jpg"}]})
    )

    expected_size = sum(path.stat().st_size for path in site_root.rglob("*") if path.is_file())
    summary = validate_published_site(site_root)

    assert summary == {"total_bytes": expected_size, "checked_assets": 1}


def test_validate_published_site_rejects_missing_asset(tmp_path: Path) -> None:
    site_root = tmp_path / "public"
    report_dir = site_root / "d1"
    report_dir.mkdir(parents=True)
    (report_dir / "index.html").write_text('<img data-src="assets/missing.jpg">')

    with pytest.raises(ValueError, match=r"1 missing asset"):
        validate_published_site(site_root)


def test_validate_published_site_rejects_oversized_site(tmp_path: Path) -> None:
    site_root = tmp_path / "public"
    site_root.mkdir()
    (site_root / "index.html").write_bytes(b"12345")

    with pytest.raises(ValueError, match=r"5 bytes; limit is 4 bytes"):
        validate_published_site(site_root, max_bytes=4)


def test_validate_published_site_rejects_asset_path_outside_site(tmp_path: Path) -> None:
    site_root = tmp_path / "public"
    report_dir = site_root / "d1"
    report_dir.mkdir(parents=True)
    outside_asset = tmp_path / "outside.jpg"
    outside_asset.write_bytes(b"outside")
    (report_dir / "results.json").write_text(json.dumps({"chart_path": str(outside_asset)}))

    with pytest.raises(ValueError, match=r"escapes the published site"):
        validate_published_site(site_root)


def test_combined_output_publishes_a_loadable_compact_review_preview(tmp_path: Path) -> None:
    shard_dir = tmp_path / "source" / "d1-shards" / "d1-shard-0"
    chart_path = shard_dir / "charts" / "compact.png"
    preview_path = chart_path.parent / "preview" / chart_path.name
    preview_path.parent.mkdir(parents=True)
    image_bytes = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    )
    chart_path.write_bytes(image_bytes)
    preview_path.write_bytes(image_bytes)
    rrg_path = shard_dir / "rrg-reference" / "compact-rrg.png"
    rrg_path.parent.mkdir(parents=True)
    rrg_path.write_bytes(image_bytes)

    reviews = []
    for index in range(REVIEW_FULL_CARD_LIMIT + 1):
        review = _candidate(f"SYM{index}", "dd", 60, "FAILED")
        review["review_score"] = REVIEW_FULL_CARD_LIMIT - index
        reviews.append(review)
    reviews[-1]["chart_path"] = str(chart_path)
    reviews[-1]["rrg"] = {
        "benchmark": "$ONE",
        "sector": "Crypto",
        "rrg_chart_path": str(rrg_path),
        "stock_intent": {"quadrant": "IMPROVING", "dx1": 0.4, "dy1": 0.6},
        "confidence": {"label": "RRG Early Reference", "note": "Reference only."},
    }
    payload = result_payload([], [], {"timeframe": "D1"})
    payload["review_setups"] = reviews
    shard_results = shard_dir / "results.json"
    shard_results.write_text(json.dumps(payload))

    site_root = tmp_path / "public"
    report_dir = site_root / "d1"
    html_path, results_path = write_combined_outputs(
        [shard_results],
        report_dir / "index.html",
        report_dir / "results.json",
        copy_assets=True,
    )

    chart_hash = hashlib.sha256(image_bytes).hexdigest()[:12]
    published_preview = report_dir / "assets" / "d1-shard-0" / "charts" / "preview" / f"compact.{chart_hash}.png"
    published_full = published_preview.parent.parent / published_preview.name
    published_rrg = (
        report_dir / "assets" / "d1-shard-0" / "rrg-reference" / f"compact-rrg.{chart_hash}.png"
    )
    html = html_path.read_text()
    published_payload = json.loads(results_path.read_text())

    assert published_preview.read_bytes() == image_bytes
    assert not published_full.exists()
    assert published_rrg.read_bytes() == image_bytes
    assert f'data-src="assets/d1-shard-0/charts/preview/{published_preview.name}"' in html
    assert f'data-src="assets/d1-shard-0/rrg-reference/{published_rrg.name}"' in html
    assert 'class="compact-review-charts"' in html
    assert "Lifecycle Pattern" in html
    assert "RRG Confidence" in html
    assert "RRG Early Reference" in html
    assert "Open pattern chart" in html
    assert "Open RRG chart" in html
    assert 'data-lazy-details="true"' in html
    assert "Detected structure:" in html
    assert "Why it is not qualified:" in html
    assert Path(published_payload["review_setups"][-1]["chart_path"]) == published_preview
    assert Path(published_payload["review_setups"][-1]["rrg"]["rrg_chart_path"]) == published_rrg
    assert validate_published_site(site_root)["checked_assets"] == 2


def test_report_keeps_every_review_filterable_and_compacts_only_heavy_content(tmp_path: Path) -> None:
    reviews = []
    for index in range(REVIEW_FULL_CARD_LIMIT + 25):
        row = _candidate(f"SYM{index}", "dd", 60, "FAILED")
        row["review_score"] = 60 - (index / 1000)
        reviews.append(row)
    chart_path = tmp_path / "assets" / "charts" / "SYM324.hash.jpg"
    preview_path = chart_path.parent / "preview" / chart_path.name
    chart_path.parent.mkdir(parents=True)
    preview_path.parent.mkdir(parents=True)
    chart_path.write_bytes(b"full chart")
    preview_path.write_bytes(b"preview chart")
    reviews[-1]["chart_path"] = str(chart_path)
    rrg_path = tmp_path / "assets" / "rrg-reference" / "SYM324-rrg.hash.jpg"
    rrg_path.parent.mkdir(parents=True)
    rrg_path.write_bytes(b"rrg chart")
    reviews[-1]["rrg"] = {
        "benchmark": "SPY",
        "sector": "Technology",
        "rrg_chart_path": str(rrg_path),
        "stock_intent": {"quadrant": "LEADING", "dx1": 0.7, "dy1": 0.3},
        "confidence": {"label": "RRG Confirmed Reference", "note": "Reference only."},
    }
    reviews[-1]["direction_authority"] = {
        "decision_label": "Watch long only",
        "bias": "WATCH LONG",
        "phase": "Accumulation",
        "confidence": 75,
        "trend_score": 45,
        "momentum_score": 55,
        "trade_filter": "Block shorts",
        "reasons": ["Trend is improving"],
    }
    reviews[-1]["lower_timeframe_reviews"] = [
        {
            "timeframe": "H4",
            "technique": "nhathoai",
            "setup": "dd",
            "status": "WATCH",
            "score": 70,
            "trigger_level": 101,
            "current_price": 99,
            "distance_to_pivot_pct": 2,
            "volume_label": "Volume contracted",
            "volume_detail": "Lower-timeframe volume remains constructive.",
        }
    ]
    payload = result_payload([], [], {"timeframe": "D1"})
    payload["review_setups"] = reviews
    results_path = tmp_path / "results.json"
    results_path.write_text(json.dumps(payload))

    report_path = write_html_report(results_path, tmp_path / "index.html")
    html = report_path.read_text()

    assert html.count('data-status="review"') == len(reviews)
    assert html.count('class="near result-card compact-review"') == len(reviews) - REVIEW_FULL_CARD_LIMIT
    assert f"The first {REVIEW_FULL_CARD_LIMIT:,} reviews use detailed inline chart cards" in html
    assert "Every review remains searchable and filterable" in html
    assert 'href="results.json"' in html
    for index in range(len(reviews)):
        assert f'data-symbol="SYM{index}"' in html
    assert (
        'class="near result-card compact-review" data-filterable="true" data-status="review" '
        'data-symbol="SYM324" data-timeframe="D1" data-market="US stock" '
        'data-technique="nhathoai" data-setup="dd" data-direction="long"'
    ) in html
    assert 'href="assets/charts/SYM324.hash.jpg"' in html
    assert 'class="compact-review-charts"' in html
    assert 'data-src="assets/charts/preview/SYM324.hash.jpg"' in html
    assert 'data-src="assets/rrg-reference/SYM324-rrg.hash.jpg"' in html
    assert "Lifecycle Pattern" in html
    assert "RRG Confidence" in html
    assert "RRG Confirmed Reference" in html
    assert "Open pattern chart" in html
    assert "Open RRG chart" in html
    assert "Full review details" in html
    assert "Detected structure:" in html
    assert "Why it is not qualified:" in html
    assert "Direction authority:" in html
    assert "Watch long only" in html
    assert "Review lower timeframe" in html
    assert "Volume contracted" in html
    assert 'loading="lazy" decoding="async"' in html
    assert "content-visibility: auto" in html


def test_compact_review_renders_rrg_chart_even_without_pattern_chart(tmp_path: Path) -> None:
    reviews = [_candidate(f"SYM{index}", "dd", 60, "FAILED") for index in range(REVIEW_FULL_CARD_LIMIT + 1)]
    rrg_path = tmp_path / "assets" / "rrg-only.jpg"
    rrg_path.parent.mkdir()
    rrg_path.write_bytes(b"rrg chart")
    reviews[-1]["rrg"] = {
        "rrg_chart_path": str(rrg_path),
        "confidence": {"label": "RRG Only Reference"},
    }
    payload = result_payload([], [], {"timeframe": "D1"})
    payload["review_setups"] = reviews
    results_path = tmp_path / "results.json"
    results_path.write_text(json.dumps(payload))

    html = write_html_report(results_path, tmp_path / "index.html").read_text()
    card_html = html.split('data-symbol="SYM300"', 1)[1].split("</article>", 1)[0]

    assert "RRG Confidence" in card_html
    assert "RRG Only Reference" in card_html
    assert 'data-src="assets/rrg-only.jpg"' in card_html
    assert "Open RRG chart" in card_html


def test_site_index_is_lightweight_and_links_timeframe_reports(tmp_path: Path) -> None:
    inputs = []
    for timeframe in ("D1", "H4"):
        candidate = _candidate("AAPL", "dd", 84, "WAITING")
        candidate["timeframe"] = timeframe
        candidate["data_as_of"] = "2026-08-07T00:00:00+00:00"
        payload = result_payload([candidate], [], {"timeframe": timeframe})
        path = tmp_path / timeframe.lower() / "results.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(payload))
        inputs.append(path)

    output_path = write_site_index(inputs, tmp_path / "index.html")
    html = output_path.read_text()

    assert 'href="d1/"' in html
    assert 'href="h4/"' in html
    assert "Data as of 2026-08-07T00:00:00+00:00" in html
    assert len(html.encode()) < 20_000


def test_report_exposes_per_market_freshness_and_stale_symbol_warning(tmp_path: Path) -> None:
    aapl = _candidate("AAPL", "bb", 84, "WAITING")
    ea = _candidate("EA", "bb", 78, "WAITING")
    btc = _candidate("BTCUSDT", "bb", 82, "WAITING")
    btc["market"] = "Crypto"
    btc["tradingview_symbol"] = "BINANCE:BTCUSDT"
    aapl["data_as_of"] = "2026-08-24T00:00:00+00:00"
    ea["data_as_of"] = "2026-08-10T00:00:00+00:00"
    btc["data_as_of"] = "2026-08-24T12:00:00+00:00"

    payload = result_payload([aapl, btc], [ea], {"timeframe": "D1"})
    results_path = tmp_path / "results.json"
    results_path.write_text(json.dumps(payload))
    html = write_html_report(results_path, tmp_path / "index.html").read_text()

    assert payload["data_as_of_by_market"] == {
        "Crypto": "2026-08-24T12:00:00+00:00",
        "US stock": "2026-08-24T00:00:00+00:00",
    }
    assert [warning["symbol"] for warning in payload["data_warnings_by_market"]["US stock"]] == ["EA"]
    assert "US stock: 2026-08-24T00:00:00+00:00 · 1 stale" in html
    assert "EA data ends at 2026-08-10T00:00:00+00:00; US stock peers reach 2026-08-24T00:00:00+00:00." in html


def test_combined_report_links_h4_volume_confirmation_to_d1_near_trigger(tmp_path: Path) -> None:
    d1_candidate = _candidate("AAPL", "bb", 84, "WAITING")
    h4_candidate = _candidate("AAPL", "compression", 88, "TRIGGERED")
    h4_candidate["timeframe"] = "H4"
    h4_candidate["chart_path"] = str(tmp_path / "h4-aapl.png")
    h4_candidate["evidence"]["current_close"] = 101
    h4_candidate["evidence"]["reasons"].append(
        "Trigger volume confirmed: latest candle volume 150,000 is 1.50x the previous 5-candle average"
    )

    d1_payload = result_payload([d1_candidate], [], {"timeframe": "D1", "technique": "nhathoai", "setup": "all"})
    h4_payload = result_payload([h4_candidate], [], {"timeframe": "H4", "technique": "nhathoai", "setup": "all"})
    d1_path = tmp_path / "d1.json"
    h4_path = tmp_path / "h4.json"
    d1_path.write_text(json.dumps(d1_payload))
    h4_path.write_text(json.dumps(h4_payload))

    report_path = write_combined_html_report([d1_path, h4_path], tmp_path / "combined.html")
    html = report_path.read_text()

    assert "Review lower timeframe" in html
    assert "Near break + H4 volume" in html
    assert "H4 nhathoai / compression is triggered and latest candle has confirmed volume" in html
    assert "Use this lower-timeframe chart for manual review only" in html


def test_combined_report_does_not_link_h4_review_far_from_d1_trigger(tmp_path: Path) -> None:
    d1_candidate = _candidate("AAPL", "bb", 84, "WAITING")
    h4_candidate = _candidate("AAPL", "compression", 88, "TRIGGERED")
    h4_candidate["timeframe"] = "H4"
    h4_candidate["chart_path"] = str(tmp_path / "h4-aapl.png")
    h4_candidate["evidence"]["pivot"] = 150
    h4_candidate["evidence"]["current_close"] = 151
    h4_candidate["evidence"]["reasons"].append(
        "Trigger volume confirmed: latest candle volume 150,000 is 1.50x the previous 5-candle average"
    )

    d1_payload = result_payload([d1_candidate], [], {"timeframe": "D1", "technique": "nhathoai", "setup": "all"})
    h4_payload = result_payload([h4_candidate], [], {"timeframe": "H4", "technique": "nhathoai", "setup": "all"})
    d1_path = tmp_path / "d1.json"
    h4_path = tmp_path / "h4.json"
    d1_path.write_text(json.dumps(d1_payload))
    h4_path.write_text(json.dumps(h4_payload))

    report_path = write_combined_html_report([d1_path, h4_path], tmp_path / "combined.html")
    html = report_path.read_text()

    assert "Near break + H4 volume" not in html
    assert "Use this lower-timeframe chart for manual review only" not in html


def test_report_renders_not_configured_setup_rows_for_filtering(tmp_path: Path) -> None:
    symbol = SymbolSpec(
        symbol="AAPL",
        market="US stock",
        tradingview_symbol="NASDAQ:AAPL",
        csv_path=tmp_path / "aapl.csv",
    )
    evidence = detect_vcp(make_series([20, 12, 6], current_close=96, late_volume=80_000), make_config())
    not_configured_result = ScanResult(
        symbol=symbol,
        timeframe="D1",
        evidence=type(evidence)(
            qualified=False,
            status="not_configured",
            score=0.0,
            pivot=None,
            current_close=None,
            distance_to_pivot_pct=None,
            contractions=[],
            reasons=[],
            failures=["Nhật Hoài RB is not configured yet."],
        ),
        technique="nhathoai",
        setup="rb",
    )
    payload = result_payload([], [not_configured_result.to_json()], {"timeframe": "D1", "technique": "nhathoai"})
    results_path = tmp_path / "results.json"
    results_path.write_text(json.dumps(payload))

    report_path = write_html_report(results_path, tmp_path / "index.html")
    html = report_path.read_text()

    assert '<option value="not_configured">Not configured</option>' in html
    assert 'data-status="not_configured"' in html
    assert 'data-setup="rb"' in html


def test_report_renders_near_break_warning_filter(tmp_path: Path) -> None:
    waiting_candidate = _candidate("AAPL", "dd", 84, "WAITING")
    triggered_candidate = _candidate("MSFT", "bb", 88, "TRIGGERED")
    payload = result_payload(
        [waiting_candidate, triggered_candidate],
        [],
        {"timeframe": "D1", "technique": "nhathoai", "setup": "all"},
    )
    results_path = tmp_path / "results.json"
    results_path.write_text(json.dumps(payload))

    report_path = write_html_report(results_path, tmp_path / "index.html")
    html = report_path.read_text()

    assert len(payload["trigger_warnings"]) == 2
    assert "Near Break / Trigger Warnings" in html
    assert '<option value="warning">Near break warning</option>' in html
    assert 'data-status="warning"' in html
    assert "Near break" in html
    assert "Triggered" in html


def test_payload_keeps_structured_rejected_setups_for_lifecycle_review() -> None:
    filler_rows = []
    for index in range(25):
        filler = _candidate(f"FILL{index}", "bb", 79, "rejected")
        filler["evidence"]["qualified"] = False
        filler["evidence"]["reasons"] = [f"passed check {step}" for step in range(12)]
        filler["evidence"]["failures"] = ["strict failed"]
        filler_rows.append(filler)

    review_row = _candidate("ATOMUSDT", "irb", 60, "rejected")
    review_row.update(
        {
            "market": "Crypto",
            "tradingview_symbol": "BINANCE:ATOMUSDT.P",
            "csv_path": "ccxt:ATOMUSDT",
        }
    )
    review_row["evidence"].update(
        {
            "qualified": False,
            "pivot": 2.19,
            "current_close": 2.105,
            "distance_to_pivot_pct": 3.88,
            "reasons": [
                "Pattern: IRB",
                "Range description: 2026-04-21 -> 2026-05-19",
                "Upper range boundary: 2.235",
                "Lower range boundary: 1.763",
                "Inner buildup/block description: 2026-05-20 -> 2026-05-23; area 1.979 - 2.19",
                "Trigger level: 2.19",
                "Stop-loss area: 1.979",
            ],
            "failures": [
                "Status: REJECT",
                "Inner block break is not triggered or close enough",
                "Risk/reward to boundary is poor",
            ],
        }
    )

    payload = result_payload([], filler_rows + [review_row], {"timeframe": "D1", "technique": "nhathoai"})

    assert all(item["symbol"] != "ATOMUSDT" for item in payload["near_matches"])
    assert any(item["symbol"] == "ATOMUSDT" and item["setup"] == "irb" for item in payload["review_setups"])


def test_payload_prioritizes_near_trigger_lifecycle_review_rows() -> None:
    filler_rows = []
    for index in range(260):
        filler = _candidate(f"FILL{index}", "compression", 95, "rejected")
        filler["evidence"].update(
            {
                "qualified": False,
                "pivot": 100,
                "current_close": 80,
                "distance_to_pivot_pct": 20,
                "reasons": ["Compression zone: 92 - 100", "Direction: Long"],
                "failures": ["Strict setup failed"],
            }
        )
        filler_rows.append(filler)

    review_row = _candidate("ATOMUSDT", "irb", 68, "rejected")
    review_row.update(
        {
            "market": "Crypto",
            "tradingview_symbol": "OKX:ATOMUSDT.P",
            "csv_path": "ccxt:ATOMUSDT",
        }
    )
    review_row["evidence"].update(
        {
            "qualified": False,
            "pivot": 2.189,
            "current_close": 2.126,
            "distance_to_pivot_pct": 2.878,
            "reasons": ["Pattern: IRB", "Direction: Long"],
            "failures": ["Status: REJECT", "Strict setup failed"],
        }
    )

    payload = result_payload([], filler_rows + [review_row], {"timeframe": "D1", "technique": "nhathoai"})

    assert any(item["symbol"] == "ATOMUSDT" and item["setup"] == "irb" for item in payload["review_setups"])


def test_report_renders_lifecycle_review_setups(tmp_path: Path) -> None:
    review_row = _candidate("ATOMUSDT", "irb", 60, "rejected")
    review_row.update(
        {
            "market": "Crypto",
            "tradingview_symbol": "BINANCE:ATOMUSDT.P",
            "csv_path": "ccxt:ATOMUSDT",
            "chart_path": str(tmp_path / "charts" / "ATOMUSDT.P_nhathoai_irb.png"),
        }
    )
    review_row["evidence"].update(
        {
            "qualified": False,
            "pivot": 2.19,
            "current_close": 2.105,
            "distance_to_pivot_pct": 3.88,
            "reasons": [
                "Pattern: IRB",
                "Range description: 2026-04-21 -> 2026-05-19",
                "Inner buildup/block description: 2026-05-20 -> 2026-05-23; area 1.979 - 2.19",
            ],
            "failures": ["Inner block break is not triggered or close enough"],
        }
    )
    payload = result_payload([], [review_row], {"timeframe": "D1", "technique": "nhathoai"})
    results_path = tmp_path / "results.json"
    results_path.write_text(json.dumps(payload))

    report_path = write_html_report(results_path, tmp_path / "index.html")
    html = report_path.read_text()

    assert "Continue Watching" in html
    assert 'data-status="review"' in html
    assert 'class="lazy-chart"' in html
    assert 'data-src="charts/ATOMUSDT.P_nhathoai_irb.png"' in html
    assert 'loading="lazy"' in html
    assert 'decoding="async"' in html
    assert "IntersectionObserver" in html
    assert "ATOMUSDT" in html
    assert "ATOMUSDT.P_nhathoai_irb.png" in html


def test_direction_filter_requires_matching_ema21_side(tmp_path: Path) -> None:
    long_row = _candidate("EA", "vcp", 83, "WAITING")
    long_row["ema_filter"] = {"side": "above", "period": 21, "close": 165, "ema": 160}
    short_row = _candidate("IBM", "sb", 62, "rejected")
    short_row["evidence"]["qualified"] = False
    short_row["evidence"]["reasons"] = ["Direction: Short", "Pattern: SB"]
    short_row["ema_filter"] = {"side": "below", "period": 21, "close": 280, "ema": 286}
    payload = result_payload([long_row], [short_row], {"timeframe": "D1", "technique": "nhathoai"})
    results_path = tmp_path / "results.json"
    results_path.write_text(json.dumps(payload))

    report_path = write_html_report(results_path, tmp_path / "index.html")
    html = report_path.read_text()

    assert 'data-symbol="EA"' in html
    assert 'data-symbol="IBM"' in html
    assert 'data-ema-side="above"' in html
    assert 'data-ema-side="below"' in html
    assert "const nodeEmaSide = node.dataset.emaSide || '';" in html
    assert "direction === 'long' && nodeEmaSide === 'above'" in html
    assert "direction === 'short' && nodeEmaSide === 'below'" in html
    assert "matchesDirection && matchesEmaSide" in html


def test_report_renders_rrg_reference_on_lifecycle_review_card(tmp_path: Path) -> None:
    review_row = _candidate("ATOMUSDT", "irb", 60, "rejected")
    review_row.update(
        {
            "market": "Crypto",
            "tradingview_symbol": "BINANCE:ATOMUSDT.P",
            "csv_path": "ccxt:ATOMUSDT",
            "chart_path": str(tmp_path / "charts" / "ATOMUSDT.P_nhathoai_irb.jpg"),
        }
    )
    review_row["evidence"].update(
        {
            "qualified": False,
            "pivot": 2.19,
            "current_close": 2.105,
            "distance_to_pivot_pct": 3.88,
            "reasons": ["Pattern: IRB", "Direction: Long"],
            "failures": ["Inner block break is not triggered or close enough"],
        }
    )
    rrg_path = tmp_path / "rrg-reference" / "atomusdt-rrg-proof.jpg"
    rrg_path.parent.mkdir(parents=True, exist_ok=True)
    rrg_path.write_bytes(b"fake jpg")
    payload = result_payload([], [review_row], {"timeframe": "D1", "technique": "nhathoai"})
    payload["review_setups"][0]["rrg"] = {
        "benchmark": "$ONE",
        "sector": "Crypto",
        "rrg_chart_path": str(rrg_path),
        "stock_intent": {"quadrant": "IMPROVING", "dx1": 0.4, "dy1": 0.6},
        "confidence": {"label": "RRG Early Reference", "tone": "early", "blocks_pattern": False},
    }
    results_path = tmp_path / "results.json"
    results_path.write_text(json.dumps(payload))

    report_path = write_html_report(results_path, tmp_path / "index.html")
    html = report_path.read_text()

    assert 'data-status="review"' in html
    assert "Lifecycle Pattern" in html
    assert "RRG Confidence" in html
    assert "RRG Early Reference" in html
    assert "atomusdt-rrg-proof.jpg" in html


def test_payload_includes_near_pivot_vcp_rejects_as_review_setups() -> None:
    review_row = _candidate("EA", "original-vcp", 20, "rejected")
    review_row.update(
        {
            "technique": "minervini-vcp",
            "setup": "original-vcp",
        }
    )
    review_row["evidence"].update(
        {
            "qualified": False,
            "score": 20,
            "pivot": 204.22,
            "current_close": 203.27,
            "distance_to_pivot_pct": 0.47,
            "reasons": [
                "Current close is 0.47% below pivot, inside entry watch zone",
                "Base depth is controlled at 3.8%",
            ],
            "failures": [
                "Prior uptrend is -1.7%, below 20.0%",
                "Found 0 valid contractions, need at least 2",
                "Volume dry-up cannot be confirmed",
            ],
        }
    )

    payload = result_payload([], [review_row], {"timeframe": "D1", "technique": "minervini-vcp"})

    assert any(item["symbol"] == "EA" and item["setup"] == "original-vcp" for item in payload["review_setups"])


def test_payload_includes_low_score_non_vcp_rejects_as_review_setups() -> None:
    review_row = _candidate("IBM", "sb", 22, "rejected")
    review_row.update(
        {
            "technique": "nhathoai",
            "setup": "sb",
        }
    )
    review_row["evidence"].update(
        {
            "qualified": False,
            "score": 22,
            "pivot": 202.5,
            "current_close": 203.2,
            "distance_to_pivot_pct": 0.35,
            "reasons": [
                "Pattern: SB",
                "Direction: Long",
                "First break trigger: waiting 0.35% from 202.5",
            ],
            "failures": [
                "Status is REJECT, not an active SB entry candidate",
                "Score 22 is below required SB threshold 80",
            ],
        }
    )

    payload = result_payload([], [review_row], {"timeframe": "D1", "technique": "nhathoai"})

    assert any(item["symbol"] == "IBM" and item["setup"] == "sb" for item in payload["review_setups"])


def test_payload_keeps_large_recall_first_review_queue() -> None:
    filler_rows = []
    for index in range(900):
        filler = _candidate(f"FILL{index}", "irb", 79, "rejected")
        filler["evidence"].update(
            {
                "qualified": False,
                "pivot": 100,
                "current_close": 99,
                "distance_to_pivot_pct": 1,
                "reasons": ["Pattern: IRB", "Trigger level: 100", "Stop-loss area: 96"],
                "failures": ["Strict setup failed"],
            }
        )
        filler_rows.append(filler)

    review_row = _candidate("EA", "original-vcp", 22, "rejected")
    review_row.update({"technique": "minervini-vcp", "setup": "original-vcp"})
    review_row["evidence"].update(
        {
            "qualified": False,
            "pivot": 204.22,
            "current_close": 203.27,
            "distance_to_pivot_pct": 0.47,
            "reasons": ["Current close is 0.47% below pivot, inside entry watch zone"],
            "failures": ["Strict VCP setup failed"],
        }
    )

    payload = result_payload([], filler_rows + [review_row], {"timeframe": "D1", "technique": "all-patterns"})

    assert any(item["symbol"] == "EA" and item["setup"] == "original-vcp" for item in payload["review_setups"])


def test_watchlist_change_tracking_marks_new_unchanged_and_dropped(tmp_path: Path) -> None:
    previous_candidate = _candidate("AAPL", "dd", 84, "WAITING")
    previous_payload = result_payload([previous_candidate], [], {"timeframe": "D1"})
    previous_path = tmp_path / "previous.json"
    previous_path.write_text(json.dumps(previous_payload))

    current_candidate = _candidate("AAPL", "dd", 84, "WAITING")
    new_candidate = _candidate("MSFT", "bb", 88, "TRIGGERED")
    current_payload = result_payload([current_candidate, new_candidate], [], {"timeframe": "D1"})

    apply_watchlist_changes(current_payload, previous_path)

    by_symbol = {item["symbol"]: item for item in current_payload["candidates"]}
    assert by_symbol["AAPL"]["watchlist_change"] == "UNCHANGED"
    assert by_symbol["MSFT"]["watchlist_change"] == "NEW"
    assert current_payload["watchlist_dropped"] == []
    assert current_payload["watchlist_changes"]["counts"]["NEW"] == 1

    next_payload = result_payload([new_candidate], [], {"timeframe": "D1"})
    apply_watchlist_changes(next_payload, previous_path)

    assert next_payload["watchlist_dropped"][0]["symbol"] == "AAPL"
    assert next_payload["watchlist_dropped"][0]["watchlist_change"] == "DROPPED"


def test_compact_watchlist_state_preserves_change_tracking_fields(tmp_path: Path) -> None:
    previous_candidate = _candidate("AAPL", "dd", 84, "WAITING")
    previous_candidate["large_unused_field"] = "x" * 10_000
    results_path = tmp_path / "results.json"
    results_path.write_text(json.dumps(result_payload([previous_candidate], [], {"timeframe": "D1"})))
    state_path = tmp_path / "state" / "previous.json"

    write_watchlist_state(results_path, state_path)

    state = json.loads(state_path.read_text())
    assert state["schema_version"] == 1
    assert state["candidates"][0]["symbol"] == "AAPL"
    assert state["candidates"][0]["evidence"] == {
        "status": "WAITING",
        "score": 84,
        "reasons": ["Direction: Long"],
        "failures": [],
    }
    assert "large_unused_field" not in state_path.read_text()

    current_payload = result_payload([_candidate("AAPL", "dd", 84, "WAITING")], [], {"timeframe": "D1"})
    apply_watchlist_changes(current_payload, state_path)
    assert current_payload["candidates"][0]["watchlist_change"] == "UNCHANGED"


def test_combined_d1_refreshes_only_the_main_rrg_overview(tmp_path: Path, monkeypatch) -> None:
    vn = _overview_representative("E1VFVN30", "Vietnam stock", "IMPROVING")
    vn["rrg"]["benchmark"] = "VNINDEX"
    btc = _overview_representative("BTCUSDT", "Crypto", "IMPROVING", display_symbol="BTCUSD")
    old_spy = _overview_representative("SPY", "US stock", "LEADING")
    old_spy["rrg"]["benchmark"] = "SPY"
    crypto = _candidate("BTCUSDT", "bb", 90, "WAITING")
    crypto.update(market="Crypto", timeframe="D1", rrg=btc["rrg"])
    stock = _candidate("AAPL", "bb", 90, "WAITING")
    stock.update(market="US stock", timeframe="D1", sector="Information Technology",
                 rrg=_overview_representative("AAPL", "US stock", "LEADING")["rrg"])
    payload = result_payload([crypto, stock], [], {"timeframe": "D1"})
    payload["rrg_reference"] = {"market_representatives": [vn, btc, old_spy]}
    dates = [datetime(2026, 8, 1).date() + timedelta(days=i) for i in range(30)]
    payload["sector_returns"] = {"US stock": {"Information Technology": {
        f"{a}/{b}": [0.004, 1] for a, b in zip(dates, dates[1:])
    }}}
    source = tmp_path / "shard.json"
    source.write_text(json.dumps(payload))
    compass = tmp_path / "compass.json"
    history = [{"date": day.isoformat(), "close": 100 + i**2} for i, day in enumerate(dates)]
    compass.write_text(json.dumps({
        "assets": {"US500": {"history": history}},
        "representative_close_history": {"XAUUSD": history, "DBC": history},
    }))

    forbidden = "<html>Forbidden " + "x" * 250
    requested_symbols = []

    def stockcharts_get(url, **kwargs):
        symbol = parse_qs(urlsplit(url).query)["s"][0]
        requested_symbols.append(symbol)
        response = Response()
        response.encoding = "utf-8"
        response.status_code = 403
        response._content = forbidden.encode("utf-8")
        if symbol == "SPY":
            response.status_code = 200
            response._content = json.dumps({"message": "success", "rrgdata": [
                {"end": "2026-08-28", "rrgdata": {"SPY": {"jdkratio": 101 + i, "jdkmom": 102}}}
                for i in range(4)
            ]}).encode("utf-8")
        elif symbol == "$BTCUSD":
            response.status_code = 200
            response._content = b'{"message":"success","rrgdata":[]}'
        return response

    session = MagicMock()
    session.__enter__.return_value.get.side_effect = stockcharts_get
    monkeypatch.setattr(rrg_market_overview.requests, "Session", lambda: session)
    monkeypatch.setattr(rrg_market_overview.time, "sleep", lambda _seconds: None)

    html_path = tmp_path / "d1" / "index.html"
    results_path = html_path.with_name("results.json")
    debug_path = tmp_path / "debug" / "stockcharts.json"
    write_combined_outputs(
        [source], html_path, results_path, sector_benchmarks_path=compass, stockcharts_debug_path=debug_path,
    )

    html = html_path.read_text()
    overview = html.split('data-rrg-market="all"', 1)[1].split("</svg>", 1)[0]
    assert set(re.findall(r'<circle class="rrg-dot"[^>]*><title>([^<]+) current</title>', overview)) == {"SPY", "E1VFVN30"}
    assert "Daily closes" not in html
    assert re.search(r"</svg>\s*<p[^>]*>StockCharts unavailable for: \$GOLD \(HTTP 403\)", html)
    assert "$BTCUSD (no usable trail)" in html
    assert re.search(r'</section>\s+<section class="sector-rrg-grid"', html)
    detail = html.split('data-rrg-market="Crypto"', 1)[1].split("</svg>", 1)[0]
    assert "BTCUSD current" in detail
    stock_detail = html.split('data-stock-rrg-market="US stock"', 1)[1].split("</svg>", 1)[0]
    assert set(re.findall(r'<circle class="rrg-dot"[^>]*><title>([^<]+) current</title>', stock_detail)) == {"AAPL"}
    saved = json.loads(results_path.read_text())
    assert saved["rrg_reference"]["market_representatives"] == [btc, old_spy, vn]
    refreshed = {row["symbol"]: row["rrg"] for row in saved["d1_market_overview"]["representatives"]}
    assert refreshed["E1VFVN30"] == vn["rrg"]
    assert refreshed["SPY"]["benchmark"] == "$ONE" and refreshed["SPY"]["latest"]["x"] == 104
    diagnostics = {item["symbol"]: item for item in json.loads(debug_path.read_text())["requests"]}
    assert diagnostics["$GOLD"] == {
        "symbol": "$GOLD", "benchmark": "$ONE", "period": "d", "http_status": 403,
        "attempts": 3, "ok": False, "error": "HTTP 403", "body_excerpt": forbidden[:200],
    }
    assert diagnostics["SPY"]["ok"] and diagnostics["SPY"]["attempts"] == 1
    assert set(requested_symbols) == {"$GOLD", "DBC", "$BTCUSD", "$ETHUSD", "$USD", "$SPX", "SPY"}


def test_d1_report_renders_sector_status_card_table_and_two_way_sync(tmp_path: Path) -> None:
    us_row = _candidate("AAPL", "bb", 90, "WAITING")
    us_row["sector"] = "Information Technology"
    vn_row = _candidate("FPT", "vcp", 85, "WAITING")
    vn_row["market"] = "Vietnam stock"
    vn_row["tradingview_symbol"] = "HOSE:FPT"
    vn_row["sector"] = "Technology"
    payload = result_payload([us_row, vn_row], [], {"timeframe": "D1"})
    payload["sector_rrg"] = {
        "US stock": {
            "benchmark": "S&P 500",
            "sectors": [
                {
                    "sector": "Information Technology",
                    "quadrant": "IMPROVING",
                    "stock_count": 3,
                    "series": [
                        {"date": "2026-06-01", "x": 98.4, "y": 100.2},
                        {"date": "2026-06-02", "x": 99.1, "y": 100.8},
                    ],
                }
            ],
        },
        "Vietnam stock": {
            "benchmark": "E1VFVN30 (VN30 proxy)",
            "sectors": [
                {
                    "sector": "Technology",
                    "quadrant": "LEADING",
                    "stock_count": 2,
                    "series": [
                        {"date": "2026-06-01", "x": 101.0, "y": 101.2},
                        {"date": "2026-06-02", "x": 102.3, "y": 102.0},
                    ],
                }
            ],
        },
    }
    html_file = tmp_path / "d1" / "index.html"
    report.write_html_payload(payload, html_file)
    html = html_file.read_text()

    assert 'id="sectorStatusCard"' in html
    assert html.index('id="sectorStatusCard"') < html.index('data-symbol="AAPL"')
    assert 'data-sector-market="US stock"' in html
    assert 'data-sector-market="Vietnam stock"' in html
    assert 'class="sector-table-row"' in html
    assert 'data-sector-action="sector|US stock|Information Technology"' in html
    assert 'data-quadrant="IMPROVING"' in html
    assert 'data-rs-ratio="99.1"' in html
    assert 'data-rs-momentum="100.8"' in html
    assert 'data-stock-count="3"' in html
    assert 'data-move="rotating toward Leading"' in html
    assert "function syncSectorRrg" in html
    assert "showSectorTooltip" in html
    assert "is-chart-dimmed" in html


@pytest.mark.parametrize("with_sector_charts", [True, False])
def test_d1_individual_stock_rrgs_are_visible_in_each_market_section(tmp_path: Path, with_sector_charts: bool) -> None:
    symbols_by_market = {"US stock": ["AAPL", "MSFT"], "Vietnam stock": ["FPT", "VCB"]}
    rows = []
    for market, symbols in symbols_by_market.items():
        for symbol in symbols:
            stock = _candidate(symbol, "bb", 90, "WAITING")
            rrg = _overview_representative(symbol, market, "LEADING")["rrg"]
            rrg["rrg_series"].insert(0, {"x": 98, "y": 99, "end": "2026-08-15"})
            stock.update(market=market, sector="Technology", rrg=rrg)
            rows.append(stock)
    # Multiple setup matches must plot the same stock only once.
    rows.append({**rows[0], "setup": "vcp"})
    payload = result_payload(rows, [], {"timeframe": "D1"})
    payload["d1_market_overview"] = {
        "representatives": [_overview_representative("SPY", "US stock", "LEADING")] if with_sector_charts else [],
        "unavailable": [],
    }
    if with_sector_charts:
        payload["sector_rrg"] = {
            market: {"benchmark": "Benchmark", "sectors": [{
                "sector": "Technology", "quadrant": "LEADING", "stock_count": len(symbols),
                "series": [{"x": 100, "y": 101}, {"x": 102, "y": 103}],
            }]}
            for market, symbols in symbols_by_market.items()
        }

    html = report.write_html_payload(payload, tmp_path / "d1" / "index.html").read_text()

    for market, symbols in symbols_by_market.items():
        section = re.search(
            rf'<section class="stock-rrg-row" data-stock-rrg-section="{market}"[^>]*>(.*?)</section>', html, re.S,
        )
        assert section is not None
        assert "hidden" not in section.group().split(">", 1)[0]
        panel = section.group(1)
        chart_start = panel.index(f'<div class="rrg-chart-shell" data-stock-rrg-market="{market}">')
        if with_sector_charts:
            assert panel.index(f'data-sector-market="{market}"') < chart_start
        chart = panel[chart_start:]
        for series_class, suffix in (
            ("rrg-dot", "current"),
            ("rrg-tail rrg-history-tail", "historical RRG tail"),
            ("rrg-tail rrg-direction-head", "direction: previous to current"),
        ):
            assert sorted(re.findall(
                rf'class="{series_class}"[^>]*><title>([^<]+) {suffix}</title>', chart,
            )) == sorted(symbols)
        assert f'data-rrg-market="{market}"' not in html
    assert '<option value="all">All markets</option>' in html
    assert "row.hidden = market !== 'all' && row.dataset.stockRrgSection !== market;" in html
    assert "document.querySelectorAll('[data-rrg-market]')" in html
    assert "@media (max-width: 720px)" in html
    assert ".sector-rrg-grid, .stock-rrg-row { grid-template-columns: minmax(0, 1fr); }" in html


def test_d1_sector_sync_checks_market_and_preserves_focus_on_reorder(tmp_path: Path) -> None:
    us_row = _candidate("AAPL", "bb", 90, "WAITING")
    us_row["sector"] = "Technology"
    vn_row = _candidate("FPT", "vcp", 85, "WAITING")
    vn_row["market"] = "Vietnam stock"
    vn_row["tradingview_symbol"] = "HOSE:FPT"
    vn_row["sector"] = "Technology"
    payload = result_payload([us_row, vn_row], [], {"timeframe": "D1"})
    payload["sector_rrg"] = {
        "US stock": {
            "benchmark": "S&P 500",
            "sectors": [
                {
                    "sector": "Technology",
                    "quadrant": "IMPROVING",
                    "stock_count": 3,
                    "series": [
                        {"date": "2026-06-01", "x": 98.4, "y": 100.2},
                        {"date": "2026-06-02", "x": 99.1, "y": 100.8},
                    ],
                }
            ],
        },
        "Vietnam stock": {
            "benchmark": "E1VFVN30 (VN30 proxy)",
            "sectors": [
                {
                    "sector": "Technology",
                    "quadrant": "LEADING",
                    "stock_count": 2,
                    "series": [
                        {"date": "2026-06-01", "x": 101.0, "y": 101.2},
                        {"date": "2026-06-02", "x": 102.3, "y": 102.0},
                    ],
                }
            ],
        },
    }
    html_file = tmp_path / "d1" / "index.html"
    report.write_html_payload(payload, html_file)
    html = html_file.read_text()

    assert 'data-sector-action="sector|US stock|Technology"' in html
    assert 'data-sector-action="sector|Vietnam stock|Technology"' in html
    assert "chartMarket === selMarket && el.dataset.sector === selName" in html
    assert "chartMarket === selMarket ? el.dataset.sector === selName : el.dataset.sector === selName" not in html
    assert "function bringSeriesToFront" in html
    assert "parent.insertBefore(next, el)" in html
    assert "el.parentNode.appendChild(el)" not in html


def _candidate(symbol: str, setup: str, score: int, status: str) -> dict:
    return {
        "symbol": symbol,
        "market": "US stock",
        "tradingview_symbol": f"NASDAQ:{symbol}",
        "csv_path": f"yahoo:{symbol}",
        "timeframe": "D1",
        "technique": "nhathoai",
        "setup": setup,
        "chart_path": "",
        "evidence": {
            "qualified": True,
            "status": status,
            "score": score,
            "pivot": 100,
            "current_close": 99,
            "distance_to_pivot_pct": 1,
            "contractions": [],
            "reasons": ["Direction: Long"],
            "failures": [],
            "base_start_index": None,
            "base_end_index": None,
            "volume_dry_up_ratio": None,
            "prior_uptrend_pct": None,
        },
    }


def test_preview_only_chart_is_published_and_linked(tmp_path: Path) -> None:
    from filter_pattern.cli import main

    site = tmp_path / "public"
    shard = site / "d1-shards" / "d1-shard-us-stock"
    chart = shard / "charts" / "AAPL.jpg"
    preview = chart.parent / "preview" / chart.name
    preview.parent.mkdir(parents=True)
    preview_bytes = b"preview only"
    preview.write_bytes(preview_bytes)
    row = _candidate("AAPL", "dd", 75, "FAILED")
    row["chart_path"] = str(chart)
    payload = result_payload([], [], {"timeframe": "D1"})
    payload["review_setups"] = [row]
    results = shard / "results.json"
    results.write_text(json.dumps(payload))

    output = site / "d1" / "index.html"
    results_output = site / "d1" / "results.json"
    assert main(["combine-report", "--inputs", str(results), "--out", str(output),
                 "--results-out", str(results_output), "--copy-assets", "--paged"]) == 0
    digest = hashlib.sha256(preview_bytes).hexdigest()[:12]
    url = f"assets/d1-shard-us-stock/charts/preview/AAPL.{digest}.jpg"
    published = output.parent / url
    assert not chart.exists()
    assert published.read_bytes() == preview_bytes
    assert published.samefile(preview)
    assert 'cardPageIndex' in output.read_text()
    assert f'href="{url}"' in output.read_text()
    assert f'src="{url}"' in output.read_text()
    assert "\n" not in results_output.read_text()
    assert json.loads(results_output.read_text())["review_setups"][0]["chart_path"] == str(published)
    assert validate_published_site(output.parent)["checked_assets"] == 1

    inline = write_html_report(results, shard / "index.html").read_text()
    assert 'href="charts/preview/AAPL.jpg"' in inline
    assert 'data-src="charts/preview/AAPL.jpg"' in inline
