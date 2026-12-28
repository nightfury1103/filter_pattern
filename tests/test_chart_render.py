from __future__ import annotations

from pathlib import Path

from PIL import Image

from filter_pattern.chart import render_chart
from filter_pattern.detector import detect_pattern
from filter_pattern.models import ScanResult, SymbolSpec, VCPConfig
from filter_pattern.rrg_dashboard import RRGSelection, _render_stock_rrg_proof
from tests.test_detector import make_series


def _sample_result(timeframe: str = "D1") -> tuple[ScanResult, list, VCPConfig]:
    config = VCPConfig()
    candles = make_series([20, 12, 6], current_close=96, late_volume=80_000)
    evidence = detect_pattern(candles, "minervini-vcp", config, "original-vcp")
    symbol = SymbolSpec("AAPL", "US stock", "NASDAQ:AAPL", Path("yahoo:AAPL"))
    result = ScanResult(symbol=symbol, timeframe=timeframe, evidence=evidence, technique="minervini-vcp", setup="original-vcp")
    return result, candles, config


def test_render_chart_default_writes_full_and_preview_with_expected_dimensions(tmp_path: Path) -> None:
    result, candles, config = _sample_result("D1")

    output_path = render_chart(result, candles, tmp_path / "charts", config)
    preview_path = output_path.parent / "preview" / output_path.name

    assert output_path.exists()
    assert preview_path.exists()
    assert Image.open(output_path).size == (1920, 1080)
    assert Image.open(preview_path).size == (1024, 576)


def test_render_chart_h4_keeps_expected_dimensions(tmp_path: Path) -> None:
    result, candles, config = _sample_result("H4")

    output_path = render_chart(result, candles, tmp_path / "charts", config)
    preview_path = output_path.parent / "preview" / output_path.name

    assert output_path.exists()
    assert preview_path.exists()
    assert Image.open(output_path).size == (2160, 1140)
    assert Image.open(preview_path).size == (1152, 608)


def test_render_chart_preview_only_writes_only_preview(tmp_path: Path) -> None:
    result, candles, config = _sample_result("D1")

    output_path = render_chart(result, candles, tmp_path / "charts", config, preview_only=True)
    preview_path = output_path.parent / "preview" / output_path.name

    assert not output_path.exists()
    assert preview_path.exists()
    assert Image.open(preview_path).size == (1024, 576)


def test_rrg_proof_keeps_full_and_preview_dimensions(tmp_path: Path) -> None:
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

    output_path = _render_stock_rrg_proof(selected, [selected], tmp_path / "rrg")
    preview_path = output_path.parent / "preview" / output_path.name

    assert output_path.exists()
    assert preview_path.exists()
    assert Image.open(output_path).size == (2925, 1680)
    assert Image.open(preview_path).size == (1404, 806)
