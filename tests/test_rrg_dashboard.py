from __future__ import annotations

import json
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

from requests import Response

from filter_pattern import rrg_dashboard, rrg_market_overview
from filter_pattern.rrg_dashboard import RRGSelection, rrg_confidence, rrg_intent


def test_rrg_intent_accepts_improving_with_rising_head() -> None:
    points = [
        {"x": 98.6, "y": 99.2},
        {"x": 98.9, "y": 99.7},
        {"x": 99.2, "y": 100.2},
        {"x": 99.5, "y": 100.7},
    ]

    intent = rrg_intent(points)

    assert intent["accepted"] is True
    assert intent["quadrant"] == "IMPROVING"
    assert intent["dy1"] > 0


def test_rrg_intent_rejects_leading_when_head_falls_two_steps() -> None:
    points = [
        {"x": 101.0, "y": 103.0},
        {"x": 101.4, "y": 102.4},
        {"x": 101.8, "y": 101.9},
        {"x": 102.0, "y": 101.5},
    ]

    intent = rrg_intent(points)

    assert intent["accepted"] is False
    assert intent["quadrant"] == "LEADING"
    assert intent["two_steps_down"] is True


def test_rrg_confidence_treats_lagging_rising_head_as_early_reference() -> None:
    points = [
        {"x": 96.8, "y": 98.4},
        {"x": 97.0, "y": 98.6},
        {"x": 97.4, "y": 98.9},
        {"x": 97.9, "y": 99.3},
    ]

    intent = rrg_intent(points)
    confidence = rrg_confidence(intent)

    assert intent["accepted"] is False
    assert confidence["label"] == "RRG Early Reference"
    assert confidence["blocks_pattern"] is False


def test_stockcharts_auth_can_come_from_environment(monkeypatch) -> None:
    seen: dict[str, str] = {}

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {"rrgdata": []}

    def fake_get(url: str, **kwargs) -> FakeResponse:
        seen["url"] = url
        seen["headers"] = kwargs.get("headers", {})
        return FakeResponse()

    monkeypatch.setenv("STOCKCHARTS_RRG_AUTH", "env-token")
    monkeypatch.setattr(rrg_dashboard.requests, "get", fake_get)

    rrg_dashboard._fetch_stockcharts_rrg(["XLF"], "SPY")

    assert "auth=env-token" in seen["url"]
    assert "_=" in seen["url"]
    assert seen["headers"]["Cache-Control"] == "no-cache"
    assert seen["headers"]["Pragma"] == "no-cache"


def test_d1_stockcharts_overview_retries_invalid_json_and_unsuccessful_message(monkeypatch, caplog) -> None:
    trail = [
        {"rrgdata": {"SPY": {"jdkratio": 100 + index, "jdkmom": 101}}}
        for index in range(4)
    ]
    responses = []
    for body in (
        "<html>challenge</html>",
        json.dumps({"message": "denied", "rrgdata": trail}),
        json.dumps({"message": "success", "rrgdata": trail}),
    ):
        response = Response()
        response.status_code = 200
        response.encoding = "utf-8"
        response._content = body.encode("utf-8")
        responses.append(response)
    session = Mock()
    session.get.side_effect = responses
    backoff = Mock()
    monkeypatch.setattr(rrg_market_overview.time, "sleep", backoff)
    monkeypatch.setenv("STOCKCHARTS_RRG_AUTH", "env-token")

    points, diagnostic = rrg_market_overview._fetch_trail(session, "SPY")

    assert [(point["x"], point["y"]) for point in points] == [(100 + i, 101) for i in range(4)]
    assert diagnostic["ok"] and diagnostic["attempts"] == 3 and diagnostic["http_status"] == 200
    assert "body_excerpt" not in diagnostic
    assert session.get.call_count == 3
    for call in session.get.call_args_list:
        params = parse_qs(urlsplit(call.args[0]).query)
        assert params["auth"] == ["env-token"] and params["_"]
        assert params["s"] == ["SPY"] and params["b"] == ["$ONE"] and params["p"] == ["d"]
        headers = call.kwargs["headers"]
        assert "Chrome/" in headers["User-Agent"]
        assert "application/json" in headers["Accept"]
        assert headers["Accept-Language"].startswith("en-US")
        assert headers["Referer"] == "https://stockcharts.com/freecharts/rrg/"
        assert headers["Cache-Control"] == headers["Pragma"] == "no-cache"
    assert [call.args[0] for call in backoff.call_args_list] == [2, 4]
    assert "HTTP status 200: invalid JSON. Body: <html>challenge</html>" in caplog.text
    assert 'HTTP status 200: unexpected JSON response. Body: {"message": "denied"' in caplog.text


def test_existing_reference_fetchers_keep_original_benchmarks(monkeypatch) -> None:
    calls = []

    def fetch(symbols, benchmark):
        calls.append((symbols, benchmark))
        return {"rrgdata": [
            {"rrgdata": {symbol: {"jdkratio": 100 + index, "jdkmom": 101} for symbol in symbols}}
            for index in range(4)
        ]}

    monkeypatch.setattr(rrg_dashboard, "_fetch_stockcharts_rrg", fetch)
    monkeypatch.setattr(rrg_dashboard.time, "sleep", lambda _seconds: None)

    stocks = rrg_dashboard._usstock_rrg_references(["SPY", "AAPL"], {"AAPL": "Information Technology"})
    funds = rrg_dashboard._commodity_rrg_references(["DBC", "GLD"], "Commodity ETF")

    assert calls == [(["SPY"], "SPY"), (["AAPL"], "XLK"), (["DBC", "GLD"], "DBC")]
    assert {symbol: row.benchmark for symbol, row in stocks.items()} == {"SPY": "SPY", "AAPL": "XLK"}
    assert {symbol: row.benchmark for symbol, row in funds.items()} == {"DBC": "DBC", "GLD": "DBC"}


def test_fialda_rrg_series_uses_ratio_and_momentum_fields() -> None:
    payload = {
        "result": [
            {"date": "20260528", "rrgdata": {"FPT": {"price": 75.0, "ratio": 99.2, "mom": 100.1}}},
            {"date": "20260529", "rrgdata": {"FPT": {"price": 76.0, "ratio": 99.7, "mom": 100.4}}},
        ]
    }

    series = rrg_dashboard._series_from_fialda(payload, ["FPT"])

    assert series == {
        "FPT": [
            {"x": 99.2, "y": 100.1, "price": 75.0, "date": "20260528"},
            {"x": 99.7, "y": 100.4, "price": 76.0, "date": "20260529"},
        ]
    }


def test_vietnam_representative_uses_e1vfvn30_rrg_against_vnindex(monkeypatch) -> None:
    payload = {
        "result": [
            {"date": "20260811", "rrgdata": {"E1VFVN30": {"price": 20.0, "ratio": 98.8, "mom": 99.4}}},
            {"date": "20260812", "rrgdata": {"E1VFVN30": {"price": 20.2, "ratio": 99.1, "mom": 99.7}}},
            {"date": "20260813", "rrgdata": {"E1VFVN30": {"price": 20.4, "ratio": 99.5, "mom": 100.1}}},
            {"date": "20260814", "rrgdata": {"E1VFVN30": {"price": 20.7, "ratio": 99.9, "mom": 100.5}}},
        ]
    }

    def fake_fetch(symbols: list[str], icbs: list[str]) -> dict:
        assert symbols == ["E1VFVN30"]
        assert icbs == []
        return payload

    monkeypatch.setattr(rrg_dashboard, "_fetch_fialda_rrg", fake_fetch)
    monkeypatch.setattr(rrg_dashboard, "_safe_vn_sector_by_symbol", lambda _symbols: {})
    monkeypatch.setattr(rrg_dashboard.time, "sleep", lambda _seconds: None)

    selections = rrg_dashboard._vnstock_rrg_references(["E1VFVN30"])

    assert list(selections) == ["E1VFVN30"]
    assert selections["E1VFVN30"].benchmark == "VNINDEX"
    assert len(selections["E1VFVN30"].rrg_series) == 4


def test_crypto_symbol_mapping_for_stockcharts_rrg() -> None:
    assert rrg_dashboard._crypto_stockcharts_symbol("BTCUSDT") == "$BTCUSD"
    assert rrg_dashboard._crypto_stockcharts_symbol("ATOMUSDT.P") == "$ATOMUSD"
    assert rrg_dashboard._crypto_from_stockcharts_symbol("$ATOMUSD") == "ATOMUSDT"
    assert rrg_dashboard._crypto_rrg_period("D1") == "d"
    assert rrg_dashboard._crypto_rrg_period("H4") == "240"


def test_cross_market_stockcharts_rrg_symbol_mapping() -> None:
    assert rrg_dashboard._forex_stockcharts_symbol("EURUSD") == "$EURUSD"
    assert rrg_dashboard._forex_stockcharts_symbol("DXY") == "$USD"
    assert rrg_dashboard._commodity_stockcharts_symbol("XAUUSD", "Commodity") == "$GOLD"
    assert rrg_dashboard._commodity_stockcharts_symbol("USOIL", "Commodity") == "$WTIC"
    assert rrg_dashboard._commodity_stockcharts_symbol("GOLD_ETF", "Commodity ETF") == "GLD"
    assert rrg_dashboard._commodity_stockcharts_symbol("DBC", "Commodity ETF") == "DBC"
    assert rrg_dashboard.INDEX_STOCKCHARTS_SYMBOLS == {
        "AUS200": "$AORD",
        "DE30": "$DAX",
        "FR40": "$CAC",
        "HK50": "$HSI",
        "JP225": "$NIKK",
        "STOXX50": "CSX5.L",
        "UK100": "ISF.L",
        "US30": "$INDU",
        "US500": "$SPX",
        "USTEC": "$NDX",
    }


def test_dxy_rrg_uses_stockcharts_usd_symbol_but_keeps_dxy_identity(monkeypatch) -> None:
    payload = {
        "rrgdata": [
            {"rrgdata": {"$USD": {"jdkratio": 99.0, "jdkmom": 99.4, "price": 100.0}}},
            {"rrgdata": {"$USD": {"jdkratio": 99.3, "jdkmom": 99.7, "price": 100.2}}},
            {"rrgdata": {"$USD": {"jdkratio": 99.7, "jdkmom": 100.1, "price": 100.5}}},
            {"rrgdata": {"$USD": {"jdkratio": 100.1, "jdkmom": 100.4, "price": 100.8}}},
        ]
    }

    def fake_fetch(symbols: list[str], benchmark: str) -> dict:
        assert symbols == ["$USD"]
        assert benchmark == "$ONE"
        return payload

    monkeypatch.setattr(rrg_dashboard, "_fetch_stockcharts_rrg", fake_fetch)
    monkeypatch.setattr(rrg_dashboard.time, "sleep", lambda _seconds: None)

    selections = rrg_dashboard._forex_rrg_references(["DXY"])

    assert list(selections) == ["DXY"]
    assert selections["DXY"].benchmark == "$ONE"
    assert len(selections["DXY"].rrg_series) == 4


def test_commodity_rrg_references_keep_all_alias_symbols(monkeypatch) -> None:
    payload = {
        "rrgdata": [
            {"rrgdata": {"$WTIC": {"jdkratio": 99.0, "jdkmom": 99.6, "price": 75.0}}},
            {"rrgdata": {"$WTIC": {"jdkratio": 99.5, "jdkmom": 99.8, "price": 76.0}}},
            {"rrgdata": {"$WTIC": {"jdkratio": 100.1, "jdkmom": 100.0, "price": 77.0}}},
            {"rrgdata": {"$WTIC": {"jdkratio": 100.8, "jdkmom": 100.4, "price": 78.0}}},
        ]
    }

    def fake_fetch(symbols: list[str], benchmark: str) -> dict:
        assert symbols == ["$WTIC"]
        assert benchmark == "$ONE"
        return payload

    monkeypatch.setattr(rrg_dashboard, "_fetch_stockcharts_rrg", fake_fetch)
    monkeypatch.setattr(rrg_dashboard.time, "sleep", lambda _seconds: None)

    selections = rrg_dashboard._commodity_rrg_references(["USOIL", "WTI"], "Commodity")

    assert set(selections) == {"USOIL", "WTI"}
    assert selections["USOIL"].rrg_series == selections["WTI"].rrg_series


def test_rrg_reference_attaches_to_review_setup_rows(tmp_path, monkeypatch) -> None:
    review_row = {
        "symbol": "XZNUSD",
        "market": "Commodity",
        "tradingview_symbol": "EXNESS:XZNUSD",
        "timeframe": "D1",
        "technique": "nhathoai",
        "setup": "compression",
        "chart_path": str(tmp_path / "charts/xznusd.jpg"),
        "evidence": {"score": 85, "status": "rejected"},
    }
    selection = RRGSelection(
        symbol="XZNUSD",
        sector="Commodity",
        benchmark="$ONE",
        latest={"x": 101.0, "y": 102.0},
        intent={"quadrant": "LEADING", "dx1": 0.2, "dy1": 0.4, "dx2": 0.1, "dy2": 0.2, "two_steps_down": False},
        sector_latest={},
        sector_intent={},
        rrg_series=[{"x": 99.8, "y": 99.9}, {"x": 100.0, "y": 100.2}, {"x": 100.4, "y": 101.0}, {"x": 101.0, "y": 102.0}],
    )

    def fake_commodity_rrg_references(symbols: list[str], market: str) -> dict[str, RRGSelection]:
        assert symbols == ["XZNUSD"]
        assert market == "Commodity"
        return {"XZNUSD": selection}

    def fake_render_rrg_proof(selected: RRGSelection, selections: list[RRGSelection], out_dir):
        path = out_dir / "xznusd-rrg-proof.jpg"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"fake jpg")
        return path

    monkeypatch.setattr(rrg_dashboard, "_commodity_rrg_references", fake_commodity_rrg_references)
    monkeypatch.setattr(rrg_dashboard, "_render_stock_rrg_proof", fake_render_rrg_proof)

    payload = rrg_dashboard.attach_rrg_references({"review_setups": [review_row]}, tmp_path, "D1")

    assert payload["rrg_reference"]["status"] == "attached"
    assert payload["review_setups"][0]["rrg"]["rrg_chart_path"].endswith("xznusd-rrg-proof.jpg")


def test_market_representative_configuration_and_display_labels_are_fixed() -> None:
    assert rrg_dashboard.RRG_MARKET_REPRESENTATIVES == {
        "US stock": ["SPY"],
        "Vietnam stock": ["E1VFVN30"],
        "Crypto": ["BTCUSDT", "ETHUSDT"],
        "Forex": ["DXY"],
        "Index": ["US500"],
        "Commodity": ["XAUUSD"],
        "Commodity ETF": ["DBC"],
    }
    assert rrg_dashboard.RRG_MARKET_REPRESENTATIVE_LABELS == {
        ("Crypto", "BTCUSDT"): "BTCUSD",
        ("Crypto", "ETHUSDT"): "ETHUSD",
    }


def test_market_representative_rows_keep_internal_symbols_and_unavailable_slots() -> None:
    btc = RRGSelection(
        symbol="BTCUSDT",
        sector="Crypto",
        benchmark="$ONE",
        latest={"x": 101.4, "y": 101.2},
        intent={"quadrant": "LEADING", "dx1": 1.2, "dy1": 1.1},
        sector_latest={},
        sector_intent={},
        rrg_series=[{"x": 100.2, "y": 100.1}, {"x": 101.4, "y": 101.2}],
    )
    errors: list[str] = []

    rows = rrg_dashboard._market_representative_rrg_rows(
        {"Crypto": {"SOLUSDT"}},
        {"Crypto": lambda symbols: {"BTCUSDT": btc}},
        errors,
    )

    assert [(row["symbol"], row["display_symbol"]) for row in rows] == [
        ("BTCUSDT", "BTCUSD"),
        ("ETHUSDT", "ETHUSD"),
    ]
    assert rows[0]["evidence"]["status"] == "RRG_MARKET_REPRESENTATIVE"
    assert rows[0]["rrg"]["stock_intent"]["quadrant"] == "LEADING"
    assert rows[1]["evidence"]["status"] == "RRG_MARKET_UNAVAILABLE"
    assert rows[1]["rrg"] == {}
    assert errors == []


def test_market_representative_fetch_failure_keeps_unavailable_rows() -> None:
    def fail_fetch(_symbols: list[str]) -> dict[str, RRGSelection]:
        raise RuntimeError("provider offline")

    errors: list[str] = []
    rows = rrg_dashboard._market_representative_rrg_rows(
        {"US stock": {"AAPL"}},
        {"US stock": fail_fetch},
        errors,
    )

    assert len(rows) == 1
    assert rows[0]["symbol"] == "SPY"
    assert rows[0]["display_symbol"] == "SPY"
    assert rows[0]["evidence"]["status"] == "RRG_MARKET_UNAVAILABLE"
    assert errors == ["US stock representative: provider offline"]


def test_rrg_reference_adds_daily_market_representatives(tmp_path, monkeypatch) -> None:
    candidate = {
        "symbol": "AAPL",
        "market": "US stock",
        "timeframe": "H4",
        "setup": "rb",
        "evidence": {"score": 91, "status": "WAITING"},
    }
    symbol_selection = RRGSelection(
        symbol="AAPL",
        sector="Information Technology",
        benchmark="XLK",
        latest={"x": 100.5, "y": 101.0},
        intent={"quadrant": "LEADING", "dx1": 0.4, "dy1": 0.8},
        sector_latest={},
        sector_intent={},
        rrg_series=[{"x": 99.8, "y": 100.1}, {"x": 100.5, "y": 101.0}],
    )
    spy_selection = RRGSelection(
        symbol="SPY",
        sector="US stock",
        benchmark="SPY",
        latest={"x": 101.4, "y": 101.2},
        intent={"quadrant": "LEADING", "dx1": 1.2, "dy1": 1.1},
        sector_latest={},
        sector_intent={},
        rrg_series=[{"x": 99.0, "y": 98.6}, {"x": 101.4, "y": 101.2}],
    )

    calls: list[list[str]] = []

    def fake_usstock_rrg_references(symbols: list[str], sector_by_symbol: dict[str, str]) -> dict[str, RRGSelection]:
        assert sector_by_symbol == {"AAPL": "Information Technology"}
        calls.append(symbols)
        return {selection.symbol: selection for selection in (symbol_selection, spy_selection) if selection.symbol in symbols}

    monkeypatch.setattr(rrg_dashboard, "_usstock_rrg_references", fake_usstock_rrg_references)
    monkeypatch.setattr(rrg_dashboard, "_safe_load_sp500_constituents", lambda: [
        {"Symbol": "AAPL", "GICS Sector": "Information Technology"},
    ])
    monkeypatch.setattr(rrg_dashboard, "_render_stock_rrg_proof", lambda _selected, _selections, out_dir: out_dir / "aapl-rrg-proof.jpg")

    payload = rrg_dashboard.attach_rrg_references({"candidates": [candidate]}, tmp_path, "H4")

    assert ["AAPL"] in calls
    assert ["SPY"] in calls
    representatives = payload["rrg_reference"]["market_representatives"]
    assert representatives[0]["symbol"] == "SPY"
    assert representatives[0]["market"] == "US stock"
    assert representatives[0]["timeframe"] == "D1"
    assert representatives[0]["rrg"]["stock_intent"]["quadrant"] == "LEADING"


def test_rrg_reference_adds_btc_and_eth_crypto_market_representatives(tmp_path, monkeypatch) -> None:
    candidate = {
        "symbol": "SOLUSDT",
        "market": "Crypto",
        "timeframe": "H4",
        "setup": "vcp",
        "evidence": {"score": 82, "status": "WAITING"},
    }
    btc_selection = RRGSelection(
        symbol="BTCUSDT",
        sector="Crypto",
        benchmark="$ONE",
        latest={"x": 101.4, "y": 101.2},
        intent={"quadrant": "LEADING", "dx1": 1.2, "dy1": 1.1},
        sector_latest={},
        sector_intent={},
        rrg_series=[{"x": 99.0, "y": 98.6}, {"x": 101.4, "y": 101.2}],
    )
    eth_selection = RRGSelection(
        symbol="ETHUSDT",
        sector="Crypto",
        benchmark="$ONE",
        latest={"x": 100.8, "y": 100.5},
        intent={"quadrant": "LEADING", "dx1": 0.8, "dy1": 0.6},
        sector_latest={},
        sector_intent={},
        rrg_series=[{"x": 99.4, "y": 99.7}, {"x": 100.8, "y": 100.5}],
    )

    calls: list[tuple[list[str], str]] = []

    def fake_crypto_rrg_references(symbols: list[str], timeframe: str) -> dict[str, RRGSelection]:
        calls.append((symbols, timeframe))
        return {
            selection.symbol: selection
            for selection in (btc_selection, eth_selection)
            if selection.symbol in symbols
        }

    monkeypatch.setattr(rrg_dashboard, "_crypto_rrg_references", fake_crypto_rrg_references)

    payload = rrg_dashboard.attach_rrg_references({"candidates": [candidate]}, tmp_path, "H4")

    assert (["SOLUSDT"], "H4") in calls
    assert (["BTCUSDT", "ETHUSDT"], "D1") in calls
    representatives = payload["rrg_reference"]["market_representatives"]
    crypto_representatives = [row for row in representatives if row["market"] == "Crypto"]
    assert [row["symbol"] for row in crypto_representatives] == ["BTCUSDT", "ETHUSDT"]
    assert [row["display_symbol"] for row in crypto_representatives] == ["BTCUSD", "ETHUSD"]
    assert all(row["timeframe"] == "D1" for row in crypto_representatives)


def test_vn_symbol_sector_map_uses_top_level_icb() -> None:
    icb_tree = [
        {
            "icbId": 138,
            "icbCode": "8300",
            "icbName": "Tài chính (8300 - Cấp 1)",
            "childs": [{"icbId": 139, "icbCode": "8350", "icbName": "Ngân hàng (8350 - Cấp 2)", "childs": []}],
        }
    ]
    symbols = [
        {"symbol": "VCB", "type": "Stock", "exchange": "HSX", "icbCode": "8350", "icbCode_Lvl4": "8355"},
        {"symbol": "CACB2516", "type": "CoveredWarrant", "exchange": "HSX", "icbCode": None},
    ]

    sector_map = rrg_dashboard._vn_symbol_sector_map(icb_tree, symbols, {"VCB", "FPT"})

    assert sector_map["VCB"]["sector_id"] == "138"
    assert sector_map["VCB"]["sector"] == "Tài chính"
    assert sector_map["VCB"]["exchange"] == "HSX"


def test_usstock_rrg_selections_are_limited_to_exness_supported_symbols(monkeypatch) -> None:
    supported = RRGSelection(
        symbol="AAPL",
        sector="Information Technology",
        benchmark="XLK",
        latest={"x": 101, "y": 102},
        intent={"score": 10},
        sector_latest={},
        sector_intent={},
        rrg_series=[],
    )
    unsupported = RRGSelection(
        symbol="FDS",
        sector="Financials",
        benchmark="XLF",
        latest={"x": 101, "y": 102},
        intent={"score": 20},
        sector_latest={},
        sector_intent={},
        rrg_series=[],
    )

    monkeypatch.setattr(rrg_dashboard, "load_exness_stocks", lambda: {"stocks": [{"symbol": "AAPL"}]})
    filtered = rrg_dashboard._filter_exness_supported_us_stocks([unsupported, supported])

    assert [item.symbol for item in filtered] == ["AAPL"]


def test_candidate_card_uses_large_same_line_chart_layout(tmp_path) -> None:
    html = rrg_dashboard._candidate_card(
        {
            "symbol": "AAPL",
            "setup": "rb",
            "chart_path": str(tmp_path / "charts/AAPL.jpg"),
            "evidence": {"score": 98},
            "rrg": {
                "sector": "Information Technology",
                "benchmark": "XLK",
                "rrg_chart_path": str(tmp_path / "rrg/aapl.jpg"),
                "stock_intent": {"quadrant": "LEADING", "dy1": 0.42},
            },
        },
        tmp_path,
    )

    assert 'class="chart-row"' in html
    assert 'class="shot shot-main"' in html
    assert 'class="shot shot-rrg"' in html


def test_dashboard_omits_left_feature_selection(tmp_path) -> None:
    output = tmp_path / "index.html"
    rrg_dashboard._write_usstock_rrg_dashboard(
        {
            "generated_at": "2026-05-29T00:00:00+00:00",
            "candidates": [],
            "rrg_filter": {"sector_count": 0, "approved_symbol_count": 0, "sectors": []},
        },
        output,
    )

    html = output.read_text()
    assert "<aside class=\"sidebar\">" not in html
    assert ".sidebar" not in html
    assert "Feature" not in html
    assert "Sector Filter" not in html


def test_dashboard_keeps_filters_on_top(tmp_path) -> None:
    output = tmp_path / "index.html"
    rrg_dashboard._write_usstock_rrg_dashboard(
        {
            "generated_at": "2026-05-29T00:00:00+00:00",
            "timeframe": "D1",
            "candidates": [
                {
                    "symbol": "AAPL",
                    "timeframe": "D1",
                    "setup": "rb",
                    "chart_path": str(tmp_path / "charts/AAPL.jpg"),
                    "evidence": {"score": 98},
                    "rrg": {
                        "sector": "Information Technology",
                        "benchmark": "XLK",
                        "rrg_chart_path": str(tmp_path / "rrg/aapl.jpg"),
                        "stock_intent": {"quadrant": "LEADING", "dy1": 0.42},
                    },
                }
            ],
            "rrg_filter": {"sector_count": 1, "approved_symbol_count": 1, "sectors": []},
            "config": {"broker_filter": "exness"},
        },
        output,
    )

    html = output.read_text()
    assert 'class="toolbar"' in html
    assert 'id="search"' in html
    assert 'id="setupFilter"' in html
    assert 'id="sectorFilter"' in html
    assert 'id="quadrantFilter"' in html
    assert 'id="filterCount"' in html
    assert "Broker: Exness" in html


def test_vn_dashboard_uses_vietnam_labels_without_broker_metric(tmp_path) -> None:
    output = tmp_path / "index.html"
    rrg_dashboard._write_usstock_rrg_dashboard(
        {
            "generated_at": "2026-05-29T00:00:00+00:00",
            "market": "Vietnam stock",
            "timeframe": "D1",
            "candidates": [],
            "rrg_filter": {"sector_count": 0, "approved_symbol_count": 0, "sectors": [], "benchmark": "VNINDEX"},
            "config": {"broker_filter": "none"},
        },
        output,
    )

    html = output.read_text()
    assert "Vietnam stock" in html
    assert "US stock demo" not in html
    assert "Exness-supported" not in html
    assert "Broker: NONE" not in html


def test_crypto_dashboard_uses_crypto_labels_without_sector_count(tmp_path) -> None:
    output = tmp_path / "index.html"
    rrg_dashboard._write_usstock_rrg_dashboard(
        {
            "generated_at": "2026-05-29T00:00:00+00:00",
            "market": "Crypto",
            "timeframe": "H4",
            "candidates": [],
            "rrg_filter": {"sector_count": 0, "approved_symbol_count": 0, "sectors": [], "benchmark": "$ONE"},
            "config": {"broker_filter": "none"},
        },
        output,
    )

    html = output.read_text()
    assert "Crypto" in html
    assert "Sector RRG Gate" not in html
    assert 'id="sectorFilter"' not in html
    assert "Sector RRG filters" not in html
    assert "RRG Symbols Scanned" in html


def test_candidate_card_keeps_setup_name_directly_above_chart_row(tmp_path) -> None:
    chart_path = tmp_path / "charts/AAPL.jpg"
    rrg_path = tmp_path / "rrg/aapl.jpg"
    chart_preview = chart_path.parent / "preview" / chart_path.name
    rrg_preview = rrg_path.parent / "preview" / rrg_path.name
    chart_preview.parent.mkdir(parents=True)
    rrg_preview.parent.mkdir(parents=True)
    chart_preview.write_bytes(b"preview")
    rrg_preview.write_bytes(b"preview")
    html = rrg_dashboard._candidate_card(
        {
            "symbol": "AAPL",
            "setup": "rb",
            "chart_path": str(chart_path),
            "evidence": {"score": 98},
            "rrg": {
                "sector": "Information Technology",
                "benchmark": "XLK",
                "rrg_chart_path": str(rrg_path),
                "stock_intent": {"quadrant": "LEADING", "dy1": 0.42},
            },
        },
        tmp_path,
    )

    assert 'class="setup-strip"' in html
    assert "RB setup" in html
    assert html.index('class="setup-strip"') < html.index('class="chart-row"')
    assert "CURRENT marker is latest position" in html
    assert 'href="charts/AAPL.jpg"' in html
    assert 'src="charts/preview/AAPL.jpg"' in html
    assert 'href="rrg/aapl.jpg"' in html
    assert 'src="rrg/preview/aapl.jpg"' in html


def test_selected_rrg_final_arrow_is_the_visual_head() -> None:
    final_props = rrg_dashboard._rrg_arrow_props("#16a34a", 0.96, is_selected=True, is_final=True)
    earlier_props = rrg_dashboard._rrg_arrow_props("#16a34a", 0.96, is_selected=True, is_final=False)

    assert final_props["arrowstyle"].startswith("-|>")
    assert final_props["mutation_scale"] > earlier_props["mutation_scale"]
    assert final_props["lw"] > earlier_props["lw"]


def test_rrg_proof_writes_fast_preview_image(tmp_path) -> None:
    selected = RRGSelection(
        symbol="AAPL",
        sector="Information Technology",
        benchmark="XLK",
        latest={"x": 101.4, "y": 102.2},
        intent={"quadrant": "LEADING", "dy1": 0.6},
        sector_latest={},
        sector_intent={},
        rrg_series=[
            {"x": 99.8, "y": 99.6},
            {"x": 100.2, "y": 100.4},
            {"x": 100.8, "y": 101.6},
            {"x": 101.4, "y": 102.2},
        ],
    )

    rrg_path = rrg_dashboard._render_stock_rrg_proof(selected, [selected], tmp_path / "rrg")

    preview_path = rrg_path.parent / "preview" / rrg_path.name
    assert rrg_path.exists()
    assert preview_path.exists()
    assert preview_path.stat().st_size < rrg_path.stat().st_size


def test_exness_sector_members_include_non_sp500_catalogue_stocks():
    constituents = [{"Symbol": "AAPL", "GICS Sector": "Information Technology"}]
    catalogue = {"stocks": [
        {"symbol": "AAPL", "industry": "Technology"},
        {"symbol": "ANT", "industry": "Technology"},
        {"symbol": "BRK.B", "industry": "Finance"},
    ]}
    assert rrg_dashboard._exness_sector_members(constituents, catalogue) == constituents + [
        {"Symbol": "ANT", "GICS Sector": "Information Technology"},
        {"Symbol": "BRK.B", "GICS Sector": "Financials"},
    ]


def test_rrg_proof_rendering_uses_process_pool_and_isolates_errors(tmp_path, monkeypatch) -> None:
    seen: dict[str, object] = {}

    class FakeFuture:
        def __init__(self, result):
            self._result = result

        def result(self):
            return self._result

    class FakeExecutor:
        def __init__(self, max_workers: int):
            seen["max_workers"] = max_workers

        def __enter__(self):
            return self

        def __exit__(self, _exc_type, _exc, _tb):
            return False

        def submit(self, fn, *args):
            seen["submit_count"] = int(seen.get("submit_count", 0)) + 1
            return FakeFuture(fn(*args))

    def make_sel(symbol: str) -> RRGSelection:
        return RRGSelection(
            symbol=symbol, sector="Commodity", benchmark="$ONE",
            latest={"x": 101.0, "y": 102.0},
            intent={"quadrant": "LEADING", "dx1": 0.2, "dy1": 0.4, "dx2": 0.1, "dy2": 0.2, "two_steps_down": False},
            sector_latest={}, sector_intent={},
            rrg_series=[{"x": 99.8, "y": 99.9}, {"x": 101.0, "y": 102.0}],
        )

    rows = [
        {"symbol": sym, "market": "Commodity", "setup": "rb", "evidence": {"score": 90, "status": "WAITING"}}
        for sym in ("GOLD", "FAIL", "OIL")
    ]
    monkeypatch.setattr(rrg_dashboard, "ProcessPoolExecutor", FakeExecutor)
    monkeypatch.setattr(rrg_dashboard, "as_completed", lambda futures: list(reversed(futures)))
    monkeypatch.setattr(rrg_dashboard, "_commodity_rrg_references", lambda symbols, _market: {s: make_sel(s) for s in symbols})

    def fake_render(selected, _selections, out_dir):
        if selected.symbol == "FAIL":
            raise RuntimeError("render failed")
        return out_dir / f"{selected.symbol.lower()}-rrg-proof.jpg"

    monkeypatch.setattr(rrg_dashboard, "_render_stock_rrg_proof", fake_render)

    payload = rrg_dashboard.attach_rrg_references({"candidates": rows}, tmp_path, "D1", chart_workers=2)

    assert seen["max_workers"] == 2
    assert seen["submit_count"] == 3
    assert rows[0]["rrg"]["rrg_chart_path"].endswith("gold-rrg-proof.jpg")
    assert "rrg" not in rows[1]
    assert rows[2]["rrg"]["rrg_chart_path"].endswith("oil-rrg-proof.jpg")
    assert any("FAIL: render failed" in err for err in payload["rrg_reference"]["errors"])


def test_default_rrg_chart_workers_prefers_explicit_limit_over_env(monkeypatch) -> None:
    monkeypatch.setenv("CHART_RENDER_WORKERS", "4")
    assert rrg_dashboard._default_rrg_chart_workers(None) == 4
    assert rrg_dashboard._default_rrg_chart_workers(1) == 1
    assert rrg_dashboard._default_rrg_chart_workers(2) == 2
