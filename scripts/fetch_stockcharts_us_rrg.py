#!/usr/bin/env python3
"""Fetch daily StockCharts tails for the Exness US stock catalogue."""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from filter_pattern.stockcharts_us_rrg import fetch_us_rrg_snapshot


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    snapshot = fetch_us_rrg_snapshot()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(snapshot, separators=(",", ":")) + "\n", encoding="utf-8")
    return 0 if snapshot["stocks"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
