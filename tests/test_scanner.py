from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import filter_pattern.scanner as scanner
from filter_pattern.models import Candle, ScanResult, SymbolSpec, VCPConfig, VCPEvidence
from filter_pattern.scanner import (
    _render_review_charts,
    _review_setup_chart_rows,
    _result_json_with_direction,
    _shard_universe,
    scan,
    scan_all_csv,
    scan_all_market,
    scan_market,
)
from filter_pattern.universe import UniverseSymbol
from tests.test_detector import make_flat_series, make_series


@pytest.fixture(autouse=True)
def offline_exness_catalog(monkeypatch):
    from filter_pattern.exness import EXNESS_US_STOCKS
    offline_catalogue = {
        "source": "fallback", "stocks": [{"symbol": symbol} for symbol in sorted(EXNESS_US_STOCKS)],
    }
    monkeypatch.setattr(scanner, "load_exness_stocks", lambda: offline_catalogue)
    monkeypatch.setattr("filter_pattern.rrg_dashboard.load_exness_stocks", lambda: offline_catalogue)


def test_scan_records_missing_symbol_csv_as_rejected_data_error(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yml"
    config_path.write_text(
        "timeframe: D1\n"
        "symbols:\n"
        "  - symbol: AAPL\n"
        "    market: US stock\n"
        "    tradingview_symbol: NASDAQ:AAPL\n"
        "    csv_path: data/AAPL_D1.csv\n"
    )

    results_path = scan(config_path, tmp_path / "reports/latest", "D1")
    payload = json.loads(results_path.read_text())

    assert payload["scanned_symbols"] == 1
    assert payload["qualified_count"] == 0
    assert payload["rejected"][0]["symbol"] == "AAPL"
    assert payload["rejected"][0]["evidence"]["status"] == "data_error"
    assert "CSV not found" in payload["rejected"][0]["evidence"]["failures"][0]
    assert (tmp_path / "reports/latest/index.html").exists()


def test_scan_market_uses_downloaded_data_and_writes_candidate(tmp_path: Path, monkeypatch) -> None:
    def fake_loader(symbols: list[str], period: str = "2y", timeframe: str = "D1"):
        return {symbol: make_series([20, 12, 6], current_close=96, late_volume=80_000) for symbol in symbols}

    monkeypatch.setattr("filter_pattern.scanner.load_yahoo_ohlcv_many", fake_loader)

    results_path = scan_market(tmp_path / "reports/latest", limit=1)
    payload = json.loads(results_path.read_text())

    assert payload["scanned_symbols"] == 1
    assert payload["qualified_count"] == 1
    assert payload["candidates"][0]["chart_path"]
    assert payload["candidates"][0]["direction_authority"]["setup_direction"] == "long"
    assert payload["candidates"][0]["direction_authority"]["decision"]
    assert (tmp_path / "reports/latest/index.html").exists()


def test_scan_market_keeps_stale_peer_visible_with_warning(tmp_path: Path, monkeypatch) -> None:
    universe = [
        UniverseSymbol("AAPL", "US stock", "NASDAQ:AAPL", "AAPL"),
        UniverseSymbol("EA", "US stock", "NASDAQ:EA", "EA"),
    ]
    fresh = make_series([20, 12, 6], current_close=96, late_volume=80_000)
    stale = fresh[:-1]

    monkeypatch.setattr("filter_pattern.scanner.get_universe", lambda name: universe)
    monkeypatch.setattr(
        "filter_pattern.scanner.load_yahoo_ohlcv_many",
        lambda symbols, period="2y", timeframe="D1": {"AAPL": fresh, "EA": stale},
    )
    monkeypatch.setattr("filter_pattern.rrg_dashboard.attach_rrg_references", lambda payload, *_args: payload)

    results_path = scan_market(tmp_path / "reports/latest")
    payload = json.loads(results_path.read_text())
    rows = payload["candidates"] + payload["rejected"]
    rows_by_symbol = {row["symbol"]: row for row in rows}

    assert set(rows_by_symbol) == {"AAPL", "EA"}
    assert "data_warning" not in rows_by_symbol["AAPL"]
    assert rows_by_symbol["EA"]["data_warning"] == {
        "status": "stale",
        "data_as_of": stale[-1].datetime.isoformat(),
        "market_data_as_of": fresh[-1].datetime.isoformat(),
        "message": (
            f"EA data ends at {stale[-1].datetime.isoformat()}; "
            f"US stock peers reach {fresh[-1].datetime.isoformat()}."
        ),
    }


def test_result_json_records_latest_close_side_against_ema21() -> None:
    candles = [
        Candle(
            datetime=datetime(2026, 1, 1) + timedelta(days=index),
            open=100,
            high=121 if index == 24 else 101,
            low=99,
            close=120 if index == 24 else 100,
            volume=100_000,
        )
        for index in range(25)
    ]
    evidence = VCPEvidence(
        qualified=True,
        status="WAITING",
        score=81,
        pivot=125,
        current_close=120,
        distance_to_pivot_pct=4,
        contractions=[],
        reasons=["Direction: Long"],
        failures=[],
    )
    scan_result = ScanResult(
        symbol=SymbolSpec("AAPL", "US stock", "NASDAQ:AAPL", Path("aapl.csv")),
        timeframe="D1",
        evidence=evidence,
        technique="nhathoai",
        setup="bb",
    )

    row = _result_json_with_direction(scan_result, candles, vcp_config=VCPConfig(ema_period=21))

    assert row["ema_filter"]["side"] == "above"
    assert row["ema_filter"]["period"] == 21
    assert row["ema_filter"]["close"] == 120
    assert row["ema_filter"]["ema"] < 120
    assert row["data_as_of"] == candles[-1].datetime.isoformat()


def test_scan_market_attaches_rrg_reference_after_old_pattern_candidates_are_found(tmp_path: Path, monkeypatch) -> None:
    def fake_loader(symbols: list[str], period: str = "2y", timeframe: str = "D1"):
        return {symbol: make_series([20, 12, 6], current_close=96, late_volume=80_000) for symbol in symbols}

    seen: dict[str, list[str]] = {}

    def fake_attach(
        payload: dict, output_dir: Path, timeframe: str = "D1", exness_catalog=None, chart_workers=None,
    ) -> dict:
        seen["symbols"] = [item["symbol"] for item in payload["candidates"]]
        payload["candidates"][0]["rrg"] = {
            "benchmark": "SPY",
            "rrg_chart_path": str(output_dir / "rrg-reference" / "aapl-rrg-proof.jpg"),
            "confidence": {"label": "RRG Neutral Reference", "blocks_pattern": False},
        }
        return payload

    monkeypatch.setattr("filter_pattern.scanner.load_yahoo_ohlcv_many", fake_loader)
    monkeypatch.setattr("filter_pattern.rrg_dashboard.attach_rrg_references", fake_attach)

    results_path = scan_market(tmp_path / "reports/latest", limit=1)
    payload = json.loads(results_path.read_text())

    assert seen["symbols"] == [payload["candidates"][0]["symbol"]]
    assert payload["qualified_count"] == 1
    assert payload["candidates"][0]["rrg"]["confidence"]["blocks_pattern"] is False


def test_scan_market_passes_all_supported_markets_to_rrg_reference_attachment(tmp_path: Path, monkeypatch) -> None:
    universe = [
        UniverseSymbol("AAPL", "US stock", "NASDAQ:AAPL", "AAPL"),
        UniverseSymbol("FPT", "Vietnam stock", "HOSE:FPT", "FPT.VN"),
        UniverseSymbol("BTCUSDT", "Crypto", "BINANCE:BTCUSDT", "BTC-USD"),
        UniverseSymbol("EURUSD", "Forex", "OANDA:EURUSD", "EURUSD=X"),
        UniverseSymbol("XAUUSD", "Commodity", "OANDA:XAUUSD", "GC=F"),
        UniverseSymbol("GLD", "Commodity ETF", "AMEX:GLD", "GLD"),
        UniverseSymbol("US500", "Index", "EXNESS:US500", "^GSPC"),
    ]

    def fake_loader(symbols: list[str], period: str = "2y", timeframe: str = "D1"):
        return {symbol: make_series([20, 12, 6], current_close=96, late_volume=80_000) for symbol in symbols}

    seen: dict[str, list[str]] = {}

    def fake_attach(
        payload: dict, output_dir: Path, timeframe: str = "D1", exness_catalog=None, chart_workers=None,
    ) -> dict:
        seen["markets"] = sorted({item["market"] for item in payload["candidates"]})
        return payload

    monkeypatch.setattr("filter_pattern.scanner.get_universe", lambda name: universe)
    monkeypatch.setattr("filter_pattern.scanner.load_yahoo_ohlcv_many", fake_loader)
    monkeypatch.setattr("filter_pattern.rrg_dashboard.attach_rrg_references", fake_attach)

    scan_market(tmp_path / "reports/all-markets", universe_name="default", markets="all")

    assert seen["markets"] == ["Commodity", "Commodity ETF", "Crypto", "Forex", "Index", "US stock", "Vietnam stock"]


def test_scan_all_csv_uses_tradingview_csv_source_and_all_patterns(tmp_path: Path) -> None:
    csv_path = tmp_path / "AAPL_H4.csv"
    candles = make_series([20, 12, 6], current_close=96, late_volume=80_000)
    csv_path.write_text(
        "time,open,high,low,close,volume\n"
        + "".join(
            f"{candle.datetime.isoformat()},{candle.open},{candle.high},{candle.low},{candle.close},{candle.volume}\n"
            for candle in candles
        )
    )
    config_path = tmp_path / "config.yml"
    config_path.write_text(
        "timeframe: H4\n"
        "symbols:\n"
        "  - symbol: AAPL\n"
        "    market: US stock\n"
        "    tradingview_symbol: NASDAQ:AAPL\n"
        f"    csv_path: {csv_path}\n"
    )

    results_path = scan_all_csv(config_path, tmp_path / "reports/tv", "H4")
    payload = json.loads(results_path.read_text())

    assert payload["config"]["data_source"] == "TradingView CSV"
    assert payload["timeframe"] == "H4"
    assert payload["evaluation_count"] == 13
    assert payload["scanned_symbols"] == 1
    assert payload["candidates"][0]["timeframe"] == "H4"
    assert (tmp_path / "reports/tv/index.html").exists()


def test_scan_market_passes_h4_timeframe_to_provider_and_report(tmp_path: Path, monkeypatch) -> None:
    seen: dict[str, str] = {}

    def fake_loader(symbols: list[str], period: str = "2y", timeframe: str = "D1"):
        seen["timeframe"] = timeframe
        return {symbol: make_series([20, 12, 6], current_close=96, late_volume=80_000) for symbol in symbols}

    monkeypatch.setattr("filter_pattern.scanner.load_yahoo_ohlcv_many", fake_loader)

    results_path = scan_market(tmp_path / "reports/h4", timeframe="H4", limit=1)
    payload = json.loads(results_path.read_text())
    html = (tmp_path / "reports/h4/index.html").read_text()

    assert seen["timeframe"] == "H4"
    assert payload["timeframe"] == "H4"
    assert payload["config"]["timeframe"] == "H4"
    assert payload["candidates"][0]["timeframe"] == "H4"
    assert 'id="timeframeFilter"' in html
    assert 'data-timeframe="H4"' in html


def test_scan_market_mixed_provider_uses_ccxt_for_crypto_and_yahoo_for_other_markets(
    tmp_path: Path,
    monkeypatch,
) -> None:
    universe = [
        UniverseSymbol("AAPL", "US stock", "NASDAQ:AAPL", "AAPL"),
        UniverseSymbol("FPT", "Vietnam stock", "HOSE:FPT", "FPT.VN"),
        UniverseSymbol("BTCUSDT", "Crypto", "BINANCE:BTCUSDT", "BTC-USD"),
    ]
    seen: dict[str, list[str]] = {}

    def fake_universe(name: str):
        return universe

    def fake_yahoo(symbols: list[str], period: str = "2y", timeframe: str = "D1"):
        seen["yahoo"] = symbols
        return {symbol: make_series([20, 12, 6], current_close=96, late_volume=80_000) for symbol in symbols}

    def fake_ccxt(symbols: list[str], period: str = "2y", timeframe: str = "D1", exchange_id: str = "", market_type: str = "spot"):
        seen["ccxt"] = symbols
        seen["ccxt_exchange_id"] = [exchange_id]
        seen["ccxt_market_type"] = [market_type]
        return {symbol: make_series([20, 12, 6], current_close=96, late_volume=80_000) for symbol in symbols}

    def fake_vnstock(symbols: list[str], period: str = "2y", timeframe: str = "D1"):
        seen["vnstock"] = symbols
        return {symbol: make_series([20, 12, 6], current_close=96, late_volume=80_000) for symbol in symbols}

    monkeypatch.setattr("filter_pattern.scanner.get_universe", fake_universe)
    monkeypatch.setattr(
        "filter_pattern.scanner.expand_crypto_universe",
        lambda items, exchange_id, market_type="perp", max_symbols=None: items,
    )
    monkeypatch.setattr("filter_pattern.scanner.load_yahoo_ohlcv_many", fake_yahoo)
    monkeypatch.setattr("filter_pattern.scanner.load_ccxt_ohlcv_many", fake_ccxt)
    monkeypatch.setattr("filter_pattern.scanner.load_vnstock_ohlcv_many", fake_vnstock)

    results_path = scan_market(tmp_path / "reports/mixed", data_provider="mixed")
    payload = json.loads(results_path.read_text())

    assert seen["yahoo"] == ["AAPL", "FPT.VN"]
    assert seen["ccxt"] == ["BTCUSDT"]
    assert "vnstock" not in seen
    assert payload["config"]["data_provider"] == "mixed"
    assert payload["config"]["data_source"] == "Yahoo Finance + VNStock + CCXT"
    assert payload["scanned_symbols"] == 3


def test_scan_market_expands_crypto_universe_for_mixed_provider(tmp_path: Path, monkeypatch) -> None:
    universe = [
        UniverseSymbol("BTCUSDT", "Crypto", "BINANCE:BTCUSDT", "BTC-USD"),
    ]
    expanded = [
        UniverseSymbol("BTCUSDT", "Crypto", "BINANCE:BTCUSDT", "BTC-USD"),
        UniverseSymbol("PEPEUSDT", "Crypto", "MEXC:PEPEUSDT", "PEPE-USD"),
    ]
    seen: dict[str, list[str]] = {}

    def fake_universe(name: str):
        return universe

    def fake_expand(
        items: list[UniverseSymbol],
        exchange_id: str,
        market_type: str = "spot",
        max_symbols: int | None = None,
    ):
        seen["expand_input"] = [item.symbol for item in items]
        seen["exchange_id"] = [exchange_id]
        seen["market_type"] = [market_type]
        seen["max_symbols"] = [] if max_symbols is None else [str(max_symbols)]
        return expanded

    def fake_yahoo(symbols: list[str], period: str = "2y", timeframe: str = "D1"):
        seen["yahoo"] = symbols
        return {}

    def fake_ccxt(
        symbols: list[str],
        period: str = "2y",
        timeframe: str = "D1",
        exchange_id: str = "",
        market_type: str = "spot",
    ):
        seen["ccxt"] = symbols
        seen["ccxt_exchange_id"] = [exchange_id]
        seen["ccxt_market_type"] = [market_type]
        return {symbol: make_series([20, 12, 6], current_close=96, late_volume=80_000) for symbol in symbols}

    monkeypatch.setattr("filter_pattern.scanner.get_universe", fake_universe)
    monkeypatch.setattr("filter_pattern.scanner.expand_crypto_universe", fake_expand)
    monkeypatch.setattr("filter_pattern.scanner.load_yahoo_ohlcv_many", fake_yahoo)
    monkeypatch.setattr("filter_pattern.scanner.load_ccxt_ohlcv_many", fake_ccxt)
    monkeypatch.setenv("CRYPTO_MODE", "core")
    monkeypatch.setenv("CRYPTO_MAX_SYMBOLS", "2")
    monkeypatch.setenv("CRYPTO_MARKET_TYPE", "perp")

    results_path = scan_market(tmp_path / "reports/crypto-expanded", data_provider="mixed", markets="Crypto")
    payload = json.loads(results_path.read_text())

    assert seen["expand_input"] == ["BTCUSDT"]
    assert seen["exchange_id"] == ["binance,bybit,okx"]
    assert seen["market_type"] == ["perp"]
    assert seen["max_symbols"] == ["2"]
    assert seen["ccxt"] == ["BTCUSDT", "PEPEUSDT"]
    assert seen["ccxt_exchange_id"] == ["binance,bybit,okx"]
    assert seen["ccxt_market_type"] == ["perp"]
    assert payload["scanned_symbols"] == 2
    assert {item["symbol"] for item in payload["candidates"]} == {"BTCUSDT", "PEPEUSDT"}


def test_scan_market_static_crypto_mode_skips_dynamic_expansion(tmp_path: Path, monkeypatch) -> None:
    universe = [
        UniverseSymbol("BTCUSDT", "Crypto", "BINANCE:BTCUSDT", "BTC-USD"),
    ]
    seen: dict[str, list[str]] = {}

    def fake_universe(name: str):
        return universe

    def fake_expand(items: list[UniverseSymbol], exchange_id: str, market_type: str = "spot", max_symbols: int | None = None):
        raise AssertionError("static crypto mode should not call dynamic expansion")

    def fake_yahoo(symbols: list[str], period: str = "2y", timeframe: str = "D1"):
        return {}

    def fake_ccxt(
        symbols: list[str],
        period: str = "2y",
        timeframe: str = "D1",
        exchange_id: str = "",
        market_type: str = "spot",
    ):
        seen["ccxt"] = symbols
        return {symbol: make_series([20, 12, 6], current_close=96, late_volume=80_000) for symbol in symbols}

    monkeypatch.setattr("filter_pattern.scanner.get_universe", fake_universe)
    monkeypatch.setattr("filter_pattern.scanner.expand_crypto_universe", fake_expand)
    monkeypatch.setattr("filter_pattern.scanner.load_yahoo_ohlcv_many", fake_yahoo)
    monkeypatch.setattr("filter_pattern.scanner.load_ccxt_ohlcv_many", fake_ccxt)
    monkeypatch.setenv("CRYPTO_MODE", "static")

    results_path = scan_market(tmp_path / "reports/crypto-static", data_provider="mixed", markets="Crypto")
    payload = json.loads(results_path.read_text())

    assert seen["ccxt"] == ["BTCUSDT"]
    assert payload["scanned_symbols"] == 1
    assert payload["config"]["crypto_mode"] == "static"


def test_mixed_provider_falls_back_to_vnstock_for_missing_vietnam_data(tmp_path: Path, monkeypatch) -> None:
    universe = [
        UniverseSymbol("FPT", "Vietnam stock", "HOSE:FPT", "FPT.VN"),
    ]
    seen: dict[str, list[str]] = {}

    def fake_universe(name: str):
        return universe

    def fake_yahoo(symbols: list[str], period: str = "2y", timeframe: str = "D1"):
        seen["yahoo"] = symbols
        return {symbol: ValueError("missing yahoo data") for symbol in symbols}

    def fake_vnstock(symbols: list[str], period: str = "2y", timeframe: str = "D1"):
        seen["vnstock"] = symbols
        return {symbol: make_series([20, 12, 6], current_close=96, late_volume=80_000) for symbol in symbols}

    monkeypatch.setattr("filter_pattern.scanner.get_universe", fake_universe)
    monkeypatch.setattr("filter_pattern.scanner.load_yahoo_ohlcv_many", fake_yahoo)
    monkeypatch.setattr("filter_pattern.scanner.load_vnstock_ohlcv_many", fake_vnstock)

    results_path = scan_market(tmp_path / "reports/mixed-vn", data_provider="mixed")
    payload = json.loads(results_path.read_text())

    assert seen["yahoo"] == ["FPT.VN"]
    assert seen["vnstock"] == ["FPT"]
    assert payload["candidates"][0]["symbol"] == "FPT"


def test_mixed_provider_falls_back_to_commodity_proxy_when_yahoo_is_flat(tmp_path: Path, monkeypatch) -> None:
    universe = [
        UniverseSymbol("XAUUSD", "Commodity", "OANDA:XAUUSD", "GC=F"),
    ]
    seen: dict[str, list[str]] = {}
    flat_candles = [
        Candle(
            datetime=datetime(2026, 1, 1) + timedelta(days=index),
            open=2297.0,
            high=2297.0,
            low=2297.0,
            close=2297.0,
            volume=0.0,
        )
        for index in range(140)
    ]

    def fake_universe(name: str):
        return universe

    def fake_yahoo(symbols: list[str], period: str = "2y", timeframe: str = "D1"):
        seen["yahoo"] = symbols
        return {"GC=F": flat_candles}

    def fake_ccxt(
        symbols: list[str],
        period: str = "2y",
        timeframe: str = "D1",
        exchange_id: str = "",
        market_type: str = "spot",
    ):
        seen["ccxt"] = symbols
        return {"PAXGUSDT": make_series([20, 12, 6], current_close=96, late_volume=80_000)}

    monkeypatch.setattr("filter_pattern.scanner.get_universe", fake_universe)
    monkeypatch.setattr("filter_pattern.scanner.load_yahoo_ohlcv_many", fake_yahoo)
    monkeypatch.setattr("filter_pattern.scanner.load_ccxt_ohlcv_many", fake_ccxt)
    monkeypatch.setattr("filter_pattern.rrg_dashboard.attach_rrg_references", lambda payload, _out_dir, _timeframe, **_kwargs: payload)

    results_path = scan_market(tmp_path / "reports/mixed-commodity-proxy", data_provider="mixed", markets="Commodity")
    payload = json.loads(results_path.read_text())

    assert seen["yahoo"] == ["GC=F"]
    assert seen["ccxt"] == ["PAXGUSDT", "XAUTUSDT"]
    assert payload["candidates"][0]["symbol"] == "XAUUSD"
    assert payload["candidates"][0]["csv_path"] == "ccxt-proxy:PAXGUSDT"
    assert payload["candidates"][0]["proxy_data"] == {
        "enabled": True,
        "source": "ccxt",
        "proxy_symbol": "PAXGUSDT",
        "original_yahoo_symbol": "GC=F",
        "reason": "Yahoo commodity data is flat/stale",
    }


def test_commodity_proxy_map_can_come_from_environment(tmp_path: Path, monkeypatch) -> None:
    universe = [
        UniverseSymbol("XZNUSD", "Commodity", "EXNESS:XZNUSD", "ZNC=F"),
    ]
    seen: dict[str, list[str]] = {}

    def fake_universe(name: str):
        return universe

    def fake_yahoo(symbols: list[str], period: str = "2y", timeframe: str = "D1"):
        return {symbol: ValueError("missing yahoo data") for symbol in symbols}

    def fake_ccxt(
        symbols: list[str],
        period: str = "2y",
        timeframe: str = "D1",
        exchange_id: str = "",
        market_type: str = "spot",
    ):
        seen["ccxt"] = symbols
        return {"ZINCUSDT": make_series([20, 12, 6], current_close=96, late_volume=80_000)}

    monkeypatch.setattr("filter_pattern.scanner.get_universe", fake_universe)
    monkeypatch.setattr("filter_pattern.scanner.load_yahoo_ohlcv_many", fake_yahoo)
    monkeypatch.setattr("filter_pattern.scanner.load_ccxt_ohlcv_many", fake_ccxt)
    monkeypatch.setattr("filter_pattern.rrg_dashboard.attach_rrg_references", lambda payload, _out_dir, _timeframe, **_kwargs: payload)
    monkeypatch.setenv("COMMODITY_PROXY_MAP", "XZNUSD:ZINCUSDT")

    results_path = scan_market(tmp_path / "reports/mixed-commodity-env-proxy", data_provider="mixed", markets="Commodity")
    payload = json.loads(results_path.read_text())

    assert seen["ccxt"] == ["ZINCUSDT"]
    assert payload["candidates"][0]["symbol"] == "XZNUSD"
    assert payload["candidates"][0]["csv_path"] == "ccxt-proxy:ZINCUSDT"


def test_scan_market_rejects_long_candidate_below_ema21(tmp_path: Path, monkeypatch) -> None:
    universe = [UniverseSymbol("AAPL", "US stock", "NASDAQ:AAPL", "AAPL")]

    def fake_universe(name: str):
        return universe

    def fake_loader(symbols: list[str], period: str = "2y", timeframe: str = "D1"):
        candles = []
        start = datetime(2026, 1, 1)
        for index in range(30):
            close = 100.0 if index < 29 else 80.0
            candles.append(
                Candle(
                    datetime=start + timedelta(days=index),
                    open=close,
                    high=close + 1,
                    low=close - 1,
                    close=close,
                    volume=100_000,
                )
            )
        return {symbol: candles for symbol in symbols}

    def fake_detect(candles: list[Candle], technique: str, config, setup: str):
        return VCPEvidence(
            qualified=True,
            status="WAITING",
            score=88,
            pivot=101,
            current_close=candles[-1].close,
            distance_to_pivot_pct=1,
            contractions=[],
            reasons=["Direction: Long", "Synthetic long candidate"],
            failures=[],
        )

    monkeypatch.setattr("filter_pattern.scanner.get_universe", fake_universe)
    monkeypatch.setattr("filter_pattern.scanner.load_yahoo_ohlcv_many", fake_loader)
    monkeypatch.setattr("filter_pattern.scanner.detect_pattern", fake_detect)

    results_path = scan_market(tmp_path / "reports/ema-guard", technique="nhathoai", setup="dd")
    payload = json.loads(results_path.read_text())

    assert payload["qualified_count"] == 0
    assert payload["rejected"][0]["evidence"]["status"] == "rejected"
    assert "EMA21 final-side guard failed" in payload["rejected"][0]["evidence"]["failures"][-1]


def test_scan_market_marks_near_trigger_candidate_with_volume_building(tmp_path: Path, monkeypatch) -> None:
    universe = [UniverseSymbol("AAPL", "US stock", "NASDAQ:AAPL", "AAPL")]

    def fake_universe(name: str):
        return universe

    def fake_loader(symbols: list[str], period: str = "2y", timeframe: str = "D1"):
        candles = []
        start = datetime(2026, 1, 1)
        for index in range(30):
            close = 100.0 if index < 29 else 105.0
            volume = 100_000 if index < 29 else 150_000
            candles.append(
                Candle(
                    datetime=start + timedelta(days=index),
                    open=close,
                    high=close + 1,
                    low=close - 1,
                    close=close,
                    volume=volume,
                )
            )
        return {symbol: candles for symbol in symbols}

    def fake_detect(candles: list[Candle], technique: str, config, setup: str):
        return VCPEvidence(
            qualified=True,
            status="WAITING",
            score=88,
            pivot=106,
            current_close=candles[-1].close,
            distance_to_pivot_pct=1,
            contractions=[],
            reasons=["Direction: Long", "Synthetic triggered candidate"],
            failures=[],
        )

    monkeypatch.setattr("filter_pattern.scanner.get_universe", fake_universe)
    monkeypatch.setattr("filter_pattern.scanner.load_yahoo_ohlcv_many", fake_loader)
    monkeypatch.setattr("filter_pattern.scanner.detect_pattern", fake_detect)

    results_path = scan_market(tmp_path / "reports/volume-signal", technique="nhathoai", setup="bb")
    payload = json.loads(results_path.read_text())

    assert payload["qualified_count"] == 1
    reasons = payload["candidates"][0]["evidence"]["reasons"]
    assert any("Pre-trigger volume building" in reason for reason in reasons)
    assert payload["trigger_warnings"][0]["trigger_warning"]["label"] == "Near break, volume building"


def test_scan_all_market_can_filter_markets_before_download(tmp_path: Path, monkeypatch) -> None:
    universe = [
        UniverseSymbol("AAPL", "US stock", "NASDAQ:AAPL", "AAPL"),
        UniverseSymbol("FPT", "Vietnam stock", "HOSE:FPT", "FPT.VN"),
        UniverseSymbol("BTCUSDT", "Crypto", "BINANCE:BTCUSDT", "BTC-USD"),
    ]
    seen: dict[str, list[str]] = {}

    def fake_universe(name: str):
        return universe

    def fake_loader(symbols: list[str], period: str = "2y", timeframe: str = "D1"):
        seen["symbols"] = symbols
        return {symbol: make_series([20, 12, 6], current_close=96, late_volume=80_000) for symbol in symbols}

    monkeypatch.setattr("filter_pattern.scanner.get_universe", fake_universe)
    monkeypatch.setattr("filter_pattern.scanner.load_yahoo_ohlcv_many", fake_loader)

    results_path = scan_all_market(
        tmp_path / "reports/filtered",
        markets="US stock,Crypto",
        near_match_chart_limit=0,
    )
    payload = json.loads(results_path.read_text())

    assert seen["symbols"] == ["AAPL", "BTC-USD"]
    assert payload["scanned_symbols"] == 2
    assert payload["config"]["markets"] == "US stock,Crypto"


def test_scan_market_records_download_errors(tmp_path: Path, monkeypatch) -> None:
    def fake_loader(symbols: list[str], period: str = "2y", timeframe: str = "D1"):
        return {symbol: ValueError("no data") for symbol in symbols}

    monkeypatch.setattr("filter_pattern.scanner.load_yahoo_ohlcv_many", fake_loader)

    results_path = scan_market(tmp_path / "reports/latest", limit=1)
    payload = json.loads(results_path.read_text())

    assert payload["scanned_symbols"] == 1
    assert payload["qualified_count"] == 0
    assert payload["rejected"][0]["evidence"]["status"] == "data_error"
    assert payload["rejected"][0]["evidence"]["failures"] == ["no data"]


@pytest.fixture
def two_index_symbols(monkeypatch):
    universe = [
        UniverseSymbol("STOXX50", "Index CFD", "EXNESS:STOXX50", "^STOXX50E"),
        UniverseSymbol("US500", "Index CFD", "EXNESS:US500", "^GSPC"),
    ]
    downloaded = {item.yahoo_symbol: make_flat_series() for item in universe}
    monkeypatch.setattr(scanner, "get_universe", lambda _name: universe)
    monkeypatch.setattr(scanner, "load_yahoo_ohlcv_many", lambda *_args, **_kwargs: downloaded)
    monkeypatch.setattr(scanner, "_attach_rrg_references_if_available", lambda *_args: None)
    return universe, downloaded


@pytest.mark.parametrize(
    "scan_fn,timeframe,options",
    [(scan_all_market, "D1", {}), (scan_market, "H4", {"technique": "nhathoai", "setup": "all"})],
)
@pytest.mark.parametrize("failure_stage", ["detect", "candidate_chart", "review_chart"])
def test_scan_discards_all_rows_for_one_failed_symbol(
    tmp_path, monkeypatch, capsys, two_index_symbols, scan_fn, timeframe, options, failure_stage,
):
    _, downloaded = two_index_symbols
    failure = ZeroDivisionError("bad trigger")

    def fake_detect(candles, _technique, _config, setup):
        if failure_stage == "detect" and candles is downloaded["^STOXX50E"] and setup == "sb":
            raise failure
        qualified = setup == "dd" or (setup == "sb" and failure_stage == "candidate_chart")
        return VCPEvidence(
            qualified=qualified,
            status="WAITING" if qualified else "rejected",
            score=88,
            pivot=candles[-1].close + 1,
            current_close=candles[-1].close,
            distance_to_pivot_pct=1,
            contractions=[],
            reasons=["Direction: Long"],
            failures=[],
        )

    def fake_render(result, _candles, chart_dir, _config):
        if failure_stage != "detect" and result.symbol.symbol == "STOXX50" and result.setup == "sb":
            raise failure
        return chart_dir / f"{result.symbol.symbol}_{result.setup}.jpg"

    monkeypatch.setattr(scanner, "detect_pattern", fake_detect)
    monkeypatch.setattr(scanner, "render_chart", fake_render)
    payload = json.loads(scan_fn(tmp_path, timeframe=timeframe, **options).read_text())

    assert {row["symbol"] for row in payload["candidates"]} == {"US500"}
    failed = [row for row in payload["rejected"] if row["symbol"] == "STOXX50"]
    assert len(failed) == 1
    assert failed[0]["setup"] == "sb"
    assert failed[0]["evidence"]["status"] == "data_error"
    assert failed[0]["evidence"]["failures"] == ["ZeroDivisionError: bad trigger"]
    assert capsys.readouterr().out.count("Scan error: symbol=STOXX50 setup=sb ZeroDivisionError: bad trigger") == 1


def test_scan_reraises_last_error_when_every_symbol_with_data_fails(tmp_path, monkeypatch, two_index_symbols):
    universe, downloaded = two_index_symbols
    universe.append(UniverseSymbol("MISSING", "Index CFD", "EXNESS:MISSING", "MISSING"))
    downloaded["MISSING"] = ValueError("download failed")
    last_error = RuntimeError("second detector failure")

    def fake_detect(candles, *_args):
        if candles is downloaded["^STOXX50E"]:
            raise ZeroDivisionError("first detector failure")
        raise last_error

    monkeypatch.setattr(scanner, "detect_pattern", fake_detect)
    with pytest.raises(RuntimeError) as caught:
        scan_all_market(tmp_path)
    assert caught.value is last_error


def test_scan_market_writes_near_match_chart_and_scanned_coverage(tmp_path: Path, monkeypatch) -> None:
    def fake_loader(symbols: list[str], period: str = "2y", timeframe: str = "D1"):
        return {
            symbol: make_series([20, 12, 6], current_close=96, late_volume=80_000, prior_start=79, prior_end=80)
            for symbol in symbols
        }

    monkeypatch.setattr("filter_pattern.scanner.load_yahoo_ohlcv_many", fake_loader)

    results_path = scan_market(tmp_path / "reports/latest", limit=1)
    payload = json.loads(results_path.read_text())
    html = (tmp_path / "reports/latest/index.html").read_text()

    assert payload["qualified_count"] == 0
    assert payload["near_matches"][0]["chart_path"]
    assert Path(payload["near_matches"][0]["chart_path"]).exists()
    assert payload["review_setups"][0]["chart_path"]
    assert Path(payload["review_setups"][0]["chart_path"]).exists()
    assert payload["scanned_symbols_by_market"]["US stock"] == ["AAPL"]
    assert "Scanned Universe (1 symbols)" in html
    assert "AAPL" in html
    assert "near-match VCP chart" in html
    assert "Continue Watching" in html


def test_review_chart_rendering_can_use_process_workers(tmp_path: Path, monkeypatch) -> None:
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

    monkeypatch.setattr(scanner, "ProcessPoolExecutor", FakeExecutor)
    monkeypatch.setattr(scanner, "as_completed", lambda futures: list(futures))

    candles = make_series([20, 12, 6], current_close=96, late_volume=80_000, prior_start=79, prior_end=80)
    evidence = VCPEvidence(
        qualified=False,
        status="rejected",
        score=25,
        pivot=100,
        current_close=96,
        distance_to_pivot_pct=4,
        contractions=[],
        reasons=["Pattern: SB"],
        failures=["Manual review"],
    )
    tasks = []
    for symbol_name in ("EA", "IBM"):
        symbol = SymbolSpec(symbol_name, "US stock", symbol_name, Path(f"{symbol_name}.csv"))
        result = ScanResult(symbol=symbol, timeframe="D1", evidence=evidence, technique="nhathoai", setup="sb")
        tasks.append((f"US stock::{symbol_name}::{symbol_name}::D1::nhathoai::sb", result, candles))

    rendered = _render_review_charts(tasks, tmp_path / "charts", VCPConfig(), chart_workers=2)

    assert set(rendered) == {task[0] for task in tasks}
    assert all(Path(path).exists() for path in rendered.values())
    assert seen["max_workers"] == 2
    assert seen["submit_count"] == 2


def test_review_setup_chart_rows_prioritize_near_trigger_rows() -> None:
    far_rows = [
        {
            "symbol": f"FILL{index}",
            "review_score": 900 - index,
            "evidence": {"score": 95, "distance_to_pivot_pct": 18, "status": "rejected"},
        }
        for index in range(4)
    ]
    near_row = {
        "symbol": "ATOMUSDT",
        "review_score": 350,
        "evidence": {"score": 68, "distance_to_pivot_pct": 2.8, "status": "rejected"},
    }

    selected = _review_setup_chart_rows(far_rows + [near_row], limit=2)

    assert [item["symbol"] for item in selected] == ["ATOMUSDT", "FILL0"]


def test_review_setup_chart_rows_prioritize_low_score_near_trigger_rows() -> None:
    far_rows = [
        {
            "symbol": f"FILL{index}",
            "review_score": 900 - index,
            "evidence": {"score": 95, "distance_to_pivot_pct": 18, "status": "rejected"},
        }
        for index in range(4)
    ]
    near_row = {
        "symbol": "EA",
        "review_score": 75,
        "evidence": {"score": 22, "distance_to_pivot_pct": 0.47, "status": "rejected"},
    }

    selected = _review_setup_chart_rows(far_rows + [near_row], limit=2)

    assert [item["symbol"] for item in selected] == ["EA", "FILL0"]


def test_scan_market_applies_exness_broker_filter(tmp_path: Path, monkeypatch) -> None:
    seen_symbols: list[str] = []

    def fake_loader(symbols: list[str], period: str = "2y", timeframe: str = "D1"):
        seen_symbols.extend(symbols)
        return {symbol: ValueError("no data") for symbol in symbols}

    monkeypatch.setattr("filter_pattern.scanner.load_yahoo_ohlcv_many", fake_loader)

    monkeypatch.setattr(scanner, "load_exness_stocks", lambda: {"source": "live", "stocks": [{"symbol": "AAPL"}]})
    monkeypatch.setattr(scanner, "_attach_rrg_references_if_available", lambda *args: None)
    results_path = scan_market(tmp_path / "reports/latest", limit=8, broker_filter="exness")
    payload = json.loads(results_path.read_text())

    assert "SPY" not in seen_symbols
    assert payload["config"]["broker_filter"] == "exness"


def test_scan_market_preserves_nhathoai_setup_and_reports_rule_evidence(tmp_path: Path, monkeypatch) -> None:
    def fake_loader(symbols: list[str], period: str = "2y", timeframe: str = "D1"):
        return {symbol: make_series([20, 12, 6], current_close=96, late_volume=80_000) for symbol in symbols}

    monkeypatch.setattr("filter_pattern.scanner.load_yahoo_ohlcv_many", fake_loader)

    results_path = scan_market(tmp_path / "reports/latest", limit=1, technique="nhathoai", setup="rb")
    payload = json.loads(results_path.read_text())
    html = (tmp_path / "reports/latest/index.html").read_text()

    assert payload["config"]["technique"] == "nhathoai"
    assert payload["config"]["setup"] == "rb"
    assert payload["qualified_count"] == 0
    assert payload["rejected"][0]["technique"] == "nhathoai"
    assert payload["rejected"][0]["setup"] == "rb"
    assert payload["rejected"][0]["evidence"]["status"] == "rejected"
    assert payload["rejected"][0]["evidence"]["reasons"] or payload["rejected"][0]["evidence"]["failures"]
    assert "Technique: nhathoai" in html
    assert "Setup: rb" in html
    assert 'id="setupFilter"' in html


def test_scan_market_uses_technique_and_setup_from_symbolless_config(tmp_path: Path, monkeypatch) -> None:
    config_path = tmp_path / "market.yml"
    config_path.write_text(
        "timeframe: D1\n"
        "technique: nhathoai\n"
        "setup: rb\n"
        "vcp:\n"
        "  near_pivot_pct: 4\n"
    )

    def fake_loader(symbols: list[str], period: str = "2y", timeframe: str = "D1"):
        return {symbol: make_series([20, 12, 6], current_close=96, late_volume=80_000) for symbol in symbols}

    monkeypatch.setattr("filter_pattern.scanner.load_yahoo_ohlcv_many", fake_loader)

    results_path = scan_market(tmp_path / "reports/latest", config_path=config_path, limit=1)
    payload = json.loads(results_path.read_text())

    assert payload["config"]["technique"] == "nhathoai"
    assert payload["config"]["setup"] == "rb"
    assert payload["config"]["vcp"]["near_pivot_pct"] == 4
    assert payload["rejected"][0]["evidence"]["status"] == "rejected"


def test_scan_market_cli_arguments_override_config_technique_and_setup(tmp_path: Path, monkeypatch) -> None:
    config_path = tmp_path / "market.yml"
    config_path.write_text(
        "timeframe: D1\n"
        "technique: nhathoai\n"
        "setup: rb\n"
    )

    def fake_loader(symbols: list[str], period: str = "2y", timeframe: str = "D1"):
        return {symbol: make_series([20, 12, 6], current_close=96, late_volume=80_000) for symbol in symbols}

    monkeypatch.setattr("filter_pattern.scanner.load_yahoo_ohlcv_many", fake_loader)

    results_path = scan_market(
        tmp_path / "reports/latest",
        config_path=config_path,
        limit=1,
        technique="minervini-vcp",
        setup="all",
    )
    payload = json.loads(results_path.read_text())

    assert payload["config"]["technique"] == "minervini-vcp"
    assert payload["config"]["setup"] == "all"
    assert payload["qualified_count"] == 1


def test_scan_market_expands_all_nhathoai_setups_into_one_filterable_report(tmp_path: Path, monkeypatch) -> None:
    def fake_loader(symbols: list[str], period: str = "2y", timeframe: str = "D1"):
        return {symbol: make_series([20, 12, 6], current_close=96, late_volume=80_000) for symbol in symbols}

    monkeypatch.setattr("filter_pattern.scanner.load_yahoo_ohlcv_many", fake_loader)

    results_path = scan_market(tmp_path / "reports/latest", limit=1, technique="nhathoai", setup="all")
    payload = json.loads(results_path.read_text())
    html = (tmp_path / "reports/latest/index.html").read_text()

    assert payload["config"]["technique"] == "nhathoai"
    assert payload["config"]["setup"] == "all"
    assert payload["scanned_symbols"] == 1
    assert payload["evaluation_count"] == 9
    evaluated = payload["rejected"] + payload["candidates"]
    assert {item["setup"] for item in evaluated} == {
        "dd",
        "fb",
        "sb",
        "bb",
        "rb",
        "irb",
        "arb",
        "vcp",
        "compression",
    }
    assert payload["scanned_symbols_by_market"]["US stock"] == ["AAPL"]
    assert 'id="setupFilter"' in html
    assert '<option value="rb">RB</option>' in html
    assert 'data-setup="rb"' in html


def test_scan_market_does_not_label_flat_market_as_nhathoai_candidate(tmp_path: Path, monkeypatch) -> None:
    def fake_loader(symbols: list[str], period: str = "2y", timeframe: str = "D1"):
        return {symbol: make_flat_series() for symbol in symbols}

    monkeypatch.setattr("filter_pattern.scanner.load_yahoo_ohlcv_many", fake_loader)

    results_path = scan_market(tmp_path / "reports/latest", limit=1, technique="nhathoai", setup="all")
    payload = json.loads(results_path.read_text())

    assert payload["qualified_count"] == 0
    assert payload["evaluation_count"] == 9
    assert all(item["evidence"]["status"] == "rejected" for item in payload["rejected"])


def test_scan_all_market_includes_original_vcp_and_all_nhathoai_setups(tmp_path: Path, monkeypatch) -> None:
    def fake_loader(symbols: list[str], period: str = "2y", timeframe: str = "D1"):
        return {symbol: make_series([20, 12, 6], current_close=96, late_volume=80_000) for symbol in symbols}

    monkeypatch.setattr("filter_pattern.scanner.load_yahoo_ohlcv_many", fake_loader)

    results_path = scan_all_market(tmp_path / "reports/all", limit=1)
    payload = json.loads(results_path.read_text())
    evaluated = payload["rejected"] + payload["candidates"]

    assert payload["config"]["technique"] == "all-patterns"
    assert payload["config"]["setup"] == "all"
    assert payload["evaluation_count"] == 13
    assert {item["setup"] for item in evaluated if item["technique"] == "minervini-vcp"} == {
        "original-vcp",
        "vcp-1c",
        "vcp-2c",
        "vcp-3c",
    }
    assert {item["setup"] for item in evaluated if item["technique"] == "nhathoai"} == {
        "dd",
        "fb",
        "sb",
        "bb",
        "rb",
        "irb",
        "arb",
        "vcp",
        "compression",
    }
    assert (tmp_path / "reports/all/index.html").exists()


def test_shard_universe_splits_symbols_round_robin() -> None:
    universe = [
        UniverseSymbol(f"SYM{index}", "US stock", f"NASDAQ:SYM{index}", f"SYM{index}")
        for index in range(7)
    ]

    shards = [_shard_universe(universe, shard_index=index, shard_count=3) for index in range(3)]

    assert [[item.symbol for item in shard] for shard in shards] == [
        ["SYM0", "SYM3", "SYM6"],
        ["SYM1", "SYM4"],
        ["SYM2", "SYM5"],
    ]


def test_exness_dynamic_scan_skips_unpriceable_stocks_and_publishes_diagnostics(tmp_path, monkeypatch):
    from filter_pattern.report import write_combined_outputs

    catalogue = {
        "source": "relay", "article_updated_at": "2026-12-21T00:00:00Z",
        "fetched_at": "2026-12-21T01:00:00Z",
        "stocks": [{"symbol": symbol} for symbol in ["AAPL", "ANT", "BRK.B", "SPCX"]],
    }
    monkeypatch.setattr(scanner, "load_exness_stocks", lambda: catalogue)
    monkeypatch.setattr(scanner, "_attach_rrg_references_if_available", lambda *args: None)
    seen = []
    def download(symbols, **kwargs):
        seen.extend(symbols)
        return {"AAPL": make_series([20, 12, 6], current_close=96, late_volume=80_000), "BRK-B": [], "ANT": ValueError("no data")}
    monkeypatch.setattr(scanner, "load_yahoo_ohlcv_many", download)
    results = scan_all_market(tmp_path / "shard", universe_name="broad", broker_filter="exness", markets="US stock")
    payload = json.loads(results.read_text())
    assert set(seen) == {"AAPL", "ANT", "BRK-B", "SPCX"}
    assert payload["exness_stocks"]["skipped_missing_data"] == ["ANT", "BRK.B", "SPCX"]
    assert "DIS" in payload["exness_stocks"]["removed"]
    assert "BRK.B" in payload["exness_stocks"]["added"]
    assert all(row["evidence"]["status"] == "data_error" for row in payload["rejected"] if row["symbol"] in {"ANT", "BRK.B", "SPCX"})
    debug = tmp_path / "public/debug/exness_stocks.json"
    html, _ = write_combined_outputs([results], tmp_path / "public/d1/index.html", exness_debug_path=debug)
    assert json.loads(debug.read_text()) == payload["exness_stocks"]
    assert "Exness stock list: 4 symbols (updated 2026-12-21, source relay)" in html.read_text()


@pytest.mark.parametrize("scan_fn", [scan_market, scan_all_market])
def test_dropped_stock_gets_catalogue_sector_and_badge(tmp_path, monkeypatch, scan_fn):
    from bs4 import BeautifulSoup
    from filter_pattern import rrg_dashboard

    catalogue = {"stocks": [{"symbol": "PDD", "industry": "Consumer Discretionary"}]}
    monkeypatch.setattr(scanner, "_market_universe", lambda *args: ([], catalogue))
    monkeypatch.setattr(scanner, "load_yahoo_ohlcv_many", lambda *args, **kwargs: {})
    monkeypatch.setattr(rrg_dashboard, "_safe_load_sp500_constituents", lambda: [])
    previous = tmp_path / "previous.json"
    previous.write_text(json.dumps({"candidates": [{
        "symbol": "PDD", "market": "US stock", "timeframe": "D1", "sector": "Unclassified",
        "evidence": {"score": 90, "status": "WAITING"},
    }]}))
    result = scan_fn(tmp_path / "report", previous_results_path=previous)
    dropped = json.loads(result.read_text())["watchlist_dropped"][0]
    assert dropped["sector"] == "Consumer Discretionary"
    assert dropped["sector_index_sector"] == "Unclassified"
    card = BeautifulSoup(result.with_name("index.html").read_text(), "html.parser").select_one(
        'article[data-status="dropped"][data-symbol="PDD"]'
    )
    assert card.select_one(".sector-badge").get_text() == "Consumer Discretionary"


def test_scan_all_market_no_html_skips_index_html(tmp_path: Path, monkeypatch) -> None:
    from filter_pattern.cli import main

    monkeypatch.setattr(
        "filter_pattern.scanner.load_yahoo_ohlcv_many",
        lambda symbols, period="2y", timeframe="D1": {
            symbol: make_series([20, 12, 6], current_close=96, late_volume=80_000) for symbol in symbols
        },
    )
    monkeypatch.setattr(scanner, "_attach_rrg_references_if_available", lambda *_args: None)

    out_dir = tmp_path / "shard"
    rc = main(["scan-all-market", "--out", str(out_dir), "--limit", "1", "--no-html"])

    assert rc == 0
    assert (out_dir / "results.json").exists()
    assert not (out_dir / "index.html").exists()


def test_preview_only_reviews_writes_preview_only_for_reviews_and_both_for_candidates(
    tmp_path: Path, monkeypatch,
) -> None:
    universe = [
        UniverseSymbol("CAND", "US stock", "NASDAQ:CAND", "CAND"),
        UniverseSymbol("REVW", "US stock", "NASDAQ:REVW", "REVW"),
    ]
    cand_candles = make_series([20, 12, 6], current_close=96, late_volume=80_000)
    rev_candles = make_series([20, 12, 6], current_close=96, late_volume=80_000)
    monkeypatch.setattr(scanner, "get_universe", lambda _name: universe)
    monkeypatch.setattr(scanner, "load_yahoo_ohlcv_many", lambda *_args, **_kwargs: {"CAND": cand_candles, "REVW": rev_candles})
    monkeypatch.setattr(scanner, "_attach_rrg_references_if_available", lambda *_args: None)

    def detect_split(c, _technique, _config, _setup):
        qualified = c is cand_candles
        return VCPEvidence(
            qualified=qualified, status="WAITING" if qualified else "rejected",
            score=90 if qualified else 50, pivot=100, current_close=96, distance_to_pivot_pct=4,
            contractions=[], reasons=["Direction: Long"], failures=[] if qualified else ["review"],
        )

    monkeypatch.setattr(scanner, "detect_pattern", detect_split)
    payload = json.loads(
        scan_market(
            tmp_path / "preview-only", technique="nhathoai", setup="rb", preview_only_reviews=True,
        ).read_text()
    )
    cand_path = Path(payload["candidates"][0]["chart_path"])
    rev_path = Path(payload["review_setups"][0]["chart_path"])
    assert cand_path.exists()
    assert (cand_path.parent / "preview" / cand_path.name).exists()
    assert not rev_path.exists()
    assert (rev_path.parent / "preview" / rev_path.name).exists()

    default_payload = json.loads(
        scan_market(tmp_path / "default-both", technique="nhathoai", setup="rb").read_text()
    )
    default_cand = Path(default_payload["candidates"][0]["chart_path"])
    default_rev = Path(default_payload["review_setups"][0]["chart_path"])
    assert default_cand.exists()
    assert (default_cand.parent / "preview" / default_cand.name).exists()
    assert default_rev.exists()
    assert (default_rev.parent / "preview" / default_rev.name).exists()


def test_parallel_candidate_rendering_preserves_order_and_isolates_failure(
    tmp_path: Path, monkeypatch, capsys,
) -> None:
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

    universe = [
        UniverseSymbol("AAA", "US stock", "NASDAQ:AAA", "AAA"),
        UniverseSymbol("BAD", "US stock", "NASDAQ:BAD", "BAD"),
        UniverseSymbol("CCC", "US stock", "NASDAQ:CCC", "CCC"),
    ]
    series_map = {item.yahoo_symbol: make_flat_series() for item in universe}
    monkeypatch.setattr(scanner, "get_universe", lambda _name: universe)
    monkeypatch.setattr(scanner, "load_yahoo_ohlcv_many", lambda *_args, **_kwargs: series_map)
    monkeypatch.setattr(scanner, "_attach_rrg_references_if_available", lambda *_args: None)
    monkeypatch.setattr(scanner, "ProcessPoolExecutor", FakeExecutor)
    monkeypatch.setattr(scanner, "as_completed", lambda futures: list(reversed(futures)))

    scores = {id(series_map["AAA"]): 95, id(series_map["BAD"]): 90, id(series_map["CCC"]): 85}

    def fake_detect(c, _technique, _config, setup):
        return VCPEvidence(
            qualified=True, status="WAITING", score=scores[id(c)] if setup == "dd" else scores[id(c)] - 1,
            pivot=c[-1].close + 1, current_close=c[-1].close, distance_to_pivot_pct=1,
            contractions=[], reasons=["Direction: Long"], failures=[],
        )

    def fake_render(result, _candles, chart_dir, _config):
        if result.symbol.symbol == "BAD" and result.setup == "sb":
            raise RuntimeError("boom")
        return chart_dir / f"{result.symbol.symbol}_{result.setup}.jpg"

    monkeypatch.setattr(scanner, "detect_pattern", fake_detect)
    monkeypatch.setattr(scanner, "render_chart", fake_render)

    payload = json.loads(
        scan_market(tmp_path / "parallel", technique="nhathoai", setup="all", chart_workers=3).read_text()
    )

    assert seen["max_workers"] == 3
    assert [(row["symbol"], row["evidence"]["score"]) for row in payload["candidates"][:2]] == [
        ("AAA", 95), ("AAA", 94),
    ]
    assert [row["symbol"] for row in payload["candidates"]] == ["AAA"] * 9 + ["CCC"] * 9
    assert all(row["chart_path"] for row in payload["candidates"])
    failed = [row for row in payload["rejected"] if row["symbol"] == "BAD"]
    assert len(failed) == 1
    assert failed[0]["setup"] == "sb"
    assert failed[0]["evidence"]["status"] == "data_error"
    assert failed[0]["evidence"]["failures"] == ["RuntimeError: boom"]
    assert capsys.readouterr().out.count("Scan error: symbol=BAD setup=sb RuntimeError: boom") == 1


def test_parallel_rendering_matches_original_order_slots_and_errors(tmp_path: Path, monkeypatch) -> None:
    universe = [
        UniverseSymbol("AAA", "US stock", "NASDAQ:AAA", "AAA"),
        UniverseSymbol("BAD_CAND", "US stock", "NASDAQ:BAD_CAND", "BAD_CAND"),
        UniverseSymbol("MID", "US stock", "NASDAQ:MID", "MID"),
        UniverseSymbol("BAD_REV", "US stock", "NASDAQ:BAD_REV", "BAD_REV"),
        UniverseSymbol("ZZZ", "US stock", "NASDAQ:ZZZ", "ZZZ"),
    ]
    series_map = {item.yahoo_symbol: make_flat_series() for item in universe}
    by_id = {id(candles): sym for sym, candles in series_map.items()}
    monkeypatch.setattr(scanner, "get_universe", lambda _name: universe)
    monkeypatch.setattr(scanner, "load_yahoo_ohlcv_many", lambda *_args, **_kwargs: series_map)
    monkeypatch.setattr(scanner, "_attach_rrg_references_if_available", lambda *_args: None)

    def fake_detect(candles, _technique, _config, setup):
        sym = by_id[id(candles)]
        close = candles[-1].close
        if sym == "AAA":
            if setup == "dd":
                return VCPEvidence(True, "WAITING", 90, close + 1, close, 1.0, [], ["Direction: Long"], [])
            if setup == "fb":
                return VCPEvidence(False, "rejected", 40, close + 2, close, 2.0, [], ["Direction: Long"], ["review"])
        elif sym == "BAD_CAND":
            # dd has lower score than sb, but dd is earlier in scan order and must be reported.
            if setup == "dd":
                return VCPEvidence(True, "WAITING", 70, close + 1, close, 1.0, [], ["Direction: Long"], [])
            if setup == "sb":
                return VCPEvidence(True, "WAITING", 99, close + 1, close, 1.0, [], ["Direction: Long"], [])
            if setup == "fb":
                # Highest near-match score so a bug would let BAD_CAND steal the limited near-match/review slot.
                return VCPEvidence(False, "rejected", 98, close + 0.1, close, 0.1, [], ["Direction: Long"], ["review"])
        elif sym == "MID":
            if setup == "dd":
                return VCPEvidence(True, "WAITING", 85, close + 1, close, 1.0, [], ["Direction: Long"], [])
            if setup == "fb":
                return VCPEvidence(False, "rejected", 75, close + 1, close, 1.0, [], ["Direction: Long"], ["review"])
        elif sym == "BAD_REV":
            if setup == "dd":
                return VCPEvidence(True, "WAITING", 80, close + 1, close, 1.0, [], ["Direction: Long"], [])
            if setup == "fb":
                return VCPEvidence(False, "rejected", 78, close + 0.5, close, 0.5, [], ["Direction: Long"], ["review"])
        elif sym == "ZZZ":
            if setup == "fb":
                return VCPEvidence(False, "rejected", 60, close + 2, close, 2.0, [], ["Direction: Long"], ["review"])
        return VCPEvidence(False, "rejected", 0, close + 15, close, 15.0, [], [], ["far"])

    rendered_calls: list[tuple[str, str]] = []

    def fake_render(result, _candles, chart_dir, _config):
        rendered_calls.append((result.symbol.symbol, result.setup))
        if result.symbol.symbol == "BAD_CAND" and result.setup in {"dd", "sb"}:
            raise RuntimeError(f"cand fail {result.setup}")
        if result.symbol.symbol == "BAD_REV" and result.setup == "fb":
            raise RuntimeError("rev fail fb")
        return chart_dir / f"{result.symbol.symbol}_{result.setup}.jpg"

    monkeypatch.setattr(scanner, "detect_pattern", fake_detect)
    monkeypatch.setattr(scanner, "render_chart", fake_render)

    class FakeFuture:
        def __init__(self, result):
            self._result = result

        def result(self):
            return self._result

    seen_workers: list[int] = []

    class FakeExecutor:
        def __init__(self, max_workers: int):
            seen_workers.append(max_workers)

        def __enter__(self):
            return self

        def __exit__(self, _exc_type, _exc, _tb):
            return False

        def submit(self, fn, *args):
            return FakeFuture(fn(*args))

    # Reverse completion order to ensure results are independent of pool finish order.
    monkeypatch.setattr(scanner, "ProcessPoolExecutor", FakeExecutor)
    monkeypatch.setattr(scanner, "as_completed", lambda futures: list(reversed(futures)))

    def normalize(payload: dict, out_dir: Path) -> dict:
        raw = json.dumps(payload).replace(str(out_dir), "<OUT>")
        data = json.loads(raw)
        data.pop("generated_at", None)
        if "config" in data:
            data["config"].pop("chart_workers", None)
        return data

    def run_with_workers(workers: int) -> dict:
        rendered_calls.clear()
        out_dir = tmp_path / f"w{workers}"
        path = scan_market(
            out_dir, technique="nhathoai", setup="all",
            near_match_chart_limit=2, chart_workers=workers,
        )
        return normalize(json.loads(path.read_text()), out_dir)

    p1 = run_with_workers(1)
    calls_1 = list(rendered_calls)
    p4 = run_with_workers(4)
    calls_4 = list(rendered_calls)

    assert p1 == p4
    assert seen_workers

    # Exact candidate order: score descending with BAD_CAND and BAD_REV removed.
    assert [row["symbol"] for row in p1["candidates"]] == ["AAA", "MID"]
    assert all(row["chart_path"] for row in p1["candidates"])

    # Exact rejected order matching 8901f221: BAD_CAND's data_error stays in scan order
    # between AAA and MID (with scan-order setup "dd", not higher-score "sb"),
    # and BAD_REV's review-failure data_error is appended after surviving rejections.
    errors = [(idx, row["symbol"], row["setup"], row["evidence"]["failures"])
              for idx, row in enumerate(p1["rejected"])
              if row["evidence"]["status"] == "data_error"]
    assert errors == [
        (8, "BAD_CAND", "dd", ["RuntimeError: cand fail dd"]),
        (len(p1["rejected"]) - 1, "BAD_REV", "fb", ["RuntimeError: rev fail fb"]),
    ]
    assert p1["rejected"][7]["symbol"] == "AAA"
    assert p1["rejected"][9]["symbol"] == "MID"

    # BAD_CAND must never consume a near-match/review chart slot.
    assert ("BAD_CAND", "fb") not in calls_1
    assert ("BAD_CAND", "fb") not in calls_4
    near_charts = {(row["symbol"], row["setup"]): bool(row.get("chart_path")) for row in p1["near_matches"]}
    assert ("BAD_CAND", "fb") not in near_charts
    assert near_charts[("MID", "fb")] is True
    assert near_charts[("ZZZ", "fb")] is True

    # Verify a failing candidate cannot steal a capped review/near-match slot from a survivor.
    cand_bad = ScanResult(
        SymbolSpec("BAD_CAND", "US stock", "NASDAQ:BAD_CAND", Path("bad")), "D1",
        VCPEvidence(True, "WAITING", 90, 101, 100, 1.0, [], ["Direction: Long"], []),
        technique="nhathoai", setup="dd",
    )
    rev_bad = ScanResult(
        SymbolSpec("BAD_CAND", "US stock", "NASDAQ:BAD_CAND", Path("bad")), "D1",
        VCPEvidence(False, "rejected", 98, 100.1, 100, 0.1, [], ["Direction: Long"], ["review"]),
        technique="nhathoai", setup="fb",
    )
    rev_good = ScanResult(
        SymbolSpec("GOOD", "US stock", "NASDAQ:GOOD", Path("good")), "D1",
        VCPEvidence(False, "rejected", 60, 102, 100, 2.0, [], ["Direction: Long"], ["review"]),
        technique="nhathoai", setup="fb",
    )
    cand_row = cand_bad.to_json()
    rev_bad_row = rev_bad.to_json()
    rev_good_row = rev_good.to_json()
    candles = make_flat_series()
    slot_payload = scanner._payload_with_near_match_charts(
        [cand_row],
        [rev_bad_row, rev_good_row],
        {"timeframe": "D1"},
        {scanner._result_key(rev_bad_row): (rev_bad, candles), scanner._result_key(rev_good_row): (rev_good, candles)},
        tmp_path / "slots",
        VCPConfig(),
        near_match_chart_limit=1,
        review_setup_chart_limit=1,
        chart_workers=4,
        candidate_candles={scanner._result_key(cand_row): (cand_bad, candles)},
        symbol_order={
            ("US stock", "BAD_CAND", "NASDAQ:BAD_CAND"): 1,
            ("US stock", "GOOD", "NASDAQ:GOOD"): 2,
        },
    )
    assert slot_payload["near_matches"][0]["symbol"] == "GOOD"
    assert slot_payload["near_matches"][0]["chart_path"]
    assert slot_payload["review_setups"][0]["symbol"] == "GOOD"
    assert slot_payload["review_setups"][0]["chart_path"]
    assert slot_payload["rejected"][0]["symbol"] == "BAD_CAND"
    assert slot_payload["rejected"][0]["evidence"]["status"] == "data_error"


@pytest.mark.parametrize("scan_fn", [scan_market, scan_all_market])
@pytest.mark.parametrize("workers", [1, 2])
def test_market_scanners_forward_chart_workers_to_rrg_rendering(
    tmp_path: Path, monkeypatch, scan_fn, workers,
) -> None:
    universe = [
        UniverseSymbol("STOXX50", "Index CFD", "EXNESS:STOXX50", "^STOXX50E"),
        UniverseSymbol("US500", "Index CFD", "EXNESS:US500", "^GSPC"),
    ]
    downloaded = {item.yahoo_symbol: make_flat_series() for item in universe}
    seen: list[int | None] = []

    def fake_attach(payload, _out_dir, _timeframe="D1", exness_catalog=None, chart_workers=None):
        seen.append(chart_workers)
        return payload

    monkeypatch.setenv("CHART_RENDER_WORKERS", "5")
    monkeypatch.setattr(scanner, "get_universe", lambda _name: universe)
    monkeypatch.setattr(scanner, "load_yahoo_ohlcv_many", lambda *_args, **_kwargs: downloaded)
    monkeypatch.setattr("filter_pattern.rrg_dashboard.attach_rrg_references", fake_attach)
    monkeypatch.setattr(scanner, "detect_pattern", lambda c, *_a: VCPEvidence(
        False, "rejected", 10, c[-1].close + 5, c[-1].close, 5.0, [], [], ["review"],
    ))

    scan_fn(tmp_path / f"w{workers}", chart_workers=workers)

    assert seen == [workers]


def test_attach_rrg_references_if_available_keeps_env_fallback(tmp_path: Path, monkeypatch) -> None:
    seen: list[int | None] = []

    def fake_attach(payload, _out_dir, _timeframe="D1", exness_catalog=None, chart_workers=None):
        seen.append(chart_workers)
        return payload

    monkeypatch.setattr("filter_pattern.rrg_dashboard.attach_rrg_references", fake_attach)

    scanner._attach_rrg_references_if_available({}, tmp_path, "D1")

    assert seen == [None]


def test_scan_last_symbol_error_uses_scan_order_not_render_phase(
    tmp_path: Path, monkeypatch, two_index_symbols,
) -> None:
    _, downloaded = two_index_symbols
    detect_err = ZeroDivisionError("later detect failure")
    chart_err = RuntimeError("earlier candidate chart failure")

    def fake_detect(candles, _technique, _config, setup):
        if candles is downloaded["^GSPC"]:
            raise detect_err
        if setup == "dd":
            return VCPEvidence(True, "WAITING", 90, candles[-1].close + 1, candles[-1].close, 1.0, [], ["Direction: Long"], [])
        return VCPEvidence(False, "rejected", 10, candles[-1].close + 5, candles[-1].close, 5.0, [], [], ["review"])

    def fake_render(_result, _candles, _chart_dir, _config):
        raise chart_err

    monkeypatch.setattr(scanner, "detect_pattern", fake_detect)
    monkeypatch.setattr(scanner, "render_chart", fake_render)

    with pytest.raises(ZeroDivisionError) as caught:
        scan_market(tmp_path, technique="nhathoai", setup="all", chart_workers=2)
    assert caught.value is detect_err


@pytest.mark.parametrize("workers", [1, 4])
def test_mixed_candidate_chart_and_later_detect_failure_reports_earlier_setup(
    tmp_path: Path, monkeypatch, capsys, workers: int,
) -> None:
    universe = [
        UniverseSymbol("AAA", "US stock", "NASDAQ:AAA", "AAA"),
        UniverseSymbol("BAD", "US stock", "NASDAQ:BAD", "BAD"),
        UniverseSymbol("ZZZ", "US stock", "NASDAQ:ZZZ", "ZZZ"),
    ]
    series_map = {item.yahoo_symbol: make_flat_series() for item in universe}
    by_id = {id(candles): sym for sym, candles in series_map.items()}
    monkeypatch.setattr(scanner, "get_universe", lambda _name: universe)
    monkeypatch.setattr(scanner, "load_yahoo_ohlcv_many", lambda *_args, **_kwargs: series_map)
    monkeypatch.setattr(scanner, "_attach_rrg_references_if_available", lambda *_args: None)

    def fake_detect(candles, _technique, _config, setup):
        sym = by_id[id(candles)]
        close = candles[-1].close
        if sym == "BAD":
            if setup in {"dd", "fb"}:
                return VCPEvidence(True, "WAITING", 90 if setup == "fb" else 70, close + 1, close, 1.0, [], ["Direction: Long"], [])
            if setup == "sb":
                raise ValueError("later detect fail")
        if setup == "dd":
            return VCPEvidence(True, "WAITING", 80, close + 1, close, 1.0, [], ["Direction: Long"], [])
        return VCPEvidence(False, "rejected", 10, close + 5, close, 5.0, [], ["Direction: Long"], ["review"])

    rendered_calls: list[tuple[str, str]] = []

    def fake_render(result, _candles, chart_dir, _config):
        rendered_calls.append((result.symbol.symbol, result.setup))
        if result.symbol.symbol == "BAD" and result.setup in {"dd", "fb"}:
            raise RuntimeError(f"earlier chart fail {result.setup}")
        return chart_dir / f"{result.symbol.symbol}_{result.setup}.jpg"

    class FakeFuture:
        def __init__(self, result):
            self._result = result

        def result(self):
            return self._result

    seen_workers: list[int] = []

    class FakeExecutor:
        def __init__(self, max_workers: int):
            seen_workers.append(max_workers)

        def __enter__(self):
            return self

        def __exit__(self, _exc_type, _exc, _tb):
            return False

        def submit(self, fn, *args):
            return FakeFuture(fn(*args))

    monkeypatch.setattr(scanner, "detect_pattern", fake_detect)
    monkeypatch.setattr(scanner, "render_chart", fake_render)
    monkeypatch.setattr(scanner, "ProcessPoolExecutor", FakeExecutor)
    monkeypatch.setattr(scanner, "as_completed", lambda futures: list(reversed(futures)))

    payload = json.loads(
        scan_market(tmp_path / f"w{workers}", technique="nhathoai", setup="all", chart_workers=workers).read_text()
    )

    assert [row["symbol"] for row in payload["candidates"]] == ["AAA", "ZZZ"]
    errors = [
        (idx, row)
        for idx, row in enumerate(payload["rejected"])
        if row["symbol"] == "BAD"
    ]
    assert len(errors) == 1
    bad_idx, bad_row = errors[0]
    assert bad_row["evidence"]["status"] == "data_error"
    assert bad_row["setup"] == "dd"
    assert bad_row["evidence"]["failures"] == ["RuntimeError: earlier chart fail dd"]
    assert payload["rejected"][bad_idx - 1]["symbol"] == "AAA"
    assert payload["rejected"][bad_idx + 1]["symbol"] == "ZZZ"
    assert ("BAD", "dd") in rendered_calls
    assert ("BAD", "fb") not in rendered_calls
    if workers > 1:
        assert seen_workers
    else:
        assert not seen_workers
    assert capsys.readouterr().out.count("Scan error: symbol=BAD ") == 1


def test_earlier_candidate_charts_ok_and_later_detect_failure_reports_detect_setup(
    tmp_path: Path, monkeypatch, capsys,
) -> None:
    universe = [
        UniverseSymbol("AAA", "US stock", "NASDAQ:AAA", "AAA"),
        UniverseSymbol("BAD", "US stock", "NASDAQ:BAD", "BAD"),
        UniverseSymbol("ZZZ", "US stock", "NASDAQ:ZZZ", "ZZZ"),
    ]
    series_map = {item.yahoo_symbol: make_flat_series() for item in universe}
    by_id = {id(candles): sym for sym, candles in series_map.items()}
    monkeypatch.setattr(scanner, "get_universe", lambda _name: universe)
    monkeypatch.setattr(scanner, "load_yahoo_ohlcv_many", lambda *_args, **_kwargs: series_map)
    monkeypatch.setattr(scanner, "_attach_rrg_references_if_available", lambda *_args: None)

    def fake_detect(candles, _technique, _config, setup):
        sym = by_id[id(candles)]
        close = candles[-1].close
        if sym == "BAD":
            if setup in {"dd", "fb"}:
                return VCPEvidence(True, "WAITING", 85, close + 1, close, 1.0, [], ["Direction: Long"], [])
            if setup == "sb":
                raise ValueError("later detect fail")
        if setup == "dd":
            return VCPEvidence(True, "WAITING", 80, close + 1, close, 1.0, [], ["Direction: Long"], [])
        return VCPEvidence(False, "rejected", 10, close + 5, close, 5.0, [], ["Direction: Long"], ["review"])

    rendered_calls: list[tuple[str, str]] = []

    def fake_render(result, _candles, chart_dir, _config):
        rendered_calls.append((result.symbol.symbol, result.setup))
        return chart_dir / f"{result.symbol.symbol}_{result.setup}.jpg"

    class FakeFuture:
        def __init__(self, result):
            self._result = result

        def result(self):
            return self._result

    class FakeExecutor:
        def __init__(self, max_workers: int):
            self.max_workers = max_workers

        def __enter__(self):
            return self

        def __exit__(self, _exc_type, _exc, _tb):
            return False

        def submit(self, fn, *args):
            return FakeFuture(fn(*args))

    monkeypatch.setattr(scanner, "detect_pattern", fake_detect)
    monkeypatch.setattr(scanner, "render_chart", fake_render)
    monkeypatch.setattr(scanner, "ProcessPoolExecutor", FakeExecutor)
    monkeypatch.setattr(scanner, "as_completed", lambda futures: list(reversed(futures)))

    payload = json.loads(
        scan_market(tmp_path / "detect_fail", technique="nhathoai", setup="all", chart_workers=4).read_text()
    )

    assert [row["symbol"] for row in payload["candidates"]] == ["AAA", "ZZZ"]
    bad_rows = [
        (idx, row)
        for idx, row in enumerate(payload["rejected"])
        if row["symbol"] == "BAD"
    ]
    assert len(bad_rows) == 1
    bad_idx, bad_row = bad_rows[0]
    assert bad_row["evidence"]["status"] == "data_error"
    assert bad_row["setup"] == "sb"
    assert bad_row["evidence"]["failures"] == ["ValueError: later detect fail"]
    assert payload["rejected"][bad_idx - 1]["symbol"] == "AAA"
    assert payload["rejected"][bad_idx + 1]["symbol"] == "ZZZ"
    assert [call for call in rendered_calls if call[0] == "BAD"] == [("BAD", "dd"), ("BAD", "fb")]
    assert capsys.readouterr().out.count("Scan error: symbol=BAD setup=sb ValueError: later detect fail") == 1


@pytest.mark.parametrize("scan_fn", [scan_market, scan_all_market])
@pytest.mark.parametrize("explicit_workers", [None, 1, 3])
def test_market_scanners_default_and_explicit_chart_workers(
    tmp_path: Path, monkeypatch, scan_fn, explicit_workers: int | None,
) -> None:
    universe = [
        UniverseSymbol("STOXX50", "Index CFD", "EXNESS:STOXX50", "^STOXX50E"),
        UniverseSymbol("US500", "Index CFD", "EXNESS:US500", "^GSPC"),
    ]
    downloaded = {item.yahoo_symbol: make_flat_series() for item in universe}
    seen_rrg: list[int | None] = []
    seen_pattern: list[int] = []
    real_render_tasks = scanner._render_chart_tasks

    def fake_attach(payload, _out_dir, _timeframe="D1", exness_catalog=None, chart_workers=None):
        seen_rrg.append(chart_workers)
        return payload

    def spy_render_tasks(render_tasks, chart_dir, vcp_config, chart_workers=1):
        seen_pattern.append(chart_workers)
        return real_render_tasks(render_tasks, chart_dir, vcp_config, chart_workers=1)

    monkeypatch.setenv("CHART_RENDER_WORKERS", "5")
    monkeypatch.setattr(scanner, "get_universe", lambda _name: universe)
    monkeypatch.setattr(scanner, "load_yahoo_ohlcv_many", lambda *_args, **_kwargs: downloaded)
    monkeypatch.setattr("filter_pattern.rrg_dashboard.attach_rrg_references", fake_attach)
    monkeypatch.setattr(scanner, "_render_chart_tasks", spy_render_tasks)
    monkeypatch.setattr(scanner, "detect_pattern", lambda c, *_a: VCPEvidence(
        False, "rejected", 10, c[-1].close + 5, c[-1].close, 5.0, [], [], ["review"],
    ))
    monkeypatch.setattr(scanner, "render_chart", lambda result, _c, chart_dir, _cfg: chart_dir / f"{result.symbol.symbol}.jpg")

    out_dir = tmp_path / f"w_{explicit_workers}"
    if explicit_workers is None:
        results_path = scan_fn(out_dir)
    else:
        results_path = scan_fn(out_dir, chart_workers=explicit_workers)

    payload = json.loads(results_path.read_text())
    expected_pattern = 1 if explicit_workers is None else explicit_workers
    assert payload["config"]["chart_workers"] == expected_pattern
    assert seen_pattern == [expected_pattern]
    assert seen_rrg == [explicit_workers]
