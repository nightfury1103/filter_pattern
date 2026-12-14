#!/usr/bin/env python3
"""Fetch the raw StockCharts snapshot for the D1 Market RRG relay."""

import argparse
import json
import sys
from pathlib import Path

# Run directly from a source checkout without installing the scanner.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from filter_pattern.rrg_market_overview import fetch_stockcharts_snapshot


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="output JSON path")
    args = parser.parse_args(argv)

    snapshot = fetch_stockcharts_snapshot()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(snapshot, indent=2) + "\n", encoding="utf-8")
    return 0 if snapshot["symbols"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
