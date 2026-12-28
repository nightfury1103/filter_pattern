from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path

from .direction_backtest import run_direction_backtest
from .compass_research import run_compass_research
from .report import (
    DEFAULT_SITE_SIZE_LIMIT_BYTES,
    validate_published_site,
    write_combined_html_report,
    write_combined_outputs,
    write_html_report,
    write_site_index,
    write_watchlist_state,
)
from .rrg_dashboard import build_crypto_rrg_demo, build_crypto_rrg_overview, build_usstock_rrg_demo, build_vnstock_rrg_demo
from .scanner import scan_all_csv, scan_all_market, scan_csv, scan_market
from .techniques import NHATHOAI_SETUP_CHOICES, TECHNIQUE_CHOICES


def _default_chart_workers() -> int:
    raw = os.environ.get("CHART_RENDER_WORKERS", "1")
    try:
        return max(1, int(raw))
    except ValueError:
        return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="D1/H4 pattern scanner and proof report")
    subparsers = parser.add_subparsers(dest="command", required=True)

    scan_parser = subparsers.add_parser("scan", help="scan configured symbols and generate report artifacts")
    scan_parser.add_argument("--config", required=True, help="YAML config path")
    scan_parser.add_argument("--timeframe", default="D1", choices=["D1", "H4"], help="timeframe to scan")
    scan_parser.add_argument("--out", required=True, help="output directory")
    scan_parser.add_argument(
        "--technique",
        default=None,
        choices=TECHNIQUE_CHOICES,
        help="pattern technique to scan; defaults to config.yml technique, or minervini-vcp",
    )
    scan_parser.add_argument(
        "--setup",
        default=None,
        choices=NHATHOAI_SETUP_CHOICES,
        help="setup name for --technique nhathoai; defaults to config.yml setup, or all",
    )

    all_csv_parser = subparsers.add_parser(
        "scan-all",
        help="scan TradingView CSV exports once for original VCP plus every implemented setup",
    )
    all_csv_parser.add_argument("--config", required=True, help="YAML config path with TradingView CSV exports")
    all_csv_parser.add_argument("--timeframe", default="D1", choices=["D1", "H4"], help="timeframe to scan")
    all_csv_parser.add_argument("--out", required=True, help="output directory")

    market_parser = subparsers.add_parser("scan-market", help="download and scan a curated cross-market universe")
    market_parser.add_argument("--config", help="optional YAML config; VCP thresholds plus technique/setup defaults are used")
    market_parser.add_argument("--timeframe", default="D1", choices=["D1", "H4"], help="timeframe to scan")
    market_parser.add_argument("--out", required=True, help="output directory")
    market_parser.add_argument("--period", default="2y", help="Yahoo Finance history period, for example 1y, 2y, 5y")
    market_parser.add_argument(
        "--universe",
        default="default",
        choices=["default", "sp500", "broad"],
        help="symbol universe to scan",
    )
    market_parser.add_argument(
        "--broker",
        default="all",
        choices=["all", "exness"],
        help="filter selected markets to symbols supported by a broker",
    )
    market_parser.add_argument(
        "--data-provider",
        default="yahoo",
        choices=["yahoo", "mixed", "ccxt", "vnstock"],
        help="market data provider: yahoo, mixed (VNStock for Vietnam + CCXT for crypto), ccxt, or vnstock",
    )
    market_parser.add_argument(
        "--markets",
        default="all",
        help="comma-separated market filter, for example: 'US stock,Commodity,Forex,Crypto'",
    )
    market_parser.add_argument(
        "--near-match-chart-limit",
        type=int,
        default=20,
        help="maximum number of rejected near-match proof charts to render",
    )
    market_parser.add_argument(
        "--chart-workers",
        type=int,
        default=_default_chart_workers(),
        help="parallel workers for chart rendering",
    )
    market_parser.add_argument(
        "--preview-only-reviews",
        action="store_true",
        help="write only preview images for review and near-match pattern charts",
    )
    market_parser.add_argument(
        "--previous-results",
        help="previous results.json to compare against for watchlist change tracking",
    )
    market_parser.add_argument(
        "--technique",
        default=None,
        choices=TECHNIQUE_CHOICES,
        help="pattern technique to scan; defaults to config.yml technique, or minervini-vcp",
    )
    market_parser.add_argument(
        "--setup",
        default=None,
        choices=NHATHOAI_SETUP_CHOICES,
        help="setup name for --technique nhathoai; defaults to config.yml setup, or all",
    )
    market_parser.add_argument("--limit", type=int, help="scan only the first N universe symbols")
    market_parser.add_argument("--shard-index", type=int, default=0, help="zero-based shard index for parallel scans")
    market_parser.add_argument("--shard-count", type=int, default=1, help="total number of parallel scan shards")

    all_market_parser = subparsers.add_parser(
        "scan-all-market",
        help="download once and scan original VCP plus every implemented Nhật Hoài setup",
    )
    all_market_parser.add_argument("--config", help="optional YAML config; VCP thresholds are used")
    all_market_parser.add_argument("--timeframe", default="D1", choices=["D1", "H4"], help="timeframe to scan")
    all_market_parser.add_argument("--out", required=True, help="output directory")
    all_market_parser.add_argument("--period", default="2y", help="Yahoo Finance history period, for example 1y, 2y, 5y")
    all_market_parser.add_argument(
        "--universe",
        default="default",
        choices=["default", "sp500", "broad"],
        help="symbol universe to scan",
    )
    all_market_parser.add_argument(
        "--broker",
        default="all",
        choices=["all", "exness"],
        help="filter selected markets to symbols supported by a broker",
    )
    all_market_parser.add_argument(
        "--data-provider",
        default="yahoo",
        choices=["yahoo", "mixed", "ccxt", "vnstock"],
        help="market data provider: yahoo, mixed (VNStock for Vietnam + CCXT for crypto), ccxt, or vnstock",
    )
    all_market_parser.add_argument(
        "--markets",
        default="all",
        help="comma-separated market filter, for example: 'US stock,Commodity,Forex,Crypto'",
    )
    all_market_parser.add_argument(
        "--near-match-chart-limit",
        type=int,
        default=20,
        help="maximum number of rejected near-match proof charts to render",
    )
    all_market_parser.add_argument(
        "--chart-workers",
        type=int,
        default=_default_chart_workers(),
        help="parallel workers for chart rendering",
    )
    all_market_parser.add_argument(
        "--preview-only-reviews",
        action="store_true",
        help="write only preview images for review and near-match pattern charts",
    )
    all_market_parser.add_argument(
        "--no-html",
        action="store_true",
        help="skip writing index.html for CI shard scans whose HTML is not published",
    )
    all_market_parser.add_argument(
        "--previous-results",
        help="previous results.json to compare against for watchlist change tracking",
    )
    all_market_parser.add_argument("--limit", type=int, help="scan only the first N universe symbols")
    all_market_parser.add_argument("--shard-index", type=int, default=0, help="zero-based shard index for parallel scans")
    all_market_parser.add_argument("--shard-count", type=int, default=1, help="total number of parallel scan shards")

    direction_backtest_parser = subparsers.add_parser(
        "direction-backtest",
        help="backtest the direction authority across a selected market universe",
    )
    direction_backtest_parser.add_argument("--out", required=True, help="output directory")
    direction_backtest_parser.add_argument("--timeframe", default="D1", choices=["D1", "H4"], help="timeframe to backtest")
    direction_backtest_parser.add_argument("--period", default="5y", help="history period, for example 2y, 5y, 10y")
    direction_backtest_parser.add_argument(
        "--universe",
        default="default",
        choices=["default", "sp500", "broad"],
        help="symbol universe to backtest",
    )
    direction_backtest_parser.add_argument(
        "--markets",
        default="all",
        help="comma-separated market filter, for example: 'US stock,Commodity,Forex,Crypto'",
    )
    direction_backtest_parser.add_argument(
        "--data-provider",
        default="yahoo",
        choices=["yahoo", "mixed", "ccxt", "vnstock"],
        help="market data provider",
    )
    direction_backtest_parser.add_argument("--limit", type=int, help="backtest only the first N universe symbols")
    direction_backtest_parser.add_argument("--horizon", type=int, default=20, help="forward bars used to score direction")
    direction_backtest_parser.add_argument("--step", type=int, default=5, help="bars between historical samples")
    direction_backtest_parser.add_argument(
        "--min-history",
        type=int,
        default=220,
        help="minimum candles required before first historical sample",
    )

    usstock_rrg_parser = subparsers.add_parser(
        "usstock-rrg-demo",
        help="build a US stock dashboard that filters by RRG before scanning patterns",
    )
    usstock_rrg_parser.add_argument("--out", required=True, help="output directory")
    usstock_rrg_parser.add_argument("--timeframe", default="D1", choices=["D1", "H4"], help="timeframe to scan")
    usstock_rrg_parser.add_argument("--config", help="optional YAML config for VCP thresholds and pattern defaults")
    usstock_rrg_parser.add_argument("--period", default="2y", help="Yahoo Finance history period")
    usstock_rrg_parser.add_argument(
        "--technique",
        default=None,
        choices=TECHNIQUE_CHOICES,
        help="pattern technique to scan; defaults to config.yml technique, or nhathoai for this demo",
    )
    usstock_rrg_parser.add_argument(
        "--setup",
        default=None,
        choices=NHATHOAI_SETUP_CHOICES,
        help="setup name for --technique nhathoai; defaults to config.yml setup, or all",
    )
    usstock_rrg_parser.add_argument("--max-sectors", type=int, help="optional cap on accepted RRG sectors")
    usstock_rrg_parser.add_argument("--max-symbols", type=int, help="optional cap on accepted RRG stock symbols")

    vnstock_rrg_parser = subparsers.add_parser(
        "vnstock-rrg-demo",
        help="build a Vietnam stock dashboard that filters by Fialda RRG before scanning patterns",
    )
    vnstock_rrg_parser.add_argument("--out", required=True, help="output directory")
    vnstock_rrg_parser.add_argument("--timeframe", default="D1", choices=["D1", "H4"], help="timeframe to scan")
    vnstock_rrg_parser.add_argument("--config", help="optional YAML config for VCP thresholds and pattern defaults")
    vnstock_rrg_parser.add_argument("--period", default="2y", help="VNStock history period")
    vnstock_rrg_parser.add_argument(
        "--technique",
        default=None,
        choices=TECHNIQUE_CHOICES,
        help="pattern technique to scan; defaults to config.yml technique, or nhathoai for this demo",
    )
    vnstock_rrg_parser.add_argument(
        "--setup",
        default=None,
        choices=NHATHOAI_SETUP_CHOICES,
        help="setup name for --technique nhathoai; defaults to config.yml setup, or all",
    )
    vnstock_rrg_parser.add_argument("--max-sectors", type=int, help="optional cap on accepted RRG sectors")
    vnstock_rrg_parser.add_argument("--max-symbols", type=int, help="optional cap on accepted RRG stock symbols")

    crypto_rrg_parser = subparsers.add_parser(
        "crypto-rrg-demo",
        help="build a crypto dashboard that filters symbols by StockCharts RRG before scanning patterns",
    )
    crypto_rrg_parser.add_argument("--out", required=True, help="output directory")
    crypto_rrg_parser.add_argument("--timeframe", default="D1", choices=["D1", "H4"], help="timeframe to scan")
    crypto_rrg_parser.add_argument("--config", help="optional YAML config for VCP thresholds and pattern defaults")
    crypto_rrg_parser.add_argument("--period", default="2y", help="CCXT history period")
    crypto_rrg_parser.add_argument(
        "--technique",
        default=None,
        choices=TECHNIQUE_CHOICES,
        help="pattern technique to scan; defaults to config.yml technique, or nhathoai for this demo",
    )
    crypto_rrg_parser.add_argument(
        "--setup",
        default=None,
        choices=NHATHOAI_SETUP_CHOICES,
        help="setup name for --technique nhathoai; defaults to config.yml setup, or all",
    )
    crypto_rrg_parser.add_argument("--max-symbols", type=int, help="optional cap on accepted RRG crypto symbols")

    crypto_rrg_overview_parser = subparsers.add_parser(
        "crypto-rrg-overview",
        help="build a full crypto StockCharts RRG overview before pattern filtering",
    )
    crypto_rrg_overview_parser.add_argument("--out", required=True, help="output directory")
    crypto_rrg_overview_parser.add_argument("--timeframe", default="D1", choices=["D1", "H4"], help="RRG timeframe")
    crypto_rrg_overview_parser.add_argument("--max-symbols", type=int, help="optional cap after RRG ranking")

    init_parser = subparsers.add_parser("init-config", help="create a starter config.yml from the example")
    init_parser.add_argument("--out", default="config.yml", help="config path to create")
    init_parser.add_argument("--force", action="store_true", help="overwrite the output file if it exists")

    report_parser = subparsers.add_parser("report", help="regenerate HTML report from results.json")
    report_parser.add_argument("--input", required=True, help="results.json path")
    report_parser.add_argument("--out", required=True, help="HTML output path")

    combine_parser = subparsers.add_parser("combine-report", help="combine multiple results.json files into one HTML report")
    combine_parser.add_argument("--inputs", nargs="+", required=True, help="results.json files to combine")
    combine_parser.add_argument("--out", required=True, help="combined HTML output path")
    combine_parser.add_argument("--results-out", help="optional combined results.json output path")
    combine_parser.add_argument("--copy-assets", action="store_true", help="copy referenced chart assets next to the combined report")
    combine_parser.add_argument("--paged", action="store_true", help="paginate cards on the published report")
    combine_parser.add_argument("--sector-benchmarks", help="Market Compass results.json for benchmark closes")
    combine_parser.add_argument(
        "--stockcharts-debug", help="refresh the D1 Market RRG Overview and write StockCharts diagnostics to this JSON path",
    )
    combine_parser.add_argument("--exness-debug", help="write Exness stock list diagnostics to this JSON path")
    combine_parser.add_argument("--stockcharts-relay", help="optional StockCharts relay JSON for the D1 Market RRG Overview")

    state_parser = subparsers.add_parser(
        "watchlist-state",
        help="extract compact previous-run state from a results.json file",
    )
    state_parser.add_argument("--input", action="extend", nargs="+", required=True, help="results.json inputs")
    state_output = state_parser.add_mutually_exclusive_group(required=True)
    state_output.add_argument("--out", help="compact state output path for a single input")
    state_output.add_argument("--out-dir", help="write one state file per input parent directory")

    site_index_parser = subparsers.add_parser(
        "site-index",
        help="build a lightweight landing page linking timeframe reports",
    )
    site_index_parser.add_argument("--inputs", nargs="+", required=True, help="timeframe results.json files")
    site_index_parser.add_argument("--out", required=True, help="landing page output path")

    validate_site_parser = subparsers.add_parser(
        "validate-site",
        help="verify published size, card fragments and local chart assets",
    )
    validate_site_parser.add_argument("--root", required=True, help="published site root")
    validate_site_parser.add_argument("--max-bytes", type=int, default=DEFAULT_SITE_SIZE_LIMIT_BYTES)

    compass_parser = subparsers.add_parser("compass-research", help="compare causal D1 Long/Short/Wait compass models without changing scanner gates")
    compass_parser.add_argument("--out", required=True, help="research report output directory")
    compass_parser.add_argument("--period", default="10y", help="Yahoo history period; ignored for CSV/cache")
    compass_source = compass_parser.add_mutually_exclusive_group()
    compass_source.add_argument("--config", help="D1 YAML config with exact instrument CSVs")
    compass_source.add_argument("--cache", help="reuse a saved candles.json without network requests")
    compass_parser.add_argument("--before", help="exclusive completed-bar cutoff YYYY-MM-DD; default today UTC")
    compass_parser.add_argument("--rrg-results", help="optional existing RRG results.json snapshot for visual comparison")

    forecast_parser = subparsers.add_parser("compass-forecast", help="research setup-independent D1 direction forecasts; no live gate changes")
    forecast_parser.add_argument("--out", required=True)
    forecast_parser.add_argument("--cache", required=True, help="completed D1 candles.json from compass-research")
    forecast_parser.add_argument("--before", help="exclusive completed-bar cutoff YYYY-MM-DD")

    context_parser = subparsers.add_parser("compass-context", help="D1 intermarket context research with yearly walk-forward; no live changes")
    context_parser.add_argument("--out", required=True)
    context_parser.add_argument("--cache", required=True, help="target candles.json from compass-research")
    context_parser.add_argument("--context-cache", help="reuse context-sources.json offline")
    context_parser.add_argument("--before", help="exclusive completed-bar cutoff YYYY-MM-DD")

    exact_parser = subparsers.add_parser("compass-exact", help="optimize and render the seven screenshot symbols separately, D1 research only")
    exact_parser.add_argument("--out", required=True)
    exact_parser.add_argument("--cache", required=True)
    exact_parser.add_argument("--context-cache", required=True)
    exact_parser.add_argument("--before")

    args = parser.parse_args(argv)
    try:
        if args.command == "compass-exact":
            from .compass_exact import run_exact
            print(f"Wrote {run_exact(args.out, args.cache, args.context_cache, args.before)}")
            return 0
        if args.command == "compass-context":
            from .compass_context import run_context_research
            results_path = run_context_research(args.out, args.cache, args.context_cache, args.before)
            print(f"Wrote {results_path}")
            print(f"Wrote {Path(args.out) / 'index.html'}")
            return 0
        if args.command == "compass-forecast":
            from .compass_forecast import run_forecast_research
            results_path = run_forecast_research(args.out, args.cache, args.before)
            print(f"Wrote {results_path}")
            print(f"Wrote {Path(args.out) / 'index.html'}")
            return 0
        if args.command == "compass-research":
            results_path = run_compass_research(args.out, args.period, args.config, args.before, args.cache, args.rrg_results)
            print(f"Wrote {results_path}")
            print(f"Wrote {Path(args.out) / 'index.html'}")
            return 0
        if args.command == "init-config":
            output_path = _init_config(args.out, args.force)
            print(f"Wrote {output_path}")
            print("Edit csv_path values so they point to your TradingView D1 or H4 CSV exports.")
            return 0
        if args.command == "scan":
            results_path = scan_csv(args.config, args.out, args.timeframe, args.technique, args.setup)
            print(f"Wrote {results_path}")
            print(f"Wrote {Path(args.out) / 'index.html'}")
            return 0
        if args.command == "scan-all":
            results_path = scan_all_csv(args.config, args.out, args.timeframe)
            print(f"Wrote {results_path}")
            print(f"Wrote {Path(args.out) / 'index.html'}")
            return 0
        if args.command == "scan-market":
            results_path = scan_market(
                args.out,
                args.timeframe,
                args.config,
                args.period,
                args.limit,
                args.shard_index,
                args.shard_count,
                args.universe,
                args.broker,
                args.technique,
                args.setup,
                args.data_provider,
                args.markets,
                args.near_match_chart_limit,
                args.previous_results,
                args.chart_workers,
                preview_only_reviews=args.preview_only_reviews,
            )
            print(f"Wrote {results_path}")
            print(f"Wrote {Path(args.out) / 'index.html'}")
            return 0
        if args.command == "scan-all-market":
            results_path = scan_all_market(
                args.out,
                args.timeframe,
                args.config,
                args.period,
                args.limit,
                args.shard_index,
                args.shard_count,
                args.universe,
                args.broker,
                args.data_provider,
                args.markets,
                args.near_match_chart_limit,
                args.previous_results,
                args.chart_workers,
                preview_only_reviews=args.preview_only_reviews,
                write_html=not args.no_html,
            )
            print(f"Wrote {results_path}")
            if not args.no_html:
                print(f"Wrote {Path(args.out) / 'index.html'}")
            return 0
        if args.command == "direction-backtest":
            results_path = run_direction_backtest(
                args.out,
                args.timeframe,
                args.period,
                args.universe,
                args.markets,
                args.data_provider,
                args.limit,
                args.horizon,
                args.step,
                args.min_history,
            )
            print(f"Wrote {results_path}")
            print(f"Wrote {Path(args.out) / 'index.html'}")
            return 0
        if args.command == "usstock-rrg-demo":
            results_path = build_usstock_rrg_demo(
                args.out,
                args.timeframe,
                args.config,
                args.period,
                args.technique,
                args.setup,
                args.max_sectors,
                args.max_symbols,
            )
            print(f"Wrote {results_path}")
            print(f"Wrote {Path(args.out) / 'index.html'}")
            return 0
        if args.command == "vnstock-rrg-demo":
            results_path = build_vnstock_rrg_demo(
                args.out,
                args.timeframe,
                args.config,
                args.period,
                args.technique,
                args.setup,
                args.max_sectors,
                args.max_symbols,
            )
            print(f"Wrote {results_path}")
            print(f"Wrote {Path(args.out) / 'index.html'}")
            return 0
        if args.command == "crypto-rrg-demo":
            results_path = build_crypto_rrg_demo(
                args.out,
                args.timeframe,
                args.config,
                args.period,
                args.technique,
                args.setup,
                args.max_symbols,
            )
            print(f"Wrote {results_path}")
            print(f"Wrote {Path(args.out) / 'index.html'}")
            return 0
        if args.command == "crypto-rrg-overview":
            results_path = build_crypto_rrg_overview(args.out, args.timeframe, args.max_symbols)
            print(f"Wrote {results_path}")
            print(f"Wrote {Path(args.out) / 'index.html'}")
            return 0
        if args.command == "report":
            output_path = write_html_report(args.input, args.out)
            print(f"Wrote {output_path}")
            return 0
        if args.command == "combine-report":
            options = {}
            if args.paged:
                options["paged"] = True
            if args.sector_benchmarks:
                options["sector_benchmarks_path"] = args.sector_benchmarks
            if args.stockcharts_debug:
                options["stockcharts_debug_path"] = args.stockcharts_debug
            if args.exness_debug:
                options["exness_debug_path"] = args.exness_debug
            if args.stockcharts_relay:
                options["stockcharts_relay_path"] = args.stockcharts_relay
            output_path, results_path = write_combined_outputs(
                args.inputs, args.out, args.results_out, args.copy_assets, **options,
            )
            if results_path is not None:
                print(f"Wrote {results_path}")
            print(f"Wrote {output_path}")
            return 0
        if args.command == "watchlist-state":
            if args.out:
                if len(args.input) != 1:
                    raise ValueError("--out requires exactly one --input")
                outputs = [Path(args.out)]
            else:
                names = [Path(source).absolute().parent.name for source in args.input]
                if len(names) != len(set(names)):
                    raise ValueError("--out-dir requires distinct input parent directory names")
                outputs = [Path(args.out_dir) / f"{name}.json" for name in names]
            for source, output in zip(args.input, outputs):
                print(f"Wrote {write_watchlist_state(source, output)}")
            return 0
        if args.command == "site-index":
            output_path = write_site_index(args.inputs, args.out)
            print(f"Wrote {output_path}")
            return 0
        if args.command == "validate-site":
            summary = validate_published_site(args.root, args.max_bytes)
            print(
                f"Validated {summary['checked_assets']:,} asset(s); "
                f"published size is {summary['total_bytes']:,} bytes"
            )
            return 0
    except (FileNotFoundError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    return 1


def _init_config(out: str, force: bool = False) -> Path:
    output_path = Path(out)
    if output_path.exists() and not force:
        raise ValueError(f"Config already exists: {output_path}. Use --force to overwrite it.")

    example_path = Path(__file__).resolve().parent.parent / "examples" / "config.example.yml"
    if not example_path.exists():
        raise FileNotFoundError(f"Example config not found: {example_path}")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(example_path, output_path)
    return output_path


if __name__ == "__main__":
    raise SystemExit(main())
