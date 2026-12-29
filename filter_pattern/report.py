from __future__ import annotations

import hashlib
import json
import math
import re
import shutil
from collections import defaultdict
from datetime import datetime, timezone
from html import escape
from html.parser import HTMLParser
from os import link
from os.path import relpath
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from .exness import EXNESS_US_STOCKS, is_exness_supported_symbol
from .compass_navigation import compass_panel
from .stock_sectors import BENCHMARKS, UNCLASSIFIED, benchmark_closes, sector_rrg


TRIGGER_WARNING_DISTANCE_PCT = 5.0
REVIEW_SETUP_LIMIT = 5000
REVIEW_FULL_CARD_LIMIT = 300
ASSET_HASH_LENGTH = 12
DEFAULT_SITE_SIZE_LIMIT_BYTES = 1_000_000_000
PAGE_CARD_COUNT = 12
FRAGMENT_CARD_COUNT = 150
CARD_DATA_KEYS = (
    "timeframe", "market", "status", "exness", "technique", "setup", "direction",
    "emaSide", "change", "score", "sector", "symbol", "symbols",
)
CARD_DATA_ATTRIBUTES = tuple("data-" + key.replace("emaSide", "ema-side") for key in CARD_DATA_KEYS)


def write_html_report(results_path: str | Path, output_path: str | Path) -> Path:
    results_file = Path(results_path)
    output_file = Path(output_path)
    payload = json.loads(results_file.read_text())
    return write_html_payload(payload, output_file)


def apply_watchlist_changes(payload: dict, previous_results_path: str | Path | None) -> dict:
    if previous_results_path is None:
        _mark_first_run(payload)
        refresh_trigger_warnings(payload)
        return payload

    previous_path = Path(previous_results_path)
    if not previous_path.exists():
        _mark_first_run(payload)
        refresh_trigger_warnings(payload)
        return payload

    previous_payload = json.loads(previous_path.read_text())
    previous_candidates = previous_payload.get("candidates", [])
    previous_by_key = {_watchlist_key(item): item for item in previous_candidates}
    current_keys: set[tuple[str, ...]] = set()
    counts: dict[str, int] = defaultdict(int)

    for candidate in payload.get("candidates", []):
        key = _watchlist_key(candidate)
        current_keys.add(key)
        previous = previous_by_key.get(key)
        change = _candidate_change(candidate, previous)
        candidate["watchlist_change"] = change
        if previous is not None:
            candidate["previous_score"] = previous.get("evidence", {}).get("score")
            candidate["previous_status"] = previous.get("evidence", {}).get("status")
        counts[change] += 1

    dropped = []
    for key, previous in previous_by_key.items():
        if key in current_keys:
            continue
        dropped_item = _dropped_watchlist_item(previous)
        dropped.append(dropped_item)
        counts["DROPPED"] += 1

    dropped.sort(key=lambda item: (str(item.get("timeframe", "")), str(item.get("symbol", "")), str(item.get("setup", ""))))
    payload["watchlist_dropped"] = dropped
    payload["watchlist_changes"] = {
        "previous_results": str(previous_path),
        "previous_available": True,
        "counts": dict(sorted(counts.items())),
    }
    refresh_trigger_warnings(payload)
    return payload


def refresh_trigger_warnings(payload: dict) -> dict:
    near_matches = payload.get("near_matches") or _near_matches(payload.get("rejected", []))
    review_setups = payload.get("review_setups") or _review_setups(payload.get("rejected", []))
    payload["trigger_warnings"] = _trigger_warnings(payload.get("candidates", []) + near_matches + review_setups)
    return payload


def write_combined_html_report(results_paths: list[str | Path], output_path: str | Path, copy_assets: bool = False) -> Path:
    payload = combined_result_payload(results_paths)
    if copy_assets:
        materialize_combined_assets(payload, Path(output_path).parent)
    return write_html_payload(payload, output_path)


def write_combined_results_json(
    results_paths: list[str | Path],
    output_path: str | Path,
    copy_assets: bool = False,
    asset_root: str | Path | None = None,
) -> Path:
    output_file = Path(output_path)
    payload = combined_result_payload(results_paths)
    if copy_assets:
        materialize_combined_assets(payload, Path(asset_root) if asset_root is not None else output_file.parent)
    output_file.parent.mkdir(parents=True, exist_ok=True)
    output_file.write_text(_compact_json(payload))
    return output_file


def write_combined_outputs(
    results_paths: list[str | Path],
    html_output_path: str | Path,
    results_output_path: str | Path | None = None,
    copy_assets: bool = False,
    sector_benchmarks_path: str | Path | None = None,
    stockcharts_debug_path: str | Path | None = None,
    stockcharts_relay_path: str | Path | None = None,
    exness_debug_path: str | Path | None = None,
    paged: bool = False,
) -> tuple[Path, Path | None]:
    html_output = Path(html_output_path)
    payload = combined_result_payload(results_paths, sector_benchmarks_path)
    if (stockcharts_debug_path is not None or stockcharts_relay_path is not None) and payload["timeframe"] == "D1":
        from .rrg_market_overview import fetch_stockcharts_overview

        rows, diagnostics, relay = fetch_stockcharts_overview(stockcharts_relay_path)
        existing_rows = payload.get("rrg_reference", {}).get("market_representatives", [])
        rows.extend(
            row for row in existing_rows if row.get("market") == "Vietnam stock" and row.get("symbol") == "E1VFVN30"
        )
        overview = {
            "representatives": rows,
            "unavailable": [
                f'{entry["symbol"]} ({entry["error"]})'
                for entry in diagnostics if not entry["ok"] and entry["symbol"] not in relay["symbols_used"]
            ],
        }
        if relay["stale"] and relay["symbols_used"]:
            overview["stockcharts_as_of"] = relay["fetched_at"]
        payload["d1_market_overview"] = overview
        if stockcharts_debug_path is not None:
            debug_output = Path(stockcharts_debug_path)
            debug_output.parent.mkdir(parents=True, exist_ok=True)
            debug_output.write_text(json.dumps({"requests": diagnostics, "relay": relay}, indent=2), encoding="utf-8")
    if exness_debug_path is not None and "exness_stocks" in payload:
        debug_output = Path(exness_debug_path)
        debug_output.parent.mkdir(parents=True, exist_ok=True)
        debug_output.write_text(json.dumps(payload["exness_stocks"], indent=2), encoding="utf-8")
    if copy_assets:
        materialize_combined_assets(payload, html_output.parent, link_shard_assets=True)
    results_output = None
    if results_output_path is not None:
        results_output = Path(results_output_path)
        results_output.parent.mkdir(parents=True, exist_ok=True)
        results_output.write_text(_compact_json(payload))
    return write_html_payload(payload, html_output, paged=paged), results_output


def write_site_index(results_paths: list[str | Path], output_path: str | Path) -> Path:
    """Write a small Pages landing page without embedding every report card."""
    reports = []
    for results_path in results_paths:
        results_file = Path(results_path)
        if not results_file.exists():
            raise FileNotFoundError(f"Results file not found: {results_file}")
        payload = json.loads(results_file.read_text())
        timeframe = str(payload.get("timeframe") or payload.get("config", {}).get("timeframe") or "Report")
        reports.append(
            {
                "timeframe": timeframe,
                "href": f"{timeframe.lower()}/",
                "generated_at": str(payload.get("generated_at") or "unknown"),
                "data_as_of": str(payload.get("data_as_of") or "unknown"),
                "scanned": int(payload.get("scanned_symbols") or 0),
                "qualified": len(payload.get("candidates", [])),
                "warnings": len(payload.get("trigger_warnings", [])),
            }
        )
    if not reports:
        raise ValueError("at least one results.json input is required")

    cards = "\n".join(
        f"""<a class="report" href="{escape(report['href'])}">
      <span class="timeframe">{escape(report['timeframe'])}</span>
      <strong>{report['qualified']} qualified · {report['warnings']} warnings</strong>
      <span>{report['scanned']} symbols scanned</span>
      <span>Data as of {escape(report['data_as_of'])}</span>
      <small>Report generated {escape(report['generated_at'])}</small>
    </a>"""
        for report in sorted(reports, key=lambda item: item["timeframe"])
    )
    output_file = Path(output_path)
    output_file.parent.mkdir(parents=True, exist_ok=True)
    output_file.write_text(
        f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Filter Pattern Reports</title>
  <style>
    :root {{ color-scheme: light dark; font-family: Inter, ui-sans-serif, system-ui, sans-serif; }}
    body {{ margin: 0; background: #f5f7fa; color: #0f172a; }}
    main {{ max-width: 920px; margin: 0 auto; padding: 64px 24px; }}
    h1 {{ margin: 0 0 8px; font-size: clamp(32px, 6vw, 56px); }}
    p {{ color: #64748b; margin: 0 0 32px; }}
    .reports {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 18px; }}
    .report {{ display: grid; gap: 9px; padding: 24px; border: 1px solid #dbe3ee; border-radius: 16px; background: #fff; color: inherit; text-decoration: none; box-shadow: 0 8px 28px rgba(15, 23, 42, .08); }}
    .report:hover {{ border-color: #2563eb; transform: translateY(-2px); }}
    .timeframe {{ color: #2563eb; font-size: 13px; font-weight: 800; letter-spacing: .12em; }}
    .report strong {{ font-size: 20px; }}
    .report span, .report small {{ color: #64748b; }}
    @media (prefers-color-scheme: dark) {{
      body {{ background: #0f172a; color: #e2e8f0; }}
      .report {{ background: #172033; border-color: #334155; }}
      p, .report span, .report small {{ color: #94a3b8; }}
    }}
  </style>
</head>
<body>
  <main>
    <h1>Filter Pattern</h1>
    <p>Choose a timeframe. Each report shows its exact market-data timestamp so freshness is visible.</p>
    <section class="reports">{cards}</section>
    {compass_panel(output_file)}
  </main>
</body>
</html>
"""
    )
    return output_file


def validate_published_site(
    site_root: str | Path,
    max_bytes: int = DEFAULT_SITE_SIZE_LIMIT_BYTES,
) -> dict[str, int]:
    root = Path(site_root).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Published site root not found: {root}")
    if max_bytes <= 0:
        raise ValueError("Published site size limit must be greater than zero")
    total_bytes = sum(path.stat().st_size for path in root.rglob("*") if path.is_file())
    if total_bytes > max_bytes:
        raise ValueError(f"Published site is {total_bytes:,} bytes; limit is {max_bytes:,} bytes")

    checked_assets: set[Path] = set()
    missing_assets: set[Path] = set()
    for html_file in root.rglob("*.html"):
        parser = _AssetReferenceParser()
        parser.feed(html_file.read_text())
        references = parser.references
        if parser.card_index is not None:
            references.extend(_validate_card_fragments(html_file, parser))
        for reference in references:
            asset_path = _html_asset_path(reference, html_file.parent, root)
            if asset_path is None:
                continue
            checked_assets.add(asset_path)
            if not asset_path.is_file():
                missing_assets.add(asset_path)

    for results_file in root.rglob("results.json"):
        payload = json.loads(results_file.read_text())
        for _, _, path_value in _payload_asset_paths(payload):
            asset_path = _results_asset_path(str(path_value), results_file, root)
            checked_assets.add(asset_path)
            if not asset_path.is_file():
                missing_assets.add(asset_path)

    if missing_assets:
        examples = ", ".join(str(path) for path in sorted(missing_assets)[:5])
        raise ValueError(f"Published site has {len(missing_assets)} missing asset(s): {examples}")
    return {"total_bytes": total_bytes, "checked_assets": len(checked_assets)}


class _AssetReferenceParser(HTMLParser):
    def __init__(self, *, fragment: bool = False) -> None:
        super().__init__()
        self.references: list[str] = []
        self.card_index: str | None = None
        self.filterable_count = 0
        self._reading_index = False
        self._fragment = fragment

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if attributes.get("data-filterable") == "true":
            self.filterable_count += 1
        if tag == "script" and attributes.get("id") == "cardPageIndex":
            self.card_index = ""
            self._reading_index = True
        for name, value in attrs:
            if not value or name not in {"href", "src", "data-src"}:
                continue
            if "assets/" in value or (
                self._fragment and (tag == "img" or Path(urlsplit(value).path).suffix.lower() in
                                    {".jpg", ".jpeg", ".png", ".svg", ".webp", ".gif"})
            ):
                self.references.append(value)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self._reading_index = False

    def handle_data(self, data: str) -> None:
        if self._reading_index:
            self.card_index = (self.card_index or "") + data


def _validate_card_fragments(html_file: Path, page: _AssetReferenceParser) -> list[str]:
    index = json.loads(page.card_index)
    references = []
    counts = []
    for number, name in enumerate(index["fragments"]):
        match = re.fullmatch(rf"cards/{number:03d}\.([0-9a-f]{{{ASSET_HASH_LENGTH}}})\.json", name)
        if not match:
            raise ValueError(f"Invalid card fragment name in {html_file}: {name}")
        path = html_file.parent / name
        if not path.is_file():
            raise ValueError(f"Missing card fragment: {path}")
        contents = path.read_bytes()
        if hashlib.sha256(contents).hexdigest()[:ASSET_HASH_LENGTH] != match[1]:
            raise ValueError(f"Card fragment hash mismatch: {path}")
        cards = json.loads(contents)
        if not isinstance(cards, list) or not all(isinstance(card, str) for card in cards):
            raise ValueError(f"Invalid card fragment: {path}")
        parser = _AssetReferenceParser(fragment=True)
        for card in cards:
            parser.feed(card)
        if parser.filterable_count != len(cards):
            raise ValueError(f"Invalid card count in fragment: {path}")
        counts.append(len(cards))
        references.extend(parser.references)
    positions = [(record[1], record[2]) for record in index["records"] if record[1] != -1]
    expected = [(fragment, offset) for fragment, count in enumerate(counts) for offset in range(count)]
    if positions != expected or len(index["records"]) != page.filterable_count + sum(counts):
        raise ValueError(f"Card fragment count does not match the index in {html_file}")
    return references


def _html_asset_path(reference: str, report_dir: Path, site_root: Path) -> Path | None:
    parsed = urlsplit(reference)
    if parsed.scheme or parsed.netloc:
        return None
    decoded_path = unquote(parsed.path)
    if not decoded_path:
        return None
    if decoded_path.startswith("/"):
        resolved = (site_root / decoded_path.lstrip("/")).resolve()
    else:
        resolved = (report_dir / decoded_path).resolve()
    try:
        resolved.relative_to(site_root)
    except ValueError:
        raise ValueError(f"HTML asset reference escapes the published site: {reference}") from None
    return resolved


def _results_asset_path(path_value: str, results_file: Path, site_root: Path) -> Path:
    asset_path = Path(path_value)
    if asset_path.is_absolute():
        resolved = asset_path.resolve()
    elif asset_path.parts and asset_path.parts[0] == site_root.name:
        resolved = (site_root.parent / asset_path).resolve()
    else:
        resolved = (results_file.parent / asset_path).resolve()
    try:
        resolved.relative_to(site_root)
    except ValueError:
        raise ValueError(f"results.json asset reference escapes the published site: {path_value}") from None
    return resolved


def write_watchlist_state(results_path: str | Path, output_path: str | Path) -> Path:
    """Write the minimal previous-run payload needed by apply_watchlist_changes."""
    results_file = Path(results_path)
    output_file = Path(output_path)
    payload = json.loads(results_file.read_text())
    candidates = []
    for item in payload.get("candidates", []):
        evidence = item.get("evidence", {})
        direction = _direction_from_evidence(evidence)
        candidates.append(
            {
                "symbol": item.get("symbol", ""),
                "market": item.get("market", ""),
                "tradingview_symbol": item.get("tradingview_symbol", ""),
                "timeframe": item.get("timeframe", ""),
                "technique": item.get("technique", ""),
                "setup": item.get("setup", ""),
                "evidence": {
                    "status": evidence.get("status", ""),
                    "score": evidence.get("score"),
                    "reasons": [f"Direction: {direction.title()}"] if direction else [],
                    "failures": [],
                },
            }
        )
        for key in ("sector", "sector_index_sector"):
            if item.get(key):
                candidates[-1][key] = item[key]

    output_file.parent.mkdir(parents=True, exist_ok=True)
    state = {"schema_version": 1, "candidates": candidates}
    output_file.write_text(json.dumps(state, separators=(",", ":")))
    return output_file


def combined_result_payload(
    results_paths: list[str | Path], sector_benchmarks_path: str | Path | None = None,
) -> dict:
    payloads = []
    for results_path in results_paths:
        results_file = Path(results_path)
        if not results_file.exists():
            raise FileNotFoundError(f"Results file not found: {results_file}")
        payloads.append(json.loads(results_file.read_text()))
    if not payloads:
        raise ValueError("at least one results.json input is required")
    payload = _combined_payload(payloads, results_paths)
    if sector_benchmarks_path is not None:
        totals = [
            source.get("sector_returns", {})
            for source in payloads
            if isinstance(source.get("sector_returns"), dict)
        ]
        benchmark_path = Path(sector_benchmarks_path)
        compass = {}
        if benchmark_path.is_file():
            try:
                compass = json.loads(benchmark_path.read_text(encoding="utf-8"))
                charts = sector_rrg(totals, compass)
            except (OSError, UnicodeDecodeError, ValueError, TypeError):
                compass = {}
                charts = {}
            if charts:
                payload["sector_rrg"] = charts
        missing = [
            market for market, (ticker, _) in BENCHMARKS.items()
            if any(batch.get(market) for batch in totals) and not benchmark_closes(compass, ticker)
        ]
        if missing:
            payload["sector_rrg_missing_benchmarks"] = missing
    return payload


def materialize_combined_assets(
    payload: dict, output_dir: str | Path, *, link_shard_assets: bool = False,
) -> dict:
    base_dir = Path(output_dir)
    full_chart_sources, preview_chart_sources, rrg_sources = _published_asset_sources(payload)
    copied: dict[Path, Path] = {}
    processed_fields: set[tuple[int, str]] = set()
    for container, key, path_value in _payload_asset_paths(payload):
        field_id = (id(container), key)
        if field_id in processed_fields:
            continue
        processed_fields.add(field_id)
        source = Path(str(path_value))
        source_key = source.resolve()
        if key == "chart_path" and source_key not in full_chart_sources | preview_chart_sources:
            container[key] = ""
            continue
        if key == "rrg_chart_path" and source_key not in rrg_sources:
            container[key] = ""
            continue
        destination = _combined_asset_destination(source, base_dir)
        preview = _preview_path(str(source))
        if key == "chart_path" and not source.is_file() and preview is not None and preview.is_file():
            source = preview
            destination = destination.parent / "preview" / destination.name
            preview = None
        if not source.is_file():
            container[key] = ""
            continue
        if source_key in copied:
            container[key] = str(copied[source_key])
            continue
        if source.resolve() != destination.resolve():
            destination = _content_hashed_path(destination, source)

        if key == "chart_path" and source_key in preview_chart_sources and source.parent.name != "preview":
            copy_source = preview if preview is not None and preview.is_file() else source
            destination = destination.parent / "preview" / destination.name
            _publish_asset(copy_source, destination, base_dir, link_shard_assets)
        else:
            _publish_asset(source, destination, base_dir, link_shard_assets)
            if preview is not None and preview.is_file():
                preview_destination = destination.parent / "preview" / destination.name
                _publish_asset(preview, preview_destination, base_dir, link_shard_assets)
        copied[source_key] = destination
        container[key] = str(destination)
    return payload


def _publish_asset(source: Path, destination: Path, base_dir: Path, link_shard_assets: bool) -> None:
    if source.resolve() == destination.resolve():
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    shard_dirs = (base_dir.resolve().with_name(f"{name}-shards") for name in ("d1", "h4"))
    if link_shard_assets and any(source.resolve().is_relative_to(directory) for directory in shard_dirs):
        try:
            link(source, destination)
            return
        except OSError:
            if destination.exists() and source.samefile(destination):
                return
    shutil.copy2(source, destination)


def _published_asset_sources(payload: dict) -> tuple[set[Path], set[Path], set[Path]]:
    candidates = payload.get("candidates") or []
    near_matches = payload.get("near_matches") or []
    trigger_warnings = payload.get("trigger_warnings") or []
    review_setups = payload.get("review_setups") or []
    full_rows = candidates
    preview_rows = near_matches + trigger_warnings + review_setups
    full_chart_sources = _asset_source_keys(full_rows, "chart_path")
    preview_chart_sources = _asset_source_keys(preview_rows, "chart_path") - full_chart_sources
    rrg_sources = _asset_source_keys(full_rows + preview_rows, "rrg_chart_path")
    return full_chart_sources, preview_chart_sources, rrg_sources


def _asset_source_keys(rows: list[dict], asset_key: str) -> set[Path]:
    return {
        Path(str(path_value)).resolve()
        for _, key, path_value in _payload_asset_paths(rows)
        if key == asset_key
    }


def _content_hashed_path(destination: Path, source: Path) -> Path:
    digest = hashlib.sha256(source.read_bytes()).hexdigest()[:ASSET_HASH_LENGTH]
    return destination.with_name(f"{destination.stem}.{digest}{destination.suffix.lower()}")


def _compact_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class _CardDatasetParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.rows: list[list[str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if attributes.get("data-filterable") == "true":
            self.rows.append([attributes.get(name) or "" for name in CARD_DATA_ATTRIBUTES])


class _PagedCards:
    def __init__(self, coverage: str) -> None:
        parser = _CardDatasetParser()
        parser.feed(coverage)
        self.records = [[None, -1, offset, *data] for offset, data in enumerate(parser.rows)]
        self.fragments: list[str] = []
        self.first_chart = True

    def render(self, section: str, cards: list[str]) -> str:
        if not cards:
            return ""
        inline = []
        for offset, card in enumerate(cards):
            parser = _CardDatasetParser()
            parser.feed(card.split(">", 1)[0] + ">")
            fragment, position = (-1, offset) if offset < PAGE_CARD_COUNT else (
                divmod(len(self.fragments), FRAGMENT_CARD_COUNT)
            )
            self.records.append([section, fragment, position, *parser.rows[0]])
            card_html = re.sub(r'<noscript><img [^>]*></noscript>', '', card)
            if fragment >= 0:
                self.fragments.append(card_html)
            else:
                if self.first_chart and 'class="lazy-chart" data-src=' in card_html:
                    card_html = card_html.replace('class="lazy-chart" data-src=', 'class="lazy-chart" src=')
                    card_html = card_html.replace('loading="lazy"', 'loading="eager" fetchpriority="high"')
                    self.first_chart = False
                inline.append(card_html)
        joined = "\n".join(inline)
        return (
            f'<div data-card-section="{section}"><div data-card-list>{joined}</div>'
            '<div data-card-sentinel>'
            '<button type="button" class="show-more" hidden>Show more</button>'
            '<span data-card-message role="status"></span></div></div>'
        )

    def write_index(self, report_dir: Path) -> str:
        names = []
        cards_dir = report_dir / "cards"
        if self.fragments:
            cards_dir.mkdir(exist_ok=True)
        for start in range(0, len(self.fragments), FRAGMENT_CARD_COUNT):
            serialized = _compact_json(self.fragments[start:start + FRAGMENT_CARD_COUNT]).encode("utf-8")
            digest = hashlib.sha256(serialized).hexdigest()[:ASSET_HASH_LENGTH]
            name = f"cards/{len(names):03d}.{digest}.json"
            (report_dir / name).write_bytes(serialized)
            names.append(name)
        columns = ("section", "fragment", "offset", *CARD_DATA_KEYS)
        dictionaries = {}
        for i, key in enumerate(columns):
            if key in {"fragment", "offset", "score", "symbol", "symbols"}:
                continue
            codes = dict.fromkeys(row[i] for row in self.records)
            for code, value in enumerate(codes):
                codes[value] = code
            dictionaries[key] = list(codes)
            for row in self.records:
                row[i] = codes[row[i]]
        index = _compact_json({
            "keys": CARD_DATA_KEYS, "dictionaries": dictionaries, "records": self.records, "fragments": names,
        })
        index = index.replace("<", r"\u003c")
        if cards_dir.is_dir() and not cards_dir.is_symlink():
            indexed_paths = {report_dir / name for name in names}
            fragment_name = re.compile(rf"(?:[0-9]{{3}}|[1-9][0-9]{{3,}})\.[0-9a-f]{{{ASSET_HASH_LENGTH}}}\.json")
            for path in cards_dir.iterdir():
                if (path not in indexed_paths and fragment_name.fullmatch(path.name)
                        and not path.is_symlink() and path.is_file()):
                    path.unlink(missing_ok=True)
        return f'<script type="application/json" id="cardPageIndex">{index}</script>'


def write_html_payload(payload: dict, output_path: str | Path, *, paged: bool = False) -> Path:
    output_file = Path(output_path)
    if catalogue := payload.get("exness_stocks"):
        symbols = set(catalogue["symbols"])
        for key in ("candidates", "rejected", "near_matches", "review_setups", "watchlist_dropped"):
            for row in payload.get(key, []):
                if row.get("market") == "US stock":
                    row["exness_supported"] = row.get("symbol") in symbols
    candidates = payload.get("candidates", [])
    near_matches = payload.get("near_matches") or _near_matches(payload.get("rejected", []))
    all_review_setups = payload.get("review_setups") or _review_setups(payload.get("rejected", []))
    full_review_setups = all_review_setups[:REVIEW_FULL_CARD_LIMIT]
    compact_review_setups = all_review_setups[REVIEW_FULL_CARD_LIMIT:]
    trigger_warnings = _trigger_warnings(candidates + near_matches + all_review_setups)
    not_configured = _not_configured_rows(payload.get("rejected", []))
    dropped = payload.get("watchlist_dropped", [])
    watchlist_changes = payload.get("watchlist_changes", {})
    change_counts = watchlist_changes.get("counts", {})
    scanned_by_market = payload.get("scanned_symbols_by_market") or _scanned_symbols_by_market(
        candidates + payload.get("rejected", [])
    )
    data_errors_by_market = payload.get("data_errors_by_market") or _data_errors_by_market(payload.get("rejected", []))
    timeframe = str(payload.get("timeframe") or payload.get("config", {}).get("timeframe", "D1"))
    card_rows = candidates + near_matches + all_review_setups + trigger_warnings + not_configured + dropped
    sector_quadrants = None
    if timeframe == "D1":
        charts = payload.get("sector_rrg") or {}
        sector_quadrants = {
            (market, item["sector"]): item["quadrant"]
            for market in BENCHMARKS
            for item in _sector_rrg_items(charts.get(market, {}) if isinstance(charts, dict) and isinstance(charts.get(market), dict) else {})
        }
    markets = sorted(set(scanned_by_market) | ({row["market"] for row in card_rows if _stock_sector(row)} if timeframe == "D1" else set()))
    market_options = "\n".join(f'<option value="{escape(market)}">{escape(market)}</option>' for market in markets)
    technique_options = "\n".join(
        f'<option value="{escape(technique_name)}">{escape(technique_name)}</option>'
        for technique_name in _techniques_in_rows(
            candidates + near_matches + all_review_setups + trigger_warnings + not_configured + payload.get("rejected", [])
        )
    )
    setup_options = "\n".join(
        f'<option value="{escape(setup_name)}">{escape(setup_name.upper())}</option>'
        for setup_name in _setups_in_rows(
            candidates + near_matches + all_review_setups + trigger_warnings + not_configured + payload.get("rejected", [])
        )
    )
    timeframe_options = "\n".join(
        f'<option value="{escape(timeframe)}">{escape(timeframe)}</option>'
        for timeframe in _timeframes_in_rows(
            candidates + near_matches + all_review_setups + trigger_warnings + not_configured + payload.get("rejected", []), payload
        )
    )
    change_options = "\n".join(
        f'<option value="{escape(change)}">{escape(_change_label(change))}</option>'
        for change in _changes_in_rows(candidates, dropped)
    )

    coverage_rows = _coverage_section(scanned_by_market, data_errors_by_market, payload.get("exness_stocks") if timeframe == "D1" else None)
    pages = _PagedCards(coverage_rows) if paged else None
    card_sections = {
        "warning": [_trigger_warning_card(item, output_file.parent, sector_quadrants) for item in trigger_warnings],
        "qualified": [_candidate_card(item, output_file.parent, sector_quadrants) for item in candidates],
        "dropped": [_dropped_card(item, sector_quadrants) for item in dropped],
        "review": [
            _review_setup_card(item, output_file.parent, sector_quadrants) for item in full_review_setups
        ] + [
            _compact_review_setup_card(item, output_file.parent, sector_quadrants) for item in compact_review_setups
        ],
        "near": [_near_match_card(item, output_file.parent, sector_quadrants) for item in near_matches],
        "not_configured": [_not_configured_card(item, sector_quadrants) for item in not_configured],
    }
    section_html = {
        section: pages.render(section, cards) if pages else "\n".join(cards)
        for section, cards in card_sections.items()
    }
    section_labels = {
        "warning": "Near Break / Trigger Warnings",
        "qualified": "Candidates",
        "dropped": "Dropped Since Last Run",
        "review": "Continue Watching",
        "near": "Near Matches",
        "not_configured": "Not Configured",
    }
    jump_links = "".join(
        f'<a href="#cards-{section}">{label} {len(card_sections[section]):,}</a>'
        for section, label in section_labels.items() if card_sections[section]
    )
    section_nav = f'<nav class="section-jumps" aria-label="Card sections">{jump_links}</nav>' if jump_links else ""
    headings = {}
    for section, label in section_labels.items():
        count = f'<span data-card-count="{section}"> ({len(card_sections[section])})</span>' if pages else ""
        headings[section] = f'<h2 id="cards-{section}" tabindex="-1">{label}{count}</h2>'
    rows = section_html["qualified"]
    setup = payload.get("config", {}).get("setup", "all")
    if not rows:
        rows = (
            f'<section class="empty">No qualified {escape(timeframe)} {escape(str(payload.get("config", {}).get("technique", "vcp")))} '
            f'candidate(s) found.</section>'
        )
    near_rows = section_html["near"]
    if near_rows:
        near_rows = f"""
    {headings["near"]}
    <p class="section-note">These are not qualified entry setups. They passed many checks but failed at least one strict setup rule.</p>
    {near_rows}
"""
    review_rows = section_html["review"]
    if review_rows:
        compact_note = ""
        if compact_review_setups:
            compact_note = (
                f" The first {len(full_review_setups):,} reviews use detailed inline chart cards; the remaining "
                f"{len(compact_review_setups):,} use lightweight cards with lazy-loaded chart previews. "
                'Every review remains searchable and filterable, with complete evaluation details in <a href="results.json">results.json</a>.'
            )
        review_rows = f"""
    {headings["review"]}
    <p class="section-note">These rejected, failed, late, or already-triggered structures still have recognizable pattern context. Keep them visible for manual lifecycle review because a setup can rebuild and trigger again.{compact_note}</p>
    {review_rows}
"""
    warning_rows = section_html["warning"]
    if warning_rows:
        warning_rows = f"""
    {headings["warning"]}
    <p class="section-note">Symbols whose current price is close to the trigger/pivot, or whose setup has just triggered. Strict-failed rows remain manual-review only.</p>
    {warning_rows}
"""
    not_configured_rows = section_html["not_configured"]
    if not_configured_rows:
        not_configured_rows = f"""
    {headings["not_configured"]}
    <p class="section-note">These setup buckets were evaluated as placeholders. They are shown so setup filtering is visible before exact rules are implemented.</p>
    {not_configured_rows}
"""
    dropped_rows = section_html["dropped"]
    if dropped_rows:
        dropped_rows = f"""
    {headings["dropped"]}
    <p class="section-note">These were qualified in the previous run but are no longer on the active watchlist.</p>
    {dropped_rows}
"""
    broker_filter = payload.get("config", {}).get("broker_filter", "all")
    technique = payload.get("config", {}).get("technique", "vcp")
    data_errors = sum(data_errors_by_market.values())
    exness_count = _exness_supported_count(candidates)
    avg_score = _average_candidate_score(candidates)
    triggered = sum(1 for item in candidates if str(item.get("evidence", {}).get("status", "")).upper() == "TRIGGERED")
    waiting = sum(
        1
        for item in candidates
        if str(item.get("evidence", {}).get("status", "")).upper() in {"WAITING", "NEAR_PIVOT", "READY_NEAR_PIVOT"}
    )
    setup_panel = _setup_distribution_panel(candidates)
    market_panel = _market_distribution_panel(scanned_by_market, data_errors_by_market)
    rrg_rows = candidates + trigger_warnings + all_review_setups + near_matches
    stock_rrg_by_market = (
        _rrg_items_by_market(_rrg_overview_items(rrg_rows)) if timeframe == "D1" else None
    )
    sector_filter, sector_charts, sector_status_card = _sector_report_controls(
        payload.get("sector_rrg", {}),
        candidates + near_matches + all_review_setups + trigger_warnings + not_configured + dropped,
        markets,
        all_rows=None if timeframe == "D1" else card_rows + payload.get("rejected", []),
        stock_rrg_by_market=stock_rrg_by_market,
        missing_benchmarks=payload.get("sector_rrg_missing_benchmarks", []),
    )
    rrg_overview = _rrg_market_overview_section(payload, rrg_rows, separate_stock_charts=timeframe == "D1")
    compass_overview = compass_panel(output_file, embed=True)
    new_count = int(change_counts.get("NEW", 0))
    dropped_count = len(dropped)
    changed_count = sum(int(change_counts.get(key, 0)) for key in ("NEW", "TRIGGERED", "IMPROVED", "WEAKER", "STATUS_CHANGED"))

    output_file.parent.mkdir(parents=True, exist_ok=True)
    page_index = pages.write_index(output_file.parent) if pages else ""
    paged_note = (
        '<p id="localCardNotice" class="filter-count" hidden>'
        'More cards require HTTP(S). Use an inline report to view all cards from a local file.</p>'
        '<noscript>Enable JavaScript to filter and load more report cards.</noscript>'
        if pages else ""
    )
    html = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{escape(timeframe)} Pattern Scanner Report</title>
  <style>
    :root {{
      color-scheme: light dark;
      --text: #0f1729;
      --muted: #64748b;
      --faint: #94a3b8;
      --line: #e2e8f0;
      --line-strong: #cbd5e1;
      --soft: #f1f5f9;
      --panel: #ffffff;
      --dark-panel: #ffffff;
      --dark-panel-2: #f8fafc;
      --chrome: #ffffff;
      --bg: #f5f7fa;
      --accent: #1d4ed8;
      --good: #15803d;
      --warn: #b45309;
      --bad: #b91c1c;
      --radius: 12px;
      --shadow-sm: 0 1px 2px rgba(15,23,42,.06), 0 1px 3px rgba(15,23,42,.04);
      --shadow: 0 6px 24px rgba(15,23,42,.08);
      --shadow-lg: 0 18px 48px rgba(15,23,42,.14);
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      background: var(--bg);
      color: var(--text);
      font-family: "Inter", ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      font-size: 14px;
      letter-spacing: 0;
      -webkit-font-smoothing: antialiased;
    }}
    .app {{
      min-height: 100vh;
      display: block;
    }}
    aside.nav {{
      display: none;
      background: #101827;
      color: #e5e7eb;
      padding: 22px 18px;
      position: sticky;
      top: 0;
      height: 100vh;
      overflow: auto;
    }}
    .brand {{
      display: flex;
      align-items: center;
      gap: 10px;
      margin-bottom: 22px;
    }}
    .mark {{
      width: 34px;
      height: 34px;
      border: 2px solid #93c5fd;
      border-radius: 8px;
      display: grid;
      place-items: center;
      color: #bfdbfe;
      font-weight: 800;
    }}
    .brand strong {{ display: block; font-size: 15px; }}
    .brand span {{ display: block; color: #9ca3af; font-size: 12px; }}
    .side-section {{
      border-top: 1px solid rgba(229, 231, 235, 0.14);
      padding-top: 16px;
      margin-top: 16px;
    }}
    .side-label {{
      font-size: 11px;
      text-transform: uppercase;
      color: #94a3b8;
      font-weight: 800;
      margin-bottom: 10px;
    }}
    .nav-pill {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      min-height: 34px;
      padding: 0 10px;
      border-radius: 7px;
      color: #d1d5db;
      font-size: 13px;
      margin: 4px 0;
    }}
    .nav-pill.active {{
      background: #1e293b;
      color: #ffffff;
      outline: 1px solid rgba(147, 197, 253, 0.25);
    }}
    .count {{
      font-size: 11px;
      color: #cbd5e1;
      background: rgba(255, 255, 255, 0.08);
      padding: 2px 7px;
      border-radius: 999px;
    }}
    .page {{
      min-width: 0;
      padding: 0 24px 40px;
      max-width: 1760px;
      margin: 0 auto;
    }}
    header {{
      display: grid;
      grid-template-columns: minmax(0, 1fr) auto;
      gap: 18px;
      align-items: center;
      margin: 0 -24px 18px;
      padding: 14px 24px;
      background: rgba(255,255,255,.86);
      border-bottom: 1px solid var(--line);
    }}
    h1 {{ margin: 0 0 4px; font-size: 18px; font-weight: 750; letter-spacing: -.2px; }}
    .summary {{ color: var(--muted); font-size: 12.5px; }}
    .run-meta {{
      display: flex;
      flex-wrap: wrap;
      justify-content: flex-end;
      gap: 8px;
      max-width: 560px;
    }}
    .tag {{
      display: inline-flex;
      align-items: center;
      height: 30px;
      border: 1px solid var(--line);
      background: var(--soft);
      color: #334155;
      border-radius: 999px;
      padding: 0 11px;
      font-size: 12px;
      font-weight: 600;
      white-space: nowrap;
    }}
    .stats {{
      display: grid;
      grid-template-columns: repeat(10, minmax(104px, 1fr));
      gap: 12px;
      margin: 4px 0 18px;
    }}
    .stat {{
      position: relative;
      border: 1px solid var(--line);
      border-radius: var(--radius);
      padding: 13px 14px;
      background: var(--panel);
      box-shadow: var(--shadow-sm);
      min-height: 76px;
      overflow: hidden;
    }}
    .stat::before {{
      content: "";
      position: absolute;
      left: 0; top: 0; bottom: 0;
      width: 3px;
      background: var(--line-strong);
    }}
    .stat:nth-child(2)::before {{ background: var(--good); }}
    .stat:nth-child(4)::before {{ background: var(--good); }}
    .stat:nth-child(3)::before {{ background: var(--warn); }}
    .stat:nth-child(5)::before {{ background: var(--warn); }}
    .stat:nth-child(1)::before {{ background: var(--accent); }}
    .stat strong {{ display: block; color: var(--text); font-size: 24px; font-weight: 800; line-height: 1.05; margin-bottom: 6px; letter-spacing: -.5px; }}
    .stat span {{ color: var(--muted); font-size: 12px; font-weight: 600; }}
    .toolbar {{
      display: grid;
      grid-template-columns: minmax(280px, 2fr) repeat(4, minmax(132px, 1fr));
      gap: 10px;
      margin-bottom: 14px;
      background: rgba(245, 247, 250, 0.92);
      padding: 14px 0 14px;
      border-bottom: 1px solid var(--line);
    }}
    .section-jumps {{
      display: flex;
      flex-wrap: wrap;
      gap: 4px 16px;
      margin: 0 0 14px;
    }}
    .section-jumps a {{
      color: var(--accent);
      font-weight: 600;
      padding: 4px 0;
      text-decoration: underline;
      overflow-wrap: anywhere;
    }}
    .section-jumps a:focus-visible {{
      outline: 2px solid var(--accent);
      outline-offset: 2px;
    }}
    input, select {{
      width: 100%;
      height: 40px;
      border: 1px solid var(--line-strong);
      border-radius: 8px;
      padding: 0 12px;
      background: var(--panel);
      color: var(--text);
      font: inherit;
      font-size: 13px;
      font-weight: 600;
    }}
    input::placeholder {{ color: var(--faint); font-weight: 500; }}
    select {{ cursor: pointer; }}
    input:focus, select:focus {{ outline: 2px solid rgba(29,78,216,.35); outline-offset: 0; border-color: var(--accent); }}
    .filter-count {{
      margin: 0 0 16px;
      color: var(--muted);
      font-size: 13px;
      font-weight: 600;
    }}
    .rrg-overview {{
      border: 1px solid var(--line);
      border-radius: var(--radius);
      background: var(--panel);
      box-shadow: var(--shadow-sm);
      margin: 12px 0 16px;
      padding: 16px;
    }}
    .overview-head {{
      display: flex;
      justify-content: space-between;
      gap: 16px;
      align-items: end;
      margin-bottom: 12px;
    }}
    .overview-head h2 {{
      margin: 0 0 4px;
      font-size: 18px;
      color: var(--text);
    }}
    .overview-head p {{
      margin: 0;
      color: var(--muted);
      font-size: 13px;
    }}
    .overview-score {{
      display: grid;
      grid-template-columns: repeat(3, minmax(86px, 1fr));
      gap: 8px;
      min-width: 300px;
    }}
    .overview-score div {{
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 9px 10px;
      background: var(--soft);
    }}
    .overview-score strong {{
      display: block;
      color: var(--text);
      font-size: 20px;
      font-weight: 800;
      line-height: 1;
      margin-bottom: 5px;
    }}
    .overview-score span {{
      color: var(--muted);
      font-size: 11px;
      font-weight: 700;
      text-transform: uppercase;
    }}
    .rrg-chart-shell {{
      border: 1px solid var(--line);
      border-radius: 8px;
      background: var(--soft);
      padding: 10px;
      margin-bottom: 12px;
    }}
    .rrg-chart-shell[hidden] {{ display: none; }}
    .rrg-chart-title {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      gap: 10px;
      color: #334155;
      font-size: 12px;
      font-weight: 800;
      margin: 0 0 8px;
    }}
    .rrg-chart-title span {{
      color: var(--muted);
      font-weight: 700;
    }}
    .rrg-svg {{
      width: 100%;
      height: auto;
      display: block;
      border-radius: 6px;
      background: #ffffff;
      border: 1px solid var(--line);
    }}
    .rrg-axis {{ stroke: #94a3b8; stroke-width: 1.4; opacity: .9; }}
    .rrg-gridline {{ stroke: #e2e8f0; stroke-width: 1; opacity: 1; }}
    .rrg-tail {{ fill: none; stroke-linecap: round; stroke-linejoin: round; }}
    .rrg-history-tail {{ stroke-width: 2; opacity: .28; }}
    .rrg-direction-head {{ stroke-width: 4.5; opacity: 1; }}
    .rrg-dot {{ stroke: #ffffff; stroke-width: 1.8; }}
    .rrg-label {{ fill: #0f1729; font-size: 12px; font-weight: 800; paint-order: stroke; stroke: #ffffff; stroke-width: 3px; stroke-linejoin: round; }}
    .rrg-small-label {{ fill: #64748b; font-size: 11px; font-weight: 700; }}
    .rrg-legend {{ fill: #64748b; font-size: 11px; font-weight: 700; }}
    .rrg-arrow-head {{ fill: currentColor; }}
    .sector-rrg [data-sector-action] {{ cursor: pointer; }}
    .sector-rrg [data-sector-action]:focus {{ outline: 2px solid #2563eb; outline-offset: 2px; }}
    .sector-rrg-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(340px, 1fr));
      gap: 14px;
      margin-bottom: 14px;
    }}
    .stock-rrg-row {{
      grid-column: 1 / -1;
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(min(100%, 340px), 1fr));
      align-items: start;
      gap: 14px;
      min-width: 0;
    }}
    .stock-rrg-row[hidden] {{ display: none; }}
    .stock-rrg-row > .rrg-chart-shell {{ min-width: 0; margin-bottom: 0; }}
    .sector-rrg {{
      min-width: 0;
      margin-bottom: 0;
      transition: opacity .15s;
    }}
    .sector-rrg.is-chart-dimmed {{ opacity: 0.42; }}
    .sector-rrg .rrg-svg {{ max-width: 100%; width: 100%; height: auto; }}
    .sector-chart-wrap {{ position: relative; min-width: 0; }}
    .rrg-quad-bg {{ opacity: .55; }}
    .rrg-quad-leading {{ fill: #dcfce7; }}
    .rrg-quad-weakening {{ fill: #fef3c7; }}
    .rrg-quad-lagging {{ fill: #fee2e2; }}
    .rrg-quad-improving {{ fill: #dbeafe; }}
    .rrg-quad-label {{ font-size: 11px; opacity: .88; }}
    .rrg-quad-label.is-active {{ text-decoration: underline; opacity: 1; }}
    .sector-series {{ transition: opacity .15s; }}
    .sector-series.is-dimmed {{ opacity: 0.16; }}
    .sector-series .sector-step-dot {{ opacity: 0; transition: opacity .15s; }}
    .sector-series .sector-tail-arrow {{ opacity: 0; transition: opacity .15s; }}
    .sector-series .sector-point-label {{ font-weight: 600; font-size: 11px; }}
    .sector-series.is-selected .sector-step-dot {{ opacity: 0.95; }}
    .sector-series.is-selected .sector-tail-arrow {{ opacity: 1; }}
    .sector-series.is-selected .sector-tail-seg {{ stroke-width: 2.8; stroke-opacity: 1; }}
    .sector-series.is-selected .sector-tail-polyline {{ stroke-opacity: 0.45; stroke-width: 2.2; }}
    .sector-series.is-selected .sector-point-label {{ font-weight: 800; font-size: 12px; }}
    .sector-series.is-selected .sector-point {{ stroke-width: 2.4; }}
    .sector-tooltip {{
      position: absolute;
      z-index: 15;
      pointer-events: none;
      background: rgba(15, 23, 42, 0.94);
      color: #f8fafc;
      border: 1px solid #334155;
      border-radius: 8px;
      padding: 8px 10px;
      font-size: 12px;
      line-height: 1.4;
      box-shadow: var(--shadow);
      max-width: 240px;
    }}
    .sector-tooltip[hidden] {{ display: none; }}
    .sector-tooltip strong {{ display: block; font-size: 12.5px; margin-bottom: 2px; }}
    .sector-tooltip span {{ display: block; color: #cbd5e1; font-size: 11.5px; }}
    .sector-table-wrap {{
      margin-top: 10px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: var(--panel);
      overflow-x: auto;
      max-width: 100%;
      max-height: 250px;
      overflow-y: auto;
    }}
    .sector-table {{
      width: 100%;
      border-collapse: collapse;
      font-size: 12px;
    }}
    .sector-table th,
    .sector-table td {{
      padding: 7px 10px;
      border-bottom: 1px solid var(--line);
      text-align: left;
      white-space: nowrap;
    }}
    .sector-table th:nth-child(n+3),
    .sector-table td:nth-child(n+3) {{ text-align: right; font-variant-numeric: tabular-nums; }}
    .sector-table thead th {{
      position: sticky;
      top: 0;
      z-index: 1;
      background: var(--soft);
      color: var(--muted);
      font-size: 11px;
      font-weight: 800;
      text-transform: uppercase;
      letter-spacing: .3px;
    }}
    .sector-table tbody tr:last-child td {{ border-bottom: 0; }}
    .sector-table-row {{ cursor: pointer; transition: background .12s; }}
    .sector-table-row:hover {{ background: var(--soft); }}
    .sector-table-row.is-selected {{ background: rgba(37, 99, 235, 0.12); font-weight: 700; }}
    .sector-quadrant-badge {{
      display: inline-flex;
      align-items: center;
      height: 20px;
      padding: 0 8px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 750;
      border: 1px solid transparent;
    }}
    .sector-quadrant-badge.quadrant-leading {{ background: #dcfce7; color: #166534; border-color: #bbf7d0; }}
    .sector-quadrant-badge.quadrant-improving {{ background: #dbeafe; color: #1d4ed8; border-color: #bfdbfe; }}
    .sector-quadrant-badge.quadrant-weakening {{ background: #fef3c7; color: #b45309; border-color: #fde68a; }}
    .sector-quadrant-badge.quadrant-lagging {{ background: #fee2e2; color: #b91c1c; border-color: #fecaca; }}
    .sector-quadrant-badge.quadrant-neutral {{ background: var(--soft); color: var(--muted); border-color: var(--line); }}
    .sector-status-card {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 10px 16px;
      margin: 0 0 16px;
      padding: 12px 16px;
      border: 1px solid var(--line);
      border-left: 4px solid var(--accent);
      border-radius: var(--radius);
      background: var(--panel);
      box-shadow: var(--shadow-sm);
    }}
    .sector-status-card[hidden] {{ display: none; }}
    .sector-status-card.status-leading {{ border-left-color: #16a34a; }}
    .sector-status-card.status-improving {{ border-left-color: #2563eb; }}
    .sector-status-card.status-weakening {{ border-left-color: #d97706; }}
    .sector-status-card.status-lagging {{ border-left-color: #dc2626; }}
    .sector-status-card.status-neutral {{ border-left-color: var(--line-strong); }}
    .sector-status-main {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px 12px;
      min-width: 0;
    }}
    .sector-status-title {{ font-size: 14px; font-weight: 800; color: var(--text); }}
    .sector-status-market {{ font-size: 12px; font-weight: 600; color: var(--muted); }}
    .sector-status-metrics,
    .sector-status-move,
    .sector-status-counts {{ font-size: 12.5px; color: var(--muted); font-weight: 600; }}
    .sector-status-move {{ color: var(--text); }}
    .sector-status-clear, #rrgShowAll {{
      border: 1px solid var(--line-strong);
      background: var(--soft);
      color: var(--text);
      border-radius: 6px;
      padding: 5px 10px;
      font: inherit;
      font-size: 12px;
      font-weight: 700;
      cursor: pointer;
    }}
    .sector-status-clear:hover, #rrgShowAll:hover {{ border-color: var(--accent); color: var(--accent); }}
    .market-status-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(230px, 1fr));
      gap: 10px;
      margin: 0 0 12px;
    }}
    .market-status-card {{
      border: 1px solid var(--line);
      border-top: 4px solid var(--line-strong);
      border-radius: 8px;
      background: var(--soft);
      padding: 10px;
    }}
    .market-status-card.status-leading {{ border-top-color: #16a34a; }}
    .market-status-card.status-improving {{ border-top-color: #2563eb; }}
    .market-status-card.status-weakening {{ border-top-color: #ea580c; }}
    .market-status-card.status-lagging {{ border-top-color: #dc2626; }}
    .market-status-card.status-mixed {{ border-top-color: #8b5cf6; }}
    .market-status-card.status-partial,
    .market-status-card.status-unavailable {{ border-top-color: #94a3b8; }}
    .market-status-head,
    .market-status-symbol,
    .market-status-symbol-line {{
      display: flex;
      justify-content: space-between;
      gap: 8px;
    }}
    .market-status-head {{ align-items: center; margin-bottom: 8px; }}
    .market-status-head span {{
      border: 1px solid var(--line);
      border-radius: 999px;
      padding: 3px 7px;
      font-size: 10px;
      font-weight: 800;
      text-transform: uppercase;
    }}
    .market-status-symbols {{ display: grid; gap: 6px; }}
    .market-status-symbol {{
      align-items: end;
      border-top: 1px solid var(--line);
      padding-top: 6px;
      font-size: 11px;
    }}
    .market-status-symbol-line {{ flex-direction: column; min-width: 0; overflow-wrap: anywhere; }}
    .market-status-symbol-line:last-child {{ text-align: right; }}
    .market-status-symbol b {{ color: var(--text); font-size: 14px; }}
    .market-status-symbol span {{ color: var(--muted); }}
    .market-status-symbol em {{ color: var(--text); font-style: normal; font-weight: 700; }}
    .rrg-overview [data-rrg-focus] {{ cursor: pointer; border-radius: 4px; }}
    .rrg-overview button[data-rrg-focus] {{
      border: 1px solid transparent;
      background: transparent;
      color: var(--text);
      font-family: inherit;
      text-align: left;
    }}
    .market-status-head button[data-rrg-focus] {{ padding: 0; font-size: inherit; overflow-wrap: anywhere; }}
    .rrg-overview button.market-status-symbol {{ border-top-color: var(--line); padding-inline: 0; }}
    .rrg-overview button[data-rrg-focus]:hover {{ background: var(--panel); }}
    .market-status-card:has(.market-status-head > button[aria-pressed="true"]),
    .rrg-overview button.market-status-symbol[aria-pressed="true"] {{
      border-color: var(--accent);
      background: color-mix(in srgb, var(--accent) 14%, var(--soft));
    }}
    .rrg-overview [data-rrg-focus]:focus-visible, #rrgShowAll:focus-visible {{
      outline: 2px solid var(--accent);
      outline-offset: 2px;
    }}
    .rrg-overview g[data-rrg-focus]:is(:hover, :focus-visible) .rrg-focus-hit {{
      stroke: var(--accent);
      stroke-width: 2;
    }}
    .rrg-mode-row {{ display: flex; align-items: center; gap: 8px; margin-bottom: 8px; }}
    #rrgChartMode {{ margin: 0; min-width: 0; line-height: 16px; overflow-wrap: anywhere; }}
    #rrgShowAll {{ flex: none; border-radius: 8px; padding: 6px 12px; line-height: 18px; }}
    #rrgShowAll[hidden] {{ display: inline-block; visibility: hidden; }}
    [data-rrg-focus-shell] .rrg-history-tail {{ opacity: .75; }}
    .rrg-chart-empty {{ padding: 36px 16px; text-align: center; color: var(--muted); }}
    .layout {{ display: block; }}
    .main-column {{ min-width: 0; }}
    .side-panel {{
      display: grid;
      gap: 12px;
      position: sticky;
      top: 112px;
      max-height: calc(100vh - 126px);
      overflow: auto;
    }}
    .panel {{
      background: var(--dark-panel);
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 14px;
    }}
    .panel h3 {{ margin: 0 0 12px; font-size: 14px; }}
    .dist-row {{
      display: grid;
      grid-template-columns: minmax(0, 1fr) auto;
      gap: 10px;
      align-items: center;
      min-height: 30px;
      font-size: 12px;
      border-bottom: 1px solid var(--line);
    }}
    .dist-row:last-child {{ border-bottom: 0; }}
    .bar {{
      height: 7px;
      background: #e2e8f0;
      border-radius: 999px;
      overflow: hidden;
      margin-top: 4px;
    }}
    .bar span {{ display: block; height: 100%; background: var(--accent); border-radius: inherit; }}
    article {{
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: var(--radius);
      margin-bottom: 18px;
      overflow: hidden;
      box-shadow: var(--shadow-sm);
      transition: box-shadow .18s, border-color .18s, transform .18s;
    }}
    article:hover {{ box-shadow: var(--shadow-lg); border-color: var(--line-strong); transform: translateY(-2px); }}
    article.result-card {{
      content-visibility: auto;
      contain-intrinsic-size: auto 720px;
    }}
    .show-more {{
      padding: 8px 14px;
      margin-bottom: 12px;
      border: 1px solid var(--line-strong);
      border-radius: var(--radius);
      background: var(--panel);
      color: var(--text);
      font: inherit;
      cursor: pointer;
    }}
    [data-card-message] {{ margin-inline-start: 8px; color: var(--muted); }}
    article.compact-review {{
      contain-intrinsic-size: auto 680px;
      margin-bottom: 10px;
    }}
    .compact-review .card-head {{ border-bottom: 0; }}
    .compact-review-summary {{ color: var(--muted); font-size: 12px; padding: 0 16px 14px; }}
    .compact-review-links {{ display: inline-flex; flex-wrap: wrap; gap: 8px; margin-left: 8px; }}
    .compact-review-links a {{ color: var(--accent); font-size: 12px; font-weight: 700; text-decoration: none; }}
    .compact-review-links a:hover {{ text-decoration: underline; }}
    .compact-review-charts {{
      max-width: 1180px;
      margin: 0 auto 10px;
      border: 1px solid var(--line);
      border-radius: 10px;
      overflow: hidden;
      background: #ffffff;
    }}
    .compact-review-charts .chart-frame {{ border-bottom: 0; }}
    details.compact-review-details {{ border-top: 1px solid var(--line); background: var(--panel); }}
    details.compact-review-details > summary {{
      cursor: pointer;
      padding: 11px 16px;
      color: var(--accent);
      font-size: 12px;
      font-weight: 800;
    }}
    details.compact-review-details[open] > summary {{ border-bottom: 1px solid var(--line); }}
    .card-head {{
      display: flex;
      justify-content: space-between;
      gap: 16px;
      align-items: flex-start;
      padding: 14px 16px 12px;
      border-bottom: 1px solid var(--line);
      background: var(--panel);
    }}
    .symbol {{ font-size: 18px; font-weight: 800; letter-spacing: -.3px; display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }}
    .meta {{ color: var(--muted); font-size: 12px; margin-top: 6px; }}
    .reasons, .metrics {{ color: var(--muted); font-size: 13px; }}
    .score {{
      min-width: 56px;
      height: 56px;
      border-radius: 12px;
      display: grid;
      place-items: center;
      background: var(--soft);
      color: var(--text);
      border: 1px solid var(--line);
      font-size: 20px;
      font-weight: 800;
      letter-spacing: -.5px;
      text-align: center;
      flex: 0 0 auto;
    }}
    .badge {{
      display: inline-flex;
      align-items: center;
      height: 22px;
      border-radius: 999px;
      padding: 0 9px;
      font-size: 11px;
      font-weight: 750;
      letter-spacing: .2px;
      background: #eef2ff;
      color: #4338ca;
      border: 1px solid #e0e7ff;
    }}
    .card-head > div:first-child {{ min-width: 0; max-width: 100%; }}
    .symbol .badge {{ margin: 0; }}
    .badge.sector-badge {{
      cursor: pointer;
      height: auto;
      min-height: 22px;
      max-width: 100%;
      flex-wrap: wrap;
      overflow-wrap: anywhere;
      gap: 3px;
      font-family: inherit;
      text-align: left;
    }}
    .sector-badge:focus-visible {{ outline: 2px solid var(--accent); outline-offset: 2px; }}
    .sector-badge .sector-quadrant-badge {{ height: auto; padding: 0 4px; }}
    .badge.near-badge {{ background: #fffbeb; color: var(--warn); border-color: #fde68a; }}
    .badge.warning-badge {{ background: #fef3c7; color: #92400e; border-color: #fcd34d; }}
    .badge.triggered {{ background: #dcfce7; color: var(--good); border-color: #bbf7d0; }}
    .badge.waiting {{ background: #fef3c7; color: var(--warn); border-color: #fde68a; }}
    .badge.short {{ background: #fee2e2; color: var(--bad); border-color: #fecaca; }}
    .badge.long {{ background: #dcfce7; color: var(--good); border-color: #bbf7d0; }}
    .badge.change-new {{ background: #ecfeff; color: #0e7490; border-color: #cffafe; }}
    .badge.change-triggered {{ background: #eff6ff; color: #1d4ed8; border-color: #bfdbfe; }}
    .badge.change-improved {{ background: #dcfce7; color: #166534; border-color: #bbf7d0; }}
    .badge.change-weaker {{ background: #fff7ed; color: #c2410c; border-color: #fed7aa; }}
    .badge.change-dropped {{ background: #fee2e2; color: var(--bad); border-color: #fecaca; }}
    .badge.change-unchanged, .badge.change-first_run {{ background: var(--soft); color: #475569; border-color: var(--line); }}
    .card-content {{
      display: block;
      background: var(--panel);
    }}
    .card-content.no-chart {{
      grid-template-columns: 1fr;
    }}
    .chart-frame {{
      background: var(--panel);
      border-bottom: 1px solid var(--line);
      min-width: 0;
    }}
    .chart-frame > .chart-tile {{
      border: 0;
      border-radius: 0;
      border-bottom: 1px solid var(--line);
    }}
    .chart-frame img {{
      display: block;
      width: 100%;
      height: auto;
      background: #ffffff;
    }}
    .lazy-chart {{
      aspect-ratio: 16 / 9;
      object-fit: contain;
    }}
    .chart-pair {{
      display: grid;
      grid-template-columns: minmax(0, 1.55fr) minmax(0, 1fr);
      gap: 0;
      padding: 0;
      align-items: stretch;
    }}
    .chart-tile {{
      border: 0;
      border-radius: 0;
      overflow: hidden;
      background: #ffffff;
      min-width: 0;
    }}
    .chart-pair > .chart-tile + .chart-tile {{
      border-left: 1px solid var(--line);
      background: #fcfdfe;
    }}
    .chart-tile strong {{
      display: block;
      padding: 9px 12px;
      border-bottom: 1px solid var(--line);
      background: #fbfcfe;
      color: #334155;
      font-size: 11px;
      font-weight: 800;
      letter-spacing: .4px;
      text-transform: uppercase;
    }}
    .chart-tile img {{ border: 0; }}
    .rrg-reference {{
      border: 1px solid #dbeafe;
      border-radius: var(--radius);
      background: #f8fbff;
      padding: 12px;
      margin-bottom: 14px;
      color: #1f2937;
    }}
    .rrg-reference .reasons {{
      color: var(--text);
      font-weight: 800;
      text-transform: none;
      letter-spacing: 0;
      font-size: 13px;
      margin-bottom: 8px;
    }}
    .rrg-reference .meta {{
      color: var(--muted);
      font-size: 12px;
    }}
    .chart-frame > .rrg-reference {{
      display: flex;
      align-items: flex-start;
      gap: 10px;
      border: 0;
      border-top: 1px solid var(--line);
      border-radius: 0;
      background: #fbfcfe;
      padding: 11px 14px;
      margin: 0;
    }}
    .chart-frame > .rrg-reference::before {{
      content: "";
      flex: 0 0 auto;
      width: 9px;
      height: 9px;
      margin-top: 4px;
      border-radius: 50%;
      background: var(--accent);
    }}
    .body {{
      padding: 16px;
      min-width: 0;
      background: var(--panel);
      color: var(--text);
    }}
    .metrics {{
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 8px;
      margin-bottom: 14px;
    }}
    .metric {{
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 9px 10px;
      background: var(--soft);
      min-height: 54px;
    }}
    .metric span {{ color: var(--muted); font-size: 11px; font-weight: 600; }}
    .metric strong {{ display: block; color: var(--text); margin-top: 4px; font-size: 14px; font-weight: 750; letter-spacing: -.2px; }}
    .reasons {{ font-size: 11px; font-weight: 800; text-transform: uppercase; letter-spacing: .5px; color: var(--faint); margin-bottom: 6px; }}
    .body ul {{ color: #334155; font-size: 13px; line-height: 1.55; }}
    .body ul li::marker {{ color: var(--accent); }}
    .direction-authority {{
      border: 1px solid var(--line);
      border-radius: var(--radius);
      background: var(--soft);
      padding: 12px;
      margin-bottom: 14px;
    }}
    .direction-authority .metrics {{ margin-bottom: 8px; grid-template-columns: repeat(3, minmax(0, 1fr)); }}
    details.lower-tf-review {{
      border: 1px solid #cbd5e1;
      border-radius: 8px;
      background: #f8fafc;
      margin-top: 14px;
      overflow: hidden;
    }}
    details.lower-tf-review summary {{
      cursor: pointer;
      padding: 10px 12px;
      font-weight: 800;
      color: #1f2937;
      background: #ffffff;
      border-bottom: 1px solid #e5e7eb;
    }}
    details.lower-tf-review[open] summary {{ border-bottom-color: #cbd5e1; }}
    .lower-tf-body {{
      padding: 12px;
      display: grid;
      gap: 12px;
    }}
    .lower-tf-card {{
      border: 1px solid #e5e7eb;
      border-radius: 8px;
      background: #ffffff;
      overflow: hidden;
    }}
    .lower-tf-head {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      gap: 8px;
      padding: 10px 12px;
      border-bottom: 1px solid #e5e7eb;
      font-size: 13px;
    }}
    .lower-tf-head strong {{ color: var(--text); }}
    .lower-tf-note {{
      padding: 10px 12px;
      color: var(--muted);
      font-size: 13px;
      border-bottom: 1px solid #e5e7eb;
    }}
    .lower-tf-card img {{ border-bottom: 0; }}
    ul {{ margin: 8px 0 0; padding-left: 20px; }}
    a {{ color: var(--accent); text-decoration: none; }}
    a:hover {{ text-decoration: underline; }}
    .empty {{
      background: var(--dark-panel);
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 24px;
      color: var(--muted);
    }}
    h2 {{ margin: 30px 0 14px; font-size: 18px; font-weight: 800; }}
    .main-column h2 {{ color: var(--text); }}
    .main-column > h2:first-child {{ margin-top: 8px; }}
    .section-note {{ margin: 0 0 16px; color: var(--muted); }}
    .near {{
      overflow: hidden;
    }}
    .near .failures {{ color: #991b1b; }}
    details.coverage {{
      background: var(--dark-panel);
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 16px 20px;
      margin-bottom: 24px;
    }}
    details.coverage summary {{
      cursor: pointer;
      font-weight: 700;
    }}
    .coverage-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
      gap: 16px;
      margin-top: 16px;
    }}
    .coverage-market {{
      border-top: 1px solid var(--line);
      padding-top: 10px;
    }}
    .coverage-market h3 {{
      margin: 0 0 8px;
      font-size: 15px;
    }}
    .symbols {{
      color: var(--muted);
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 12px;
      line-height: 1.6;
      overflow-wrap: anywhere;
    }}
    .symbol-chip {{
      display: inline-block;
      border: 1px solid var(--line);
      border-radius: 6px;
      padding: 2px 6px;
      margin: 2px;
      background: var(--soft);
      color: #475569;
    }}
    .data-errors {{
      margin-top: 12px;
      color: #991b1b;
      font-size: 13px;
    }}
    @media (prefers-color-scheme: dark) {{
      :root {{
        --text: #e5e7eb;
        --muted: #94a3b8;
        --faint: #64748b;
        --line: #263244;
        --line-strong: #3b4a60;
        --soft: #111827;
        --panel: #0f172a;
        --dark-panel: #111827;
        --dark-panel-2: #1f2937;
        --chrome: #0b1120;
        --bg: #080d17;
        --accent: #60a5fa;
        --good: #4ade80;
        --warn: #fbbf24;
        --bad: #f87171;
        --shadow-sm: 0 1px 2px rgba(0,0,0,.28);
        --shadow: 0 8px 26px rgba(0,0,0,.32);
        --shadow-lg: 0 20px 52px rgba(0,0,0,.42);
      }}
      aside.nav {{
        background: #080d17;
        color: #e5e7eb;
      }}
      header {{
        background: rgba(11, 17, 32, .9);
      }}
      .toolbar {{
        background: rgba(8, 13, 23, .92);
      }}
      input, select {{
        color-scheme: dark;
      }}
      .tag, .rrg-chart-title, .market-status-symbol em, .symbol-chip, .body ul, .chart-tile strong {{
        color: #cbd5e1;
      }}
      .bar {{
        background: #334155;
      }}
      .rrg-svg, .chart-frame img, .chart-tile {{
        background: #0b1120;
      }}
      .chart-pair > .chart-tile + .chart-tile, .chart-tile strong, .chart-frame > .rrg-reference {{
        background: #101827;
      }}
      .rrg-axis {{
        stroke: #94a3b8;
      }}
      .rrg-gridline {{
        stroke: #243449;
      }}
      .rrg-dot {{
        stroke: #0b1120;
      }}
      .rrg-label {{
        fill: #e5e7eb;
        stroke: #0b1120;
      }}
      .rrg-small-label, .rrg-legend {{
        fill: #94a3b8;
      }}
      .rrg-quad-leading {{ fill: #12391f; opacity: .58; }}
      .rrg-quad-weakening {{ fill: #3a240d; opacity: .58; }}
      .rrg-quad-lagging {{ fill: #3b1518; opacity: .58; }}
      .rrg-quad-improving {{ fill: #123251; opacity: .54; }}
      .sector-table-row.is-selected {{ background: rgba(96, 165, 250, 0.16); }}
      .sector-quadrant-badge.quadrant-leading {{ background: #12351f; color: #4ade80; border-color: #166534; }}
      .sector-quadrant-badge.quadrant-improving {{ background: #122a55; color: #93c5fd; border-color: #1d4ed8; }}
      .sector-quadrant-badge.quadrant-weakening {{ background: #3b2f16; color: #fbbf24; border-color: #854d0e; }}
      .sector-quadrant-badge.quadrant-lagging {{ background: #3f1518; color: #f87171; border-color: #7f1d1d; }}
      .sector-tooltip {{
        background: rgba(15, 23, 42, 0.96);
        border-color: #475569;
      }}
      .rrg-reference {{
        border-color: #1e3a5f;
        background: #0d1b2d;
        color: #dbeafe;
      }}
      details.lower-tf-review, .lower-tf-card {{
        border-color: var(--line);
        background: var(--soft);
      }}
      details.lower-tf-review summary {{
        color: var(--text);
        background: var(--panel);
        border-bottom-color: var(--line);
      }}
      .lower-tf-head, .lower-tf-note {{
        border-bottom-color: var(--line);
      }}
      .badge {{
        background: #1e293b;
        color: #c7d2fe;
        border-color: #334155;
      }}
      .badge.near-badge, .badge.warning-badge, .badge.waiting {{
        background: #3b2f16;
        color: #fbbf24;
        border-color: #854d0e;
      }}
      .badge.triggered, .badge.long, .badge.change-improved {{
        background: #12351f;
        color: #4ade80;
        border-color: #166534;
      }}
      .badge.short, .badge.change-dropped {{
        background: #3f1518;
        color: #f87171;
        border-color: #7f1d1d;
      }}
      .badge.change-new {{
        background: #0f3340;
        color: #67e8f9;
        border-color: #155e75;
      }}
      .badge.change-triggered {{
        background: #122a55;
        color: #93c5fd;
        border-color: #1d4ed8;
      }}
      .badge.change-weaker {{
        background: #3b2412;
        color: #fdba74;
        border-color: #9a3412;
      }}
      .badge.change-unchanged, .badge.change-first_run {{
        background: var(--soft);
        color: #cbd5e1;
        border-color: var(--line);
      }}
      .near .failures, .data-errors {{
        color: #fca5a5;
      }}
    }}
    @media (max-width: 1180px) {{
      .app {{ grid-template-columns: 1fr; }}
      aside.nav {{ position: static; height: auto; }}
      .layout {{ display: block; }}
      .side-panel {{ position: static; }}
      .stats {{ grid-template-columns: repeat(4, 1fr); }}
      .toolbar {{ grid-template-columns: repeat(2, 1fr); }}
      .overview-head {{ display: block; }}
      .overview-score {{ min-width: 0; margin-top: 12px; }}
      .market-status-grid {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
      .card-content {{ grid-template-columns: 1fr; }}
      .chart-pair {{ grid-template-columns: 1fr; }}
      .chart-frame {{ border-bottom: 1px solid #cbd5e1; }}
    }}
    @media (max-width: 720px) {{
      .page {{ padding: 16px; }}
      header {{ grid-template-columns: minmax(0, 1fr); margin-inline: -16px; }}
      .run-meta {{ justify-content: flex-start; }}
      .toolbar {{ grid-template-columns: 1fr; }}
      .card-head {{ flex-direction: column; }}
      .score {{ text-align: left; }}
      .overview-score, .market-status-grid, .sector-rrg-grid, .stock-rrg-row {{ grid-template-columns: minmax(0, 1fr); }}
      .stats, .metrics {{ grid-template-columns: 1fr; }}
    }}
  </style>
</head>
<body>
  <div class="app">
    <aside class="nav">
      <div class="brand"><div class="mark">FP</div><div><strong>Filter Pattern</strong><span>{escape(timeframe)} multi-setup scanner</span></div></div>
      <div class="side-section">
        <div class="side-label">Report</div>
        <div class="nav-pill active"><span>All Qualified</span><span class="count">{len(candidates)}</span></div>
        <div class="nav-pill"><span>Triggered</span><span class="count">{triggered}</span></div>
        <div class="nav-pill"><span>Waiting</span><span class="count">{waiting}</span></div>
      <div class="nav-pill"><span>Warnings</span><span class="count">{len(trigger_warnings)}</span></div>
      <div class="nav-pill"><span>Continue Watching</span><span class="count">{len(all_review_setups)}</span></div>
      <div class="nav-pill"><span>Near Match</span><span class="count">{len(near_matches)}</span></div>
      <div class="nav-pill"><span>Exness Supported</span><span class="count">{exness_count}</span></div>
      </div>
      <div class="side-section">
        <div class="side-label">Setups</div>
        {_setup_nav_items(candidates)}
      </div>
      <div class="side-section">
        <div class="side-label">Markets</div>
        {_market_nav_items(scanned_by_market)}
      </div>
    </aside>
    <main class="page">
      <header>
        <div>
          <h1>All Pattern Scanner Report</h1>
          <div class="summary">
            {escape(timeframe)} Scanner Report · Generated {escape(payload.get("generated_at", ""))} ·
            Technique: {escape(technique)} · Setup: {escape(setup)}
          </div>
        </div>
        <div class="run-meta">
          <span class="tag">Universe: {escape(str(payload.get("config", {}).get("universe", "csv")))}</span>
          <span class="tag">Timeframe: {escape(timeframe)}</span>
          <span class="tag">Broker: {escape(broker_filter)}</span>
          <span class="tag">Source: {escape(str(payload.get("config", {}).get("data_source", "CSV")))}</span>
          <span class="tag">Data as of: {escape(str(payload.get("data_as_of") or "unknown"))}</span>
          {_market_data_tags(payload)}
        </div>
      </header>
      <section class="stats">
        <div class="stat"><strong>{escape(str(payload.get("scanned_symbols", 0)))}</strong><span>Scanned</span></div>
        <div class="stat"><strong>{escape(str(len(candidates)))}</strong><span>Qualified</span></div>
        <div class="stat"><strong>{escape(str(len(trigger_warnings)))}</strong><span>Near break warnings</span></div>
        <div class="stat"><strong>{escape(str(triggered))}</strong><span>Triggered</span></div>
        <div class="stat"><strong>{escape(str(waiting))}</strong><span>Waiting / near pivot</span></div>
        <div class="stat"><strong>{escape(str(new_count))}</strong><span>New since last run</span></div>
        <div class="stat"><strong>{escape(str(changed_count))}</strong><span>Changed</span></div>
        <div class="stat"><strong>{escape(str(dropped_count))}</strong><span>Dropped</span></div>
        <div class="stat"><strong>{escape(avg_score)}</strong><span>Average score</span></div>
        <div class="stat"><strong>{escape(str(data_errors))}</strong><span>Data unavailable</span></div>
      </section>
      {rrg_overview}
      {sector_charts if timeframe == "D1" else ""}
      {compass_overview}
      <div class="toolbar">
        <input id="search" type="search" placeholder="Search symbol, setup, market, TradingView id">
        <select id="timeframeFilter"><option value="all">All timeframes</option>{timeframe_options}</select>
        <select id="marketFilter"><option value="all">All markets</option>{market_options}</select>
        {sector_filter}
        <select id="brokerFilter"><option value="all">All broker support</option><option value="exness">Exness supported</option><option value="not-exness">Not Exness supported</option></select>
        <select id="statusFilter">
          <option value="all">All statuses</option>
          <option value="warning">Near break warning</option>
          <option value="qualified">Qualified</option>
          <option value="review">Continue watching</option>
          <option value="near">Near match</option>
          <option value="dropped">Dropped</option>
          <option value="not_configured">Not configured</option>
          <option value="coverage">Coverage</option>
        </select>
        <select id="techniqueFilter"><option value="all">All techniques</option>{technique_options}</select>
        <select id="setupFilter"><option value="all">All setups</option>{setup_options}</select>
        <select id="directionFilter"><option value="all">Long + Short</option><option value="long">Long</option><option value="short">Short</option></select>
        <select id="changeFilter"><option value="all">All changes</option>{change_options}</select>
        <select id="scoreFilter"><option value="0">Score 0+</option><option value="80">Score 80+</option><option value="85">Score 85+</option><option value="90">Score 90+</option><option value="95">Score 95+</option></select>
        <select id="dedupFilter"><option value="off">All pattern matches</option><option value="symbol">One chart per symbol</option></select>
      </div>
      {section_nav}
      {paged_note}
      {sector_charts if timeframe != "D1" else ""}
      <div id="filterCount" class="filter-count" aria-live="polite"></div>
      {sector_status_card}
      <div class="layout">
        <section class="main-column">
          {coverage_rows}
          {warning_rows}
          {headings["qualified"]}
          {rows}
          {dropped_rows}
          {review_rows}
          {near_rows}
          {not_configured_rows}
        </section>
      </div>
    </main>
  </div>
  {page_index}
  <script>
    const search = document.getElementById('search');
    const timeframeFilter = document.getElementById('timeframeFilter');
    const marketFilter = document.getElementById('marketFilter');
    const sectorFilter = document.getElementById('sectorFilter');
    const sectorCharts = document.querySelectorAll('[data-sector-market]');
    const stockRrgRows = document.querySelectorAll('[data-stock-rrg-section]');
    const sectorActions = document.querySelectorAll('[data-sector-action]:not(.sector-badge)');
    const sectorStatusCard = document.getElementById('sectorStatusCard');
    const sectorSeriesByKey = new Map();
    for (const seriesEl of document.querySelectorAll('.sector-series[data-sector-action]')) {{
      sectorSeriesByKey.set(seriesEl.dataset.sectorAction, seriesEl);
    }}
    const sectorsByQuadrant = new Map();
    for (const point of document.querySelectorAll('[data-sector-quadrant]')) {{
      const key = point.dataset.sectorQuadrant;
      if (!sectorsByQuadrant.has(key)) {{
        sectorsByQuadrant.set(key, new Set());
      }}
      sectorsByQuadrant.get(key).add(point.dataset.sectorAction);
    }}
    const brokerFilter = document.getElementById('brokerFilter');
    const statusFilter = document.getElementById('statusFilter');
    const techniqueFilter = document.getElementById('techniqueFilter');
    const setupFilter = document.getElementById('setupFilter');
    const directionFilter = document.getElementById('directionFilter');
    const changeFilter = document.getElementById('changeFilter');
    const scoreFilter = document.getElementById('scoreFilter');
    const dedupFilter = document.getElementById('dedupFilter');
    const filterCount = document.getElementById('filterCount');
    const coverageSection = document.getElementById('coverageSection');
    let coverageOpenedByFilter = false;
    const pageIndex = document.getElementById('cardPageIndex');
    const localFile = pageIndex && location.protocol === 'file:';
    if (localFile) document.getElementById('localCardNotice').hidden = false;
    const cardPage = pageIndex && !localFile ? JSON.parse(pageIndex.textContent) : null;
    const filterable = cardPage
      ? pagedRecords(cardPage)
      : Array.from(document.querySelectorAll('[data-filterable="true"]'), recordFromElement);
    let imageObserver = null;

    function loadDeferredImage(image) {{
      const src = image.dataset.src;
      if (!src) {{
        return;
      }}
      image.src = src;
      image.removeAttribute('data-src');
    }}

    if ('IntersectionObserver' in window) {{
      imageObserver = new IntersectionObserver((entries, observer) => {{
        for (const entry of entries) {{
          if (entry.isIntersecting) {{
            loadDeferredImage(entry.target);
            observer.unobserve(entry.target);
          }}
        }}
      }}, {{ rootMargin: '800px 0px' }});
    }}

    function observeDeferredImages(root) {{
      for (const image of root.querySelectorAll('img[data-src]')) {{
        if (imageObserver) {{
          imageObserver.observe(image);
        }} else {{
          loadDeferredImage(image);
        }}
      }}
    }}

    observeDeferredImages(document);

    document.addEventListener('toggle', (event) => {{
      const details = event.target;
      if (!details.matches?.('details[data-lazy-details]') || !details.open || details.dataset.hydrated === 'true') {{
        return;
      }}
      const template = details.querySelector('template');
      const content = details.querySelector('.lazy-details-content');
      if (template && content) {{
        content.append(template.content.cloneNode(true));
        template.remove();
        details.dataset.hydrated = 'true';
        observeDeferredImages(content);
      }}
    }}, true);

    const rrgOverview = document.querySelector('.rrg-overview');
    const rrgFocusShells = Array.from(rrgOverview?.querySelectorAll('[data-rrg-focus-shell]') || []);
    const rrgFocusControls = Array.from(rrgOverview?.querySelectorAll('[data-rrg-focus]') || []);
    const rrgShowAll = document.getElementById('rrgShowAll');
    let rrgFocus = null;

    function updateRrgOverview(market) {{
      const shells = Array.from(document.querySelectorAll('[data-rrg-market]'));
      if (!shells.length) {{
        return;
      }}
      const activeMarket = market === 'all' ? 'all' : market;
      let activeShell = null;
      for (const shell of shells) {{
        if (shell.dataset.rrgMarket === activeMarket) {{
          activeShell = shell;
          break;
        }}
      }}
      if (!activeShell) {{
        activeShell = shells.find((shell) => shell.dataset.rrgMarket === 'all') || shells[0];
      }}
      for (const shell of shells) {{
        shell.hidden = rrgFocus !== null || shell !== activeShell;
      }}
      for (const shell of rrgFocusShells) {{
        shell.hidden = shell !== rrgFocus?.shell;
      }}
      for (const control of rrgFocusControls) {{
        if (control.hasAttribute('aria-pressed')) {{
          control.setAttribute('aria-pressed', String(control.dataset.rrgFocus === rrgFocus?.key));
        }}
      }}
      rrgShowAll.hidden = rrgFocus === null;
      const mode = document.getElementById('rrgChartMode');
      if (rrgFocus) {{
        const title = `${{rrgFocus.name}} RRG`;
        rrgFocus.shell.querySelector('.rrg-chart-title strong').textContent = title;
        rrgFocus.shell.querySelector('svg').setAttribute('aria-label', title);
        mode.textContent = `${{rrgFocus.name}} only`;
      }} else {{
        mode.textContent = activeShell.dataset.rrgMarket === 'all'
          ? 'All markets: representative RRG trails'
          : `${{activeShell.dataset.rrgMarket}}: daily market RRG`;
      }}
    }}

    function clearRrgFocus(restoreFocus) {{
      if (!rrgFocus) {{
        return;
      }}
      const {{opener, key}} = rrgFocus;
      const restore = restoreFocus || document.activeElement === rrgShowAll;
      rrgFocus = null;
      updateRrgOverview(marketFilter.value);
      if (restore) {{
        const visibleOpener = opener.closest('[hidden]')
          ? rrgFocusControls.find((control) => control.dataset.rrgFocus === key && !control.closest('[hidden]'))
          : opener;
        (visibleOpener || marketFilter).focus({{preventScroll: true}});
      }}
    }}

    function selectRrgFocus(opener) {{
      const key = opener.dataset.rrgFocus;
      if (rrgFocus?.key === key) {{
        clearRrgFocus(true);
        return;
      }}
      const shell = rrgFocusShells.find((candidate) =>
        candidate.dataset.rrgFocusShell === key || candidate.dataset.rrgFocusAlias === key);
      if (!shell) {{
        return;
      }}
      rrgFocus = {{key, shell, opener, name: opener.dataset.rrgFocusName}};
      updateRrgOverview(marketFilter.value);
      if (opener.closest('[hidden]')) {{
        rrgShowAll.focus({{preventScroll: true}});
      }}
      const {{top, bottom, height}} = shell.getBoundingClientRect();
      const viewportHeight = document.documentElement.clientHeight;
      const visibleHeight = Math.min(bottom, viewportHeight) - Math.max(top, 0);
      if (visibleHeight < .75 * Math.min(height, viewportHeight)) {{
        shell.scrollIntoView({{block: 'nearest', inline: 'nearest',
          behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth'}});
      }}
    }}

    for (const control of rrgFocusControls) {{
      control.addEventListener('click', () => selectRrgFocus(control));
      if (control.matches('g')) {{
        control.addEventListener('keydown', (event) => {{
          if (event.key === 'Enter' || event.key === ' ') {{
            event.preventDefault();
            if (!event.repeat) selectRrgFocus(control);
          }}
        }});
      }}
    }}
    rrgShowAll?.addEventListener('click', () => clearRrgFocus(true));
    document.addEventListener('keydown', (event) => {{
      if (event.key === 'Escape' && !event.defaultPrevented && rrgFocus) {{
        clearRrgFocus(true);
      }}
    }});

    function recordFromElement(element) {{
      const dataset = element.dataset;
      return {{
        dataset, element,
        isCard: element.classList.contains('result-card'),
        searchText: (dataset.symbols || element.textContent || '').toLowerCase()
      }};
    }}

    function pagedRecords(index) {{
      const coverage = coverageSection.querySelectorAll('[data-filterable="true"]');
      const inline = new Map(Array.from(document.querySelectorAll('[data-card-section]'), section => [
        section.dataset.cardSection, section.querySelector('[data-card-list]').children
      ]));
      return index.records.map(([sectionCode, fragment, offset, ...values]) => {{
        const section = index.dictionaries.section[sectionCode];
        const dataset = {{}};
        index.keys.forEach((key, i) => {{
          const dictionary = index.dictionaries[key];
          dataset[key] = dictionary ? dictionary[values[i]] : values[i];
        }});
        const element = section === null ? coverage[offset]
          : fragment === -1 ? inline.get(section)[offset] : null;
        return {{
          section, fragment, offset, dataset, element, isCard: section !== null,
          searchText: dataset.symbols.toLowerCase()
        }};
      }});
    }}

    function dedupRank(node) {{
      const statusPriority = {{
        qualified: 6,
        warning: 5,
        review: 4,
        near: 3,
        dropped: 2,
        not_configured: 1
      }};
      return {{
        status: statusPriority[node.dataset.status || ''] || 0,
        score: Number(node.dataset.score || '0')
      }};
    }}

    function isBetterDedupCard(candidate, current) {{
      if (!current) {{
        return true;
      }}
      const candidateRank = dedupRank(candidate);
      const currentRank = dedupRank(current);
      if (candidateRank.status !== currentRank.status) {{
        return candidateRank.status > currentRank.status;
      }}
      return candidateRank.score > currentRank.score;
    }}

    function matchRecords(records, filters, sectorsByQuadrant) {{
      const {{text, timeframe, market, sector, broker, status, technique, setup, direction, change, minimumScore, dedupMode}} = filters;
      const filtersActive = Boolean(text) || timeframe !== 'all' || market !== 'all' || sector !== 'all' || broker !== 'all' || status !== 'all' || technique !== 'all' || setup !== 'all' || direction !== 'all' || change !== 'all' || minimumScore > 0 || dedupMode !== 'off';
      const matched = [];
      const bestBySymbol = new Map();
      const selectedDedupCards = new Set();
      const visibleSymbols = new Set();
      for (const node of records) {{
        const nodeTimeframe = node.dataset.timeframe || '';
        const nodeMarket = node.dataset.market || '';
        const nodeStatus = node.dataset.status || '';
        const nodeExness = node.dataset.exness || '';
        const nodeTechnique = node.dataset.technique || '';
        const nodeSetup = node.dataset.setup || '';
        const nodeDirection = node.dataset.direction || '';
        const nodeEmaSide = node.dataset.emaSide || '';
        const nodeChange = node.dataset.change || '';
        const nodeScore = Number(node.dataset.score || '0');
        const matchesTimeframe = timeframe === 'all' || nodeStatus === 'coverage' || nodeTimeframe === timeframe;
        const matchesMarket = market === 'all' || nodeMarket === market;
        const sectorKey = node.dataset.sector ? `sector|${{nodeMarket}}|${{node.dataset.sector}}` : '';
        const matchesSector = sector === 'all' || sector === sectorKey || sectorsByQuadrant.get(sector)?.has(sectorKey);
        const matchesBroker = broker === 'all' || nodeStatus === 'coverage' || (broker === 'exness' && nodeExness === 'true') || (broker === 'not-exness' && nodeExness !== 'true');
        const matchesStatus = status === 'all' || nodeStatus === status;
        const matchesTechnique = technique === 'all' || nodeStatus === 'coverage' || nodeTechnique === technique;
        const matchesSetup = setup === 'all' || nodeStatus === 'coverage' || nodeSetup === setup;
        const directionBlocked = direction !== 'all' && nodeDirection && nodeDirection !== direction;
        const matchesDirection = nodeStatus === 'coverage' || !directionBlocked;
        const matchesEmaSide = direction === 'all' || nodeStatus === 'coverage' || (direction === 'long' && nodeEmaSide === 'above') || (direction === 'short' && nodeEmaSide === 'below');
        const matchesChange = change === 'all' || nodeStatus === 'coverage' || nodeChange === change;
        const matchesScore = nodeStatus === 'coverage' || nodeScore >= minimumScore;
        const matchesText = !text || node.searchText.includes(text);
        const visible = matchesTimeframe && matchesMarket && matchesSector && matchesBroker && matchesStatus && matchesTechnique && matchesSetup && matchesDirection && matchesEmaSide && matchesChange && matchesScore && matchesText;
        if (!visible) {{
          continue;
        }}
        matched.push(node);
        if (dedupMode === 'symbol' && node.isCard) {{
          const symbolKey = (node.dataset.symbol || '').trim();
          if (symbolKey && isBetterDedupCard(node, bestBySymbol.get(symbolKey))) {{
            bestBySymbol.set(symbolKey, node);
          }}
        }}
      }}
      for (const bestNode of bestBySymbol.values()) {{
        selectedDedupCards.add(bestNode);
      }}
      const visible = matched.filter(node => dedupMode !== 'symbol' || !node.isCard || selectedDedupCards.has(node));
      let visibleResults = 0;
      const sectionCounts = new Map();
      for (const node of visible) {{
        if (node.isCard) {{
          visibleResults += 1;
          sectionCounts.set(node.dataset.status, (sectionCounts.get(node.dataset.status) || 0) + 1);
          const symbol = (node.dataset.symbol || '').trim();
          if (symbol) {{
            visibleSymbols.add(`${{node.dataset.market || ''}}|${{symbol}}`);
          }}
        }}
      }}
      return {{visible, visibleResults, sectionCounts, shownStockCount: visibleSymbols.size, filtersActive}};
    }}

    function applyFilters() {{
      clearTimeout(searchTimer);
      const text = search.value.trim().toLowerCase();
      const timeframe = timeframeFilter.value;
      const market = marketFilter.value;
      const sector = sectorFilter?.value || 'all';
      for (const row of stockRrgRows) {{
        row.hidden = market !== 'all' && row.dataset.stockRrgSection !== market;
      }}
      for (const chart of sectorCharts) {{
        chart.hidden = market !== 'all' && chart.dataset.sectorMarket !== market;
      }}
      if (sectorFilter) {{
        for (const group of sectorFilter.querySelectorAll('optgroup')) {{
          group.hidden = market !== 'all' && group.label !== market;
          group.disabled = group.hidden;
        }}
        sectorFilter.hidden = market !== 'all' && !Array.from(sectorFilter.querySelectorAll('optgroup')).some(group => !group.hidden);
      }}
      updateRrgOverview(market);
      const broker = brokerFilter.value;
      const status = statusFilter.value;
      const technique = techniqueFilter.value;
      const setup = setupFilter.value;
      const direction = directionFilter.value;
      const change = changeFilter.value;
      const minimumScore = Number(scoreFilter.value || '0');
      const dedupMode = dedupFilter.value;
      const {{visible, visibleResults, sectionCounts, shownStockCount, filtersActive}} = matchRecords(
        filterable, {{text, timeframe, market, sector, broker, status, technique, setup, direction, change, minimumScore, dedupMode}}, sectorsByQuadrant
      );
      const visibleRecords = new Set(visible);
      for (const node of pagination ? coverageRecords : filterable) {{
        node.element.style.display = visibleRecords.has(node) ? '' : 'none';
      }}
      if (pagination) {{
        pagination.render(visible, sectionCounts);
      }}
      if (coverageSection) {{
        const showCoverage = status === 'coverage';
        coverageSection.style.display = showCoverage || !filtersActive ? '' : 'none';
        if (showCoverage && !coverageSection.open) {{
          coverageSection.open = true;
          coverageOpenedByFilter = true;
        }} else if (!showCoverage && coverageOpenedByFilter) {{
          coverageSection.open = false;
          coverageOpenedByFilter = false;
        }}
      }}
      filterCount.textContent = `${{visibleResults}} result card(s) visible`;
      syncSectorRrg(sector, shownStockCount);
    }}


    function createPagination(index) {{
      const cache = new Map();
      const requests = new Map();
      const queue = [];
      let running = 0;
      let nextWarm = 0;
      let warming = false;
      let idleScheduled = false;
      let version = 0;
      const atIdle = window.requestIdleCallback?.bind(window) || (callback => setTimeout(callback, 1));
      const sections = new Map();
      const sentinelObserver = 'IntersectionObserver' in window
        ? new IntersectionObserver(entries => {{
          for (const entry of entries) {{
            if (entry.isIntersecting) {{
              const state = sections.get(entry.target.parentElement.dataset.cardSection);
              if (!state.failure) appendBatch(state);
            }}
          }}
        }}, {{rootMargin: '200px 0px'}})
        : null;
      for (const section of document.querySelectorAll('[data-card-section]')) {{
        const key = section.dataset.cardSection;
        const state = {{
          list: section.querySelector('[data-card-list]'),
          sentinel: section.querySelector('[data-card-sentinel]'),
          button: section.querySelector('button.show-more'),
          message: section.querySelector('[data-card-message]'),
          count: document.querySelector(`[data-card-count="${{key}}"]`),
          rendered: new Map(filterable.filter(record => record.section === key && record.element)
            .map(record => [record, record.element])),
          matches: [], offset: 0, pending: false, failure: null, version
        }};
        state.button.addEventListener('click', () => {{
          if (state.failure === 'reload') location.reload();
          else appendBatch(state);
        }});
        sections.set(key, state);
      }}

      function pump() {{
        while (running < 6 && queue.length) {{
          startRequest(queue.shift());
        }}
      }}

      async function startRequest(job) {{
        running += 1;
        try {{
          const response = await fetch(index.fragments[job.id], {{priority: job.priority}});
          if (!response.ok) {{
            throw Object.assign(new Error('Card request failed'), {{status: response.status}});
          }}
          cache.set(job.id, await response.json());
          job.resolve();
        }} catch (error) {{
          job.reject(error);
        }} finally {{
          running -= 1;
          requests.delete(job.id);
          pump();
          scheduleWarm();
        }}
      }}

      function requestFragment(id, priority) {{
        let job = requests.get(id);
        if (!job) {{
          job = {{id, priority}};
          job.promise = new Promise((resolve, reject) => Object.assign(job, {{resolve, reject}}));
          requests.set(id, job);
          if (priority === 'high') queue.push(job);
          else startRequest(job);
        }} else if (priority === 'high') {{
          // An in-flight prefetch can serve a matching card without a second request.
          job.priority = 'high';
        }}
        pump();
        return job.promise;
      }}

      function canWarm() {{
        return warming && running < 2 && nextWarm < index.fragments.length &&
          !Array.from(requests.values()).some(job => job.priority === 'high');
      }}

      function scheduleWarm() {{
        if (idleScheduled || !canWarm()) return;
        idleScheduled = true;
        atIdle(() => {{
          idleScheduled = false;
          while (canWarm()) {{
            const id = nextWarm++;
            if (!cache.has(id) && !requests.has(id)) {{
              requestFragment(id, 'low').catch(() => {{}});
            }}
          }}
        }});
      }}

      function startWarm() {{
        warming = true;
        scheduleWarm();
      }}
      const firstChart = document.querySelector('[data-card-list] img[fetchpriority="high"]');
      if (!firstChart || firstChart.complete) {{
        startWarm();
      }} else {{
        firstChart.addEventListener('load', startWarm, {{once: true}});
        firstChart.addEventListener('error', startWarm, {{once: true}});
      }}

      function updateButton(state) {{
        const more = state.offset < state.matches.length;
        state.button.hidden = !more;
        state.button.textContent = state.failure === 'reload' ? 'Reload' :
          state.failure ? 'Retry loading cards' : 'Show more';
        state.button.setAttribute('aria-disabled', String(state.pending));
        sentinelObserver?.unobserve(state.sentinel);
        if (more && !state.pending && !state.failure) sentinelObserver?.observe(state.sentinel);
      }}

      async function appendBatch(state, limit = state.failure ? state.target : state.offset + {PAGE_CARD_COUNT}) {{
        if (state.pending || state.version !== version || state.offset >= state.matches.length) return;
        const batchVersion = version;
        const batch = state.matches.slice(state.offset, limit);
        const focusedButton = document.activeElement === state.button;
        const firstMissing = batch.find(record => !state.rendered.has(record));
        state.pending = true;
        state.target = limit;
        state.failure = null;
        state.message.textContent = '';
        updateButton(state);
        const results = await Promise.allSettled(batch.map(async (record, position) => {{
          if (state.rendered.has(record)) return;
          let card = record.element;
          if (!card) {{
            if (!cache.has(record.fragment)) {{
              state.message.textContent = 'Loading cards…';
              await requestFragment(record.fragment, 'high');
              if (batchVersion !== version) return;
            }}
            const template = document.createElement('template');
            template.innerHTML = cache.get(record.fragment)[record.offset];
            card = template.content.firstElementChild;
          }}
          // A later fragment can finish first. Insert before the next card already on the page.
          const next = batch.find((other, index) => index > position && state.rendered.has(other));
          state.list.insertBefore(card, state.rendered.get(next) || null);
          state.rendered.set(record, card);
          observeDeferredImages(card);
        }}));
        if (batchVersion !== version) return;
        for (const result of results) {{
          if (result.status !== 'rejected') continue;
          const status = result.reason?.status;
          if (status === 404 || status === 410) {{
            state.failure = 'reload';
            break;
          }}
          state.failure = 'retry';
        }}
        state.message.textContent = state.failure === 'reload'
          ? 'This report was updated. Reload the page to see the latest cards.'
          : state.failure ? 'Could not load cards. Please retry.' : '';
        state.pending = false;
        if (!state.failure) {{
          state.offset += batch.length;
          const firstAdded = state.rendered.get(firstMissing);
          if (focusedButton && document.activeElement === state.button && firstAdded &&
              state.offset === state.matches.length) {{
            firstAdded.tabIndex = -1;
            firstAdded.focus({{preventScroll: true}});
          }}
        }}
        updateButton(state);
      }}

      function invalidate() {{
        version += 1;
        for (const job of queue.splice(0)) {{
          requests.delete(job.id);
          job.resolve(); // Waiting batches check the version before using the fragment.
        }}
      }}

      return {{
        invalidate,
        render(visible, counts) {{
          invalidate();
          for (const state of sections.values()) state.matches = [];
          for (const record of visible) {{
            if (record.isCard) sections.get(record.section).matches.push(record);
          }}
          for (const [key, state] of sections) {{
            const count = counts.get(key) || 0;
            state.count.textContent = ` (${{count}})`;
            let keep = 0;
            while (keep < {PAGE_CARD_COUNT} && state.matches[keep] &&
                   state.list.children[keep] &&
                   state.rendered.get(state.matches[keep]) === state.list.children[keep]) {{
              keep += 1;
            }}
            const kept = new Set(state.matches.slice(0, keep));
            for (const [record, card] of state.rendered) {{
              if (kept.has(record)) continue;
              if (imageObserver) {{
                for (const image of card.querySelectorAll('img[data-src]')) imageObserver.unobserve(image);
              }}
              card.remove();
              state.rendered.delete(record);
            }}
            state.version = version;
            state.offset = keep;
            state.pending = false;
            state.failure = null;
            state.message.textContent = '';
            updateButton(state);
            if (keep < {PAGE_CARD_COUNT}) appendBatch(state, {PAGE_CARD_COUNT});
          }}
        }}
      }};
    }}

    function createQuadrantBadge(quadrant) {{
      const badge = document.createElement('span');
      const normalized = (quadrant || '').toUpperCase();
      const cls = ['LEADING', 'IMPROVING', 'WEAKENING', 'LAGGING'].includes(normalized)
        ? `quadrant-${{normalized.toLowerCase()}}`
        : 'quadrant-neutral';
      badge.className = `sector-quadrant-badge ${{cls}}`;
      badge.textContent = normalized ? normalized.charAt(0) + normalized.slice(1).toLowerCase() : 'RRG unavailable';
      return badge;
    }}

    function resetSectorSelectionState() {{
      for (const chart of sectorCharts) {{
        chart.classList.remove('is-chart-dimmed');
        for (const seriesEl of chart.querySelectorAll('.sector-series')) {{
          seriesEl.classList.remove('is-selected', 'is-dimmed');
          const pt = seriesEl.querySelector('.sector-point');
          if (pt) {{
            pt.setAttribute('r', '5.5');
          }}
        }}
        for (const quadEl of chart.querySelectorAll('.rrg-quad-label')) {{
          quadEl.classList.remove('is-active');
        }}
        for (const rowEl of chart.querySelectorAll('.sector-table-row')) {{
          rowEl.classList.remove('is-selected');
          rowEl.setAttribute('aria-pressed', 'false');
        }}
      }}
    }}

    function renderSectorStatusClearButton() {{
      const clearBtn = document.createElement('button');
      clearBtn.type = 'button';
      clearBtn.className = 'sector-status-clear';
      clearBtn.textContent = 'All sectors';
      clearBtn.addEventListener('click', () => {{
        if (sectorFilter) {{
          sectorFilter.value = 'all';
        }}
        applyFilters();
      }});
      return clearBtn;
    }}

    function bringSeriesToFront(el) {{
      const parent = el?.parentNode;
      if (!parent || el === parent.lastElementChild) {{
        return;
      }}
      const active = document.activeElement;
      let next = el.nextElementSibling;
      while (next) {{
        const following = next.nextElementSibling;
        if (!active || (next !== active && !next.contains(active))) {{
          parent.insertBefore(next, el);
        }}
        next = following;
      }}
    }}

    function syncSectorRrg(sectorValue, shownStockCount) {{
      resetSectorSelectionState();
      if (!sectorStatusCard) {{
        return;
      }}
      sectorStatusCard.replaceChildren();
      sectorStatusCard.className = 'sector-status-card';
      if (!sectorValue || sectorValue === 'all') {{
        sectorStatusCard.hidden = true;
        return;
      }}
      const parts = sectorValue.split('|');
      const kind = parts[0];
      const selMarket = parts[1] || '';
      const selName = parts.slice(2).join('|');
      if (kind === 'sector') {{
        for (const chart of sectorCharts) {{
          const chartMarket = chart.dataset.sectorMarket || '';
          const seriesNodes = Array.from(chart.querySelectorAll('.sector-series'));
          const matching = seriesNodes.filter(
            (el) => chartMarket === selMarket && el.dataset.sector === selName
          );
          if (matching.length > 0) {{
            chart.classList.remove('is-chart-dimmed');
            for (const el of seriesNodes) {{
              const isHit = matching.includes(el);
              el.classList.toggle('is-selected', isHit);
              el.classList.toggle('is-dimmed', !isHit);
              const pt = el.querySelector('.sector-point');
              if (pt) {{
                pt.setAttribute('r', isHit ? '8.5' : '5.5');
              }}
              if (isHit) {{
                bringSeriesToFront(el);
              }}
            }}
          }} else {{
            chart.classList.add('is-chart-dimmed');
          }}
          for (const rowEl of chart.querySelectorAll('.sector-table-row')) {{
            const hit = chartMarket === selMarket && rowEl.dataset.sector === selName;
            rowEl.classList.toggle('is-selected', hit);
            rowEl.setAttribute('aria-pressed', hit ? 'true' : 'false');
          }}
        }}
        const seriesEl = sectorSeriesByKey.get(sectorValue);
        const quadrant = seriesEl?.dataset.quadrant || '';
        const statusCls = ['LEADING', 'IMPROVING', 'WEAKENING', 'LAGGING'].includes(quadrant)
          ? `status-${{quadrant.toLowerCase()}}`
          : 'status-neutral';
        sectorStatusCard.classList.add(statusCls);
        const main = document.createElement('div');
        main.className = 'sector-status-main';
        const title = document.createElement('span');
        title.className = 'sector-status-title';
        title.textContent = selName;
        const marketSpan = document.createElement('span');
        marketSpan.className = 'sector-status-market';
        marketSpan.textContent = selMarket;
        main.append(title, marketSpan, createQuadrantBadge(quadrant));
        if (seriesEl) {{
          const metrics = document.createElement('span');
          metrics.className = 'sector-status-metrics';
          metrics.textContent = `RS-Ratio ${{seriesEl.dataset.rsRatio || '-'}} · RS-Momentum ${{seriesEl.dataset.rsMomentum || '-'}}`;
          main.append(metrics);
          if (seriesEl.dataset.move) {{
            const move = document.createElement('span');
            move.className = 'sector-status-move';
            move.textContent = seriesEl.dataset.move;
            main.append(move);
          }}
        }}
        const selectedOption = sectorFilter?.selectedOptions?.[0];
        const optionCount = Number(selectedOption?.dataset.stockCount || '0');
        const seriesCount = Number(seriesEl?.dataset.stockCount || '0');
        const totalStocks = { "optionCount" if timeframe == "D1" else "Math.max(optionCount, seriesCount, shownStockCount)" };
        const counts = document.createElement('span');
        counts.className = 'sector-status-counts';
        counts.textContent = `${{totalStocks}} ${{totalStocks === 1 ? 'stock' : 'stocks'}} in this sector · ${{shownStockCount}} shown`;
        main.append(counts);
        sectorStatusCard.append(main, renderSectorStatusClearButton());
        sectorStatusCard.hidden = false;
        return;
      }}
      if (kind === 'quadrant') {{
        const selQuadrant = selName.toUpperCase();
        let matchedSectorCount = 0;
        for (const chart of sectorCharts) {{
          const chartMarket = chart.dataset.sectorMarket || '';
          const seriesNodes = Array.from(chart.querySelectorAll('.sector-series'));
          if (chartMarket === selMarket) {{
            chart.classList.remove('is-chart-dimmed');
            for (const el of seriesNodes) {{
              const isHit = (el.dataset.quadrant || '').toUpperCase() === selQuadrant;
              if (isHit) {{
                matchedSectorCount += 1;
              }}
              el.classList.toggle('is-selected', isHit);
              el.classList.toggle('is-dimmed', !isHit);
              const pt = el.querySelector('.sector-point');
              if (pt) {{
                pt.setAttribute('r', isHit ? '8.5' : '5.5');
              }}
              if (isHit) {{
                bringSeriesToFront(el);
              }}
            }}
            for (const quadEl of chart.querySelectorAll('.rrg-quad-label')) {{
              quadEl.classList.toggle('is-active', (quadEl.dataset.quadrantLabel || '') === selQuadrant);
            }}
            for (const rowEl of chart.querySelectorAll('.sector-table-row')) {{
              const hit = rowEl.dataset.sectorQuadrant === sectorValue;
              rowEl.classList.toggle('is-selected', hit);
              rowEl.setAttribute('aria-pressed', hit ? 'true' : 'false');
            }}
          }} else {{
            chart.classList.add('is-chart-dimmed');
          }}
        }}
        const statusCls = ['LEADING', 'IMPROVING', 'WEAKENING', 'LAGGING'].includes(selQuadrant)
          ? `status-${{selQuadrant.toLowerCase()}}`
          : 'status-neutral';
        sectorStatusCard.classList.add(statusCls);
        const quadTitle = selQuadrant.charAt(0) + selQuadrant.slice(1).toLowerCase();
        const main = document.createElement('div');
        main.className = 'sector-status-main';
        const line = document.createElement('span');
        line.className = 'sector-status-title';
        line.textContent = `Quadrant: ${{quadTitle}} · ${{matchedSectorCount}} ${{matchedSectorCount === 1 ? 'sector' : 'sectors'}} · ${{shownStockCount}} ${{shownStockCount === 1 ? 'stock' : 'stocks'}} shown`;
        main.append(createQuadrantBadge(selQuadrant), line);
        sectorStatusCard.append(main, renderSectorStatusClearButton());
        sectorStatusCard.hidden = false;
      }}
    }}

    function showSectorTooltip(seriesEl, clientX, clientY) {{
      const wrap = seriesEl.closest('.sector-chart-wrap');
      const tooltip = wrap?.querySelector('.sector-tooltip');
      if (!wrap || !tooltip) {{
        return;
      }}
      const title = document.createElement('strong');
      title.textContent = seriesEl.dataset.sector || '';
      const quad = seriesEl.dataset.quadrant || '';
      const quadLine = document.createElement('span');
      quadLine.textContent = quad ? `Quadrant: ${{quad.charAt(0) + quad.slice(1).toLowerCase()}}` : 'Quadrant: -';
      const coordsLine = document.createElement('span');
      coordsLine.textContent = `RS-Ratio ${{seriesEl.dataset.rsRatio || '-'}} · RS-Momentum ${{seriesEl.dataset.rsMomentum || '-'}}`;
      const countVal = Number(seriesEl.dataset.stockCount || '0');
      const countLine = document.createElement('span');
      countLine.textContent = `${{countVal}} ${{countVal === 1 ? 'stock' : 'stocks'}}`;
      tooltip.replaceChildren(title, quadLine, coordsLine, countLine);
      tooltip.hidden = false;
      const wrapRect = wrap.getBoundingClientRect();
      let left = 12;
      let top = 12;
      if (typeof clientX === 'number' && typeof clientY === 'number' && (clientX || clientY)) {{
        left = clientX - wrapRect.left + 12;
        top = clientY - wrapRect.top - 12;
      }} else {{
        const elRect = seriesEl.getBoundingClientRect();
        left = elRect.left - wrapRect.left + elRect.width / 2 + 10;
        top = elRect.top - wrapRect.top - 10;
      }}
      const maxLeft = Math.max(8, wrap.clientWidth - tooltip.offsetWidth - 8);
      const maxTop = Math.max(8, wrap.clientHeight - tooltip.offsetHeight - 8);
      tooltip.style.left = `${{Math.max(8, Math.min(left, maxLeft))}}px`;
      tooltip.style.top = `${{Math.max(8, Math.min(top, maxTop))}}px`;
    }}

    function hideSectorTooltip(wrap) {{
      const tooltip = wrap?.querySelector('.sector-tooltip');
      if (tooltip) {{
        tooltip.hidden = true;
      }}
    }}

    for (const seriesEl of document.querySelectorAll('.sector-series')) {{
      seriesEl.addEventListener('mouseenter', (event) => showSectorTooltip(seriesEl, event.clientX, event.clientY));
      seriesEl.addEventListener('mousemove', (event) => showSectorTooltip(seriesEl, event.clientX, event.clientY));
      seriesEl.addEventListener('mouseleave', () => hideSectorTooltip(seriesEl.closest('.sector-chart-wrap')));
      seriesEl.addEventListener('focus', () => showSectorTooltip(seriesEl));
      seriesEl.addEventListener('blur', () => hideSectorTooltip(seriesEl.closest('.sector-chart-wrap')));
    }}
    document.addEventListener('click', (event) => {{
      if (!event.target.closest?.('.sector-rrg')) {{
        for (const wrap of document.querySelectorAll('.sector-chart-wrap')) {{
          hideSectorTooltip(wrap);
        }}
      }}
    }});

    const coverageRecords = cardPage ? filterable.filter(record => !record.isCard) : [];
    const pagination = cardPage ? createPagination(cardPage) : null;
    let searchTimer;
    search.addEventListener('input', () => {{
      pagination?.invalidate();
      clearTimeout(searchTimer);
      searchTimer = setTimeout(applyFilters, 80);
    }});
    timeframeFilter.addEventListener('change', applyFilters);
    marketFilter.addEventListener('change', () => {{
      clearRrgFocus(false);
      if (sectorFilter) {{
        sectorFilter.value = 'all';
      }}
      applyFilters();
    }});
    sectorFilter?.addEventListener('change', applyFilters);
    document.addEventListener('click', (event) => {{
      const badge = event.target.closest?.('.sector-badge[data-sector-action]');
      if (!badge || !sectorFilter) {{
        return;
      }}
      event.preventDefault();
      const action = badge.dataset.sectorAction;
      const previousMarket = marketFilter.value;
      marketFilter.value = action.split('|')[1];
      if (marketFilter.value !== previousMarket) {{
        clearRrgFocus(false);
      }}
      sectorFilter.value = action;
      applyFilters();
      sectorStatusCard?.scrollIntoView({{block: 'center', behavior: 'smooth'}});
    }});
    for (const control of sectorActions) {{
      const selectSector = (event) => {{
        if (!sectorFilter) {{
          return;
        }}
        const action = control.dataset.sectorAction || 'all';
        sectorFilter.value = sectorFilter.value === action ? 'all' : action;
        if (control.classList.contains('sector-series')) {{
          showSectorTooltip(control);
        }}
        applyFilters();
      }};
      control.addEventListener('click', selectSector);
      if (control.matches('svg *, .sector-table-row')) {{
        control.addEventListener('keydown', (event) => {{
          if (event.key === 'Enter' || event.key === ' ') {{
            event.preventDefault();
            selectSector();
          }}
        }});
      }}
    }}
    brokerFilter.addEventListener('change', applyFilters);
    statusFilter.addEventListener('change', applyFilters);
    techniqueFilter.addEventListener('change', applyFilters);
    setupFilter.addEventListener('change', applyFilters);
    directionFilter.addEventListener('change', applyFilters);
    changeFilter.addEventListener('change', applyFilters);
    scoreFilter.addEventListener('change', applyFilters);
    dedupFilter.addEventListener('change', applyFilters);
    applyFilters();
  </script>
</body>
</html>
"""
    output_file.write_text(html, encoding="utf-8")
    if pages:
        output_file.with_name(f"{output_file.stem}.offline.html").unlink(missing_ok=True)
    return output_file


def result_payload(candidates: list[dict], rejected: list[dict], config: dict) -> dict:
    scanned = candidates + rejected
    data_as_of_by_market, data_warnings_by_market = _annotate_data_freshness(scanned)
    near_matches = _near_matches(rejected)
    review_setups = _review_setups(rejected)
    scanned_by_market = _scanned_symbols_by_market(scanned)
    trigger_warnings = _trigger_warnings(candidates + near_matches + review_setups)
    data_timestamps = list(data_as_of_by_market.values())
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "data_as_of": max(data_timestamps) if data_timestamps else None,
        "data_as_of_by_market": data_as_of_by_market,
        "data_warnings_by_market": data_warnings_by_market,
        "timeframe": config.get("timeframe", "D1"),
        "scanned_symbols": sum(len(symbols) for symbols in scanned_by_market.values()),
        "evaluation_count": len(scanned),
        "qualified_count": len(candidates),
        "candidates": candidates,
        "near_matches": near_matches,
        "review_setups": review_setups,
        "trigger_warnings": trigger_warnings,
        "scanned_symbols_by_market": scanned_by_market,
        "data_errors_by_market": _data_errors_by_market(rejected),
        "rejected": rejected,
        "config": config,
    }


def _annotate_data_freshness(scanned: list[dict]) -> tuple[dict[str, str], dict[str, list[dict]]]:
    latest_by_market: dict[str, str] = {}
    for item in scanned:
        market = str(item.get("market") or "").strip()
        data_as_of = str(item.get("data_as_of") or "").strip()
        item.pop("data_warning", None)
        if market and data_as_of:
            latest_by_market[market] = max(latest_by_market.get(market, data_as_of), data_as_of)

    warnings_by_market: dict[str, list[dict]] = {market: [] for market in sorted(latest_by_market)}
    warned_symbols: set[tuple[str, str]] = set()
    for item in scanned:
        market = str(item.get("market") or "").strip()
        symbol = str(item.get("symbol") or "").strip()
        data_as_of = str(item.get("data_as_of") or "").strip()
        market_data_as_of = latest_by_market.get(market, "")
        if not data_as_of or not market_data_as_of or data_as_of >= market_data_as_of:
            continue
        warning = {
            "status": "stale",
            "data_as_of": data_as_of,
            "market_data_as_of": market_data_as_of,
            "message": f"{symbol} data ends at {data_as_of}; {market} peers reach {market_data_as_of}.",
        }
        item["data_warning"] = warning
        key = (market, symbol)
        if key not in warned_symbols:
            warnings_by_market[market].append({"symbol": symbol, **warning})
            warned_symbols.add(key)

    return dict(sorted(latest_by_market.items())), warnings_by_market


def _combined_rrg_reference(payloads: list[dict]) -> dict | None:
    references = [payload.get("rrg_reference") for payload in payloads]
    references = [reference for reference in references if isinstance(reference, dict)]
    if not references:
        return None

    representatives: dict[tuple[str, str], dict] = {}
    errors: list[str] = []
    for reference in references:
        for error in reference.get("errors") or []:
            error_text = str(error)
            if error_text not in errors:
                errors.append(error_text)
        for row in reference.get("market_representatives") or []:
            if not isinstance(row, dict):
                continue
            key = (str(row.get("market") or ""), str(row.get("symbol") or ""))
            if not all(key):
                continue
            current = representatives.get(key)
            if current is None or (
                _usable_market_rrg_representative(row)
                and not _usable_market_rrg_representative(current)
            ):
                representatives[key] = row

    combined = dict(references[0])
    combined["enabled"] = any(bool(reference.get("enabled")) for reference in references)
    combined["status"] = "attached" if any(
        reference.get("status") == "attached" for reference in references
    ) else str(references[0].get("status") or "unavailable")
    combined["attached_count"] = sum(int(reference.get("attached_count") or 0) for reference in references)
    combined["errors"] = errors
    combined["market_representatives"] = [representatives[key] for key in sorted(representatives)]
    us_references = [reference for reference in references if "us_live_count" in reference]
    if us_references:
        combined["us_live_count"] = sum(reference["us_live_count"] for reference in us_references)
        combined["us_relay_count"] = sum(reference["us_relay_count"] for reference in us_references)
        combined["us_missing_symbols"] = sorted({
            symbol for reference in us_references for symbol in reference["us_missing_symbols"]
        })
    return combined


def _usable_market_rrg_representative(row: dict) -> bool:
    intent = ((row.get("rrg") or {}).get("stock_intent") or {})
    return str(intent.get("quadrant") or "").upper() in {
        "LEADING",
        "IMPROVING",
        "WEAKENING",
        "LAGGING",
    }


def _combined_payload(payloads: list[dict], source_paths: list[str | Path]) -> dict:
    candidates: list[dict] = []
    rejected: list[dict] = []
    dropped: list[dict] = []
    explicit_near_matches: list[dict] = []
    explicit_review_setups: list[dict] = []
    for payload in payloads:
        candidates.extend(payload.get("candidates", []))
        rejected.extend(payload.get("rejected", []))
        dropped.extend(payload.get("watchlist_dropped", []))
        explicit_near_matches.extend(payload.get("near_matches", []))
        explicit_review_setups.extend(payload.get("review_setups", []))

    timeframes = sorted(
        {
            str(item.get("timeframe", payload.get("timeframe", payload.get("config", {}).get("timeframe", "D1"))))
            for payload in payloads
            for item in payload.get("candidates", []) + payload.get("rejected", [])
        }
    )
    config = {
        "timeframe": "Mixed" if len(timeframes) > 1 else (timeframes[0] if timeframes else "D1"),
        "technique": "combined",
        "setup": "all",
        "report_sources": [str(path) for path in source_paths],
        "source_count": len(source_paths),
    }
    payload = result_payload(candidates, rejected, config)
    payload["near_matches"] = _combined_near_matches(explicit_near_matches, rejected)
    payload["review_setups"] = _combined_review_setups(explicit_review_setups, rejected)
    _attach_lower_timeframe_reviews(payload)
    payload["trigger_warnings"] = _trigger_warnings(candidates + payload["near_matches"] + payload["review_setups"])
    payload["watchlist_dropped"] = dropped
    payload["watchlist_changes"] = _watchlist_change_summary(candidates, dropped)
    catalogues = [item["exness_stocks"] for item in payloads if "exness_stocks" in item]
    if catalogues:
        payload["exness_stocks"] = {
            **catalogues[0],
            "skipped_missing_data": sorted({symbol for catalogue in catalogues for symbol in catalogue["skipped_missing_data"]}),
        }
    rrg_reference = _combined_rrg_reference(payloads)
    if rrg_reference is not None:
        payload["rrg_reference"] = rrg_reference
    return payload


def _combined_near_matches(explicit_rows: list[dict], rejected: list[dict]) -> list[dict]:
    rows = [dict(row) for row in explicit_rows] or _near_matches(rejected, limit=50)
    rows.sort(key=lambda item: _numeric(item.get("near_match_score")) or 0.0, reverse=True)
    return rows[:50]


def _combined_review_setups(explicit_rows: list[dict], rejected: list[dict]) -> list[dict]:
    rows = [dict(row) for row in explicit_rows] or _review_setups(rejected)
    rows.sort(
        key=lambda item: (
            _numeric(item.get("review_score")) or 0.0,
            _score_value(item) or 0.0,
            str(item.get("market", "")),
            str(item.get("symbol", "")),
            str(item.get("setup", "")),
        ),
        reverse=True,
    )
    return rows[:REVIEW_SETUP_LIMIT]


def _payload_asset_paths(value: object):
    if isinstance(value, dict):
        for key in ("chart_path", "rrg_chart_path"):
            path_value = value.get(key)
            if path_value:
                yield value, key, path_value
        for child in value.values():
            yield from _payload_asset_paths(child)
    elif isinstance(value, list):
        for item in value:
            yield from _payload_asset_paths(item)


def _combined_asset_destination(source: Path, output_dir: Path) -> Path:
    try:
        source.resolve().relative_to(output_dir.resolve())
        return source
    except ValueError:
        pass
    parts = source.parts
    for marker in ("d1-shards", "h4-shards"):
        if marker not in parts:
            continue
        index = parts.index(marker)
        relative = Path(*parts[index + 1 :])
        return output_dir / "assets" / relative
    return output_dir / "assets" / source.name


def _attach_lower_timeframe_reviews(payload: dict) -> None:
    candidates = payload.get("candidates", [])
    near_matches = payload.get("near_matches", [])
    review_setups = payload.get("review_setups", [])
    reviewable_rows = candidates + near_matches + review_setups
    lower_rows = [
        item
        for item in reviewable_rows
        if str(item.get("timeframe", "")).upper() == "H4"
        and item.get("chart_path")
    ]
    if not lower_rows:
        return

    for item in reviewable_rows:
        if str(item.get("timeframe", "")).upper() != "D1":
            continue
        reviews = _best_lower_timeframe_reviews(item, lower_rows)
        if not reviews:
            continue
        item["lower_timeframe_reviews"] = reviews

        evidence = item.get("evidence", {})
        status = str(evidence.get("status", "")).upper()
        if status not in {"WAITING", "NEAR_PIVOT", "READY_NEAR_PIVOT", "FORMING"}:
            continue
        distance = _numeric(evidence.get("distance_to_pivot_pct"))
        if distance is None or abs(distance) > TRIGGER_WARNING_DISTANCE_PCT:
            continue
        confirmation = next((review for review in reviews if review.get("volume_confirmed")), None)
        if confirmation is not None:
            item["lower_timeframe_confirmation"] = confirmation


def _best_lower_timeframe_reviews(item: dict, lower_rows: list[dict], limit: int = 3) -> list[dict]:
    direction = _direction_from_evidence(item.get("evidence", {}))
    matches = []
    for candidate in lower_rows:
        if str(candidate.get("symbol")) != str(item.get("symbol")):
            continue
        candidate_direction = _direction_from_evidence(candidate.get("evidence", {}))
        if direction and candidate_direction and candidate_direction != direction:
            continue
        if not _lower_timeframe_is_same_price_area(item, candidate):
            continue
        matches.append(candidate)
    if not matches:
        return []

    def rank(candidate: dict) -> tuple[int, int, int, float]:
        evidence = candidate.get("evidence", {})
        exact_setup = (
            str(candidate.get("technique")) == str(item.get("technique"))
            and str(candidate.get("setup")) == str(item.get("setup"))
        )
        volume_confirmed = _prefixed_evidence_line(evidence.get("reasons", []), "Trigger volume confirmed:") is not None
        triggered = str(evidence.get("status", "")).upper() == "TRIGGERED"
        return (1 if exact_setup else 0, 1 if volume_confirmed else 0, 1 if triggered else 0, _score_value(candidate) or 0.0)

    ranked = sorted(matches, key=rank, reverse=True)
    return [_lower_timeframe_review_payload(item) for item in ranked[:limit]]


def _lower_timeframe_is_same_price_area(higher_item: dict, lower_item: dict) -> bool:
    higher_evidence = higher_item.get("evidence", {})
    lower_evidence = lower_item.get("evidence", {})
    anchors = [
        _numeric(higher_evidence.get("pivot")),
        _numeric(higher_evidence.get("current_close")),
    ]
    lower_values = [
        _numeric(lower_evidence.get("pivot")),
        _numeric(lower_evidence.get("current_close")),
    ]
    anchors = [value for value in anchors if value and value > 0]
    lower_values = [value for value in lower_values if value and value > 0]
    if not anchors or not lower_values:
        return False
    for anchor in anchors:
        for value in lower_values:
            if abs(value - anchor) / anchor * 100 <= TRIGGER_WARNING_DISTANCE_PCT:
                return True
    return False


def _lower_timeframe_review_payload(item: dict) -> dict:
    evidence = item.get("evidence", {})
    volume_confirmed = _prefixed_evidence_line(evidence.get("reasons", []), "Trigger volume confirmed:")
    volume_not_confirmed = _prefixed_evidence_line(evidence.get("reasons", []), "Trigger volume not confirmed:")
    pre_trigger_building = _prefixed_evidence_line(evidence.get("reasons", []), "Pre-trigger volume building:")
    pre_trigger_watch = _prefixed_evidence_line(evidence.get("reasons", []), "Pre-trigger volume watch:")
    volume_detail = volume_confirmed or volume_not_confirmed or pre_trigger_building or pre_trigger_watch
    if volume_confirmed:
        volume_label = "Trigger volume confirmed"
    elif volume_not_confirmed:
        volume_label = "Trigger volume not confirmed"
    elif pre_trigger_building:
        volume_label = "Pre-trigger volume building"
    elif pre_trigger_watch:
        volume_label = "Pre-trigger volume watch"
    else:
        volume_label = "Volume not available"
    return {
        "timeframe": str(item.get("timeframe", "")),
        "technique": str(item.get("technique", "")),
        "setup": str(item.get("setup", "")),
        "status": str(evidence.get("status", "")),
        "score": evidence.get("score"),
        "trigger_level": evidence.get("pivot"),
        "current_price": evidence.get("current_close"),
        "distance_to_pivot_pct": evidence.get("distance_to_pivot_pct"),
        "chart_path": item.get("chart_path"),
        "volume_label": volume_label,
        "volume_detail": volume_detail,
        "volume_confirmed": volume_confirmed is not None,
        "note": (
            f"{item.get('timeframe')} {item.get('technique')} / {item.get('setup')} is triggered and latest candle "
            f"has confirmed volume: {volume_confirmed}"
            if volume_confirmed
            else ""
        ),
    }


def _mark_first_run(payload: dict) -> None:
    counts: dict[str, int] = defaultdict(int)
    for candidate in payload.get("candidates", []):
        candidate["watchlist_change"] = "FIRST_RUN"
        counts["FIRST_RUN"] += 1
    payload["watchlist_dropped"] = []
    payload["watchlist_changes"] = {
        "previous_results": None,
        "previous_available": False,
        "counts": dict(sorted(counts.items())),
    }


def _watchlist_change_summary(candidates: list[dict], dropped: list[dict]) -> dict:
    counts: dict[str, int] = defaultdict(int)
    previous_available = False
    for candidate in candidates:
        change = str(candidate.get("watchlist_change") or "UNKNOWN")
        counts[change] += 1
        if change != "FIRST_RUN":
            previous_available = True
    if dropped:
        previous_available = True
        counts["DROPPED"] += len(dropped)
    return {
        "previous_results": "combined source reports",
        "previous_available": previous_available,
        "counts": dict(sorted(counts.items())),
    }


def _watchlist_key(item: dict) -> tuple[str, ...]:
    evidence = item.get("evidence", {})
    return (
        str(item.get("timeframe", "")),
        str(item.get("market", "")),
        str(item.get("symbol", "")),
        str(item.get("technique", "")),
        str(item.get("setup", "")),
        _direction_from_evidence(evidence),
    )


def _candidate_change(candidate: dict, previous: dict | None) -> str:
    if previous is None:
        return "NEW"
    current_status = str(candidate.get("evidence", {}).get("status", "")).upper()
    previous_status = str(previous.get("evidence", {}).get("status", "")).upper()
    if current_status == "TRIGGERED" and previous_status != "TRIGGERED":
        return "TRIGGERED"

    current_score = _score_value(candidate)
    previous_score = _score_value(previous)
    if current_score is not None and previous_score is not None:
        delta = current_score - previous_score
        if delta >= 5:
            return "IMPROVED"
        if delta <= -5:
            return "WEAKER"
    if current_status != previous_status:
        return "STATUS_CHANGED"
    return "UNCHANGED"


def _score_value(item: dict) -> float | None:
    score = item.get("evidence", {}).get("score")
    if isinstance(score, int | float):
        return float(score)
    return None


def _numeric(value: object) -> float | None:
    if isinstance(value, int | float):
        return float(value)
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return None


def _dropped_watchlist_item(previous: dict) -> dict:
    evidence = previous.get("evidence", {})
    return {
        "symbol": previous.get("symbol", ""),
        "market": previous.get("market", ""),
        "tradingview_symbol": previous.get("tradingview_symbol", ""),
        "timeframe": previous.get("timeframe", ""),
        "technique": previous.get("technique", ""),
        "setup": previous.get("setup", ""),
        "direction": _direction_from_evidence(evidence),
        "previous_score": evidence.get("score"),
        "previous_status": evidence.get("status"),
        "watchlist_change": "DROPPED",
        **{key: previous[key] for key in ("sector", "sector_index_sector") if previous.get(key)},
    }


def _average_candidate_score(candidates: list[dict]) -> str:
    scores = [
        item.get("evidence", {}).get("score")
        for item in candidates
        if isinstance(item.get("evidence", {}).get("score"), int | float)
    ]
    if not scores:
        return "n/a"
    return f"{sum(scores) / len(scores):.0f}"


def _setup_nav_items(candidates: list[dict]) -> str:
    counts: dict[str, int] = defaultdict(int)
    for item in candidates:
        counts[_display_setup(item)] += 1
    return "".join(
        f'<div class="nav-pill"><span>{escape(setup)}</span><span class="count">{counts.get(setup, 0)}</span></div>'
        for setup in _all_setup_labels()
    )


def _market_nav_items(scanned_by_market: dict[str, list[str]]) -> str:
    return "".join(
        f'<div class="nav-pill"><span>{escape(market)}</span><span class="count">{len(symbols)}</span></div>'
        for market, symbols in sorted(scanned_by_market.items())
    )


def _setup_distribution_panel(candidates: list[dict]) -> str:
    counts: dict[str, int] = defaultdict(int)
    for item in candidates:
        counts[_display_setup(item)] += 1
    maximum = max(counts.values() or [1])
    return "".join(
        f"""<div class="dist-row"><div>{escape(setup)}<div class="bar"><span style="width: {max(3, counts.get(setup, 0) / maximum * 100):.0f}%"></span></div></div><strong>{counts.get(setup, 0)}</strong></div>"""
        for setup in _all_setup_labels()
    )


def _market_distribution_panel(scanned_by_market: dict[str, list[str]], data_errors_by_market: dict[str, int]) -> str:
    if not scanned_by_market:
        return '<div class="dist-row"><span>No symbols</span><strong>0</strong></div>'
    return "".join(
        f"""<div class="dist-row"><span>{escape(market)}</span><strong>{len(symbols)} scanned{_data_error_suffix(data_errors_by_market.get(market, 0))}</strong></div>"""
        for market, symbols in sorted(scanned_by_market.items())
    )


def _data_error_suffix(count: int) -> str:
    return "" if count <= 0 else f" / {count} errors"


def _exness_supported_count(rows: list[dict]) -> int:
    return sum(1 for row in rows if _is_row_exness_supported(row))


def _is_row_exness_supported(row: dict) -> bool:
    market = str(row.get("market", ""))
    if market not in {"Commodity", "Forex", "Index", "US stock"}:
        return False
    if market == "US stock" and "exness_supported" in row:
        return row["exness_supported"]
    return is_exness_supported_symbol(str(row.get("symbol", "")), market, EXNESS_US_STOCKS)


def _all_setup_labels() -> tuple[str, ...]:
    return (
        "Original VCP",
        "VCP 1C",
        "VCP 2C",
        "VCP 3C",
        "NH VCP",
        "ARB",
        "DD",
        "SB",
        "BB",
        "RB",
        "IRB",
        "Compression",
        "FB",
    )


def _chart_img(src: str, alt: str) -> str:
    alt_text = escape(alt)
    return (
        f'<img class="lazy-chart" data-src="{src}" alt="{alt_text}" loading="lazy" decoding="async" width="1920" height="1080">'
        f'<noscript><img src="{src}" alt="{alt_text}"></noscript>'
    )


def _chart_frame_html(item: dict, report_dir: Path, alt: str, label: str) -> str:
    chart_path = item.get("chart_path") or ""
    rrg = item.get("rrg") or {}
    rrg_chart = rrg.get("rrg_chart_path")
    if not chart_path and not rrg_chart:
        return ""
    chart_src = chart_preview_src = ""
    if chart_path:
        chart_src, chart_preview_src = _chart_sources(str(chart_path), report_dir)
    if not rrg_chart:
        return f'<div class="chart-frame"><a class="chart-tile" href="{chart_src}">{_chart_img(chart_preview_src, alt)}</a></div>'

    rrg_src, rrg_preview_src = _chart_sources(str(rrg_chart), report_dir)
    confidence = rrg.get("confidence") or {}
    confidence_label = str(confidence.get("label") or "RRG Reference")
    if not chart_path:
        return f"""<div class="chart-frame">
      <a class="chart-tile" href="{rrg_src}"><strong>RRG Confidence</strong>{_chart_img(rrg_preview_src, f'{item.get("symbol", "")} RRG confidence chart')}</a>
      <div class="rrg-reference" style="margin:0 10px 10px;">
        <div class="reasons">{escape(confidence_label)}</div>
        <div class="meta">{escape(_rrg_reference_meta(rrg))}</div>
      </div>
    </div>"""
    return f"""<div class="chart-frame">
      <div class="chart-pair">
        <a class="chart-tile" href="{chart_src}"><strong>{escape(label)}</strong>{_chart_img(chart_preview_src, alt)}</a>
        <a class="chart-tile" href="{rrg_src}"><strong>RRG Confidence</strong>{_chart_img(rrg_preview_src, f'{item.get("symbol", "")} RRG confidence chart')}</a>
      </div>
      <div class="rrg-reference" style="margin:0 10px 10px;">
        <div class="reasons">{escape(confidence_label)}</div>
        <div class="meta">{escape(_rrg_reference_meta(rrg))}</div>
      </div>
    </div>"""


def _rrg_reference_panel(item: dict) -> str:
    rrg = item.get("rrg") or {}
    if not rrg:
        return ""
    confidence = rrg.get("confidence") or {}
    intent = rrg.get("stock_intent") or {}
    benchmark = str(rrg.get("benchmark") or "-")
    if item.get("market") in BENCHMARKS and item.get("timeframe", "D1") == "D1" and rrg.get("sector"):
        benchmark = f'{rrg["sector"]} vs {benchmark}'
    return f"""
      <div class="rrg-reference">
        <div class="reasons">RRG Confidence: {escape(str(confidence.get("label") or "RRG Reference"))}</div>
        <div class="metrics">
          <div class="metric"><span>Benchmark</span><strong>{escape(benchmark)}</strong></div>
          <div class="metric"><span>Quadrant</span><strong>{escape(str(intent.get("quadrant") or "-"))}</strong></div>
          <div class="metric"><span>Head dx</span><strong>{escape(_fmt(intent.get("dx1")))}</strong></div>
          <div class="metric"><span>Head dy</span><strong>{escape(_fmt(intent.get("dy1")))}</strong></div>
        </div>
        <div class="meta">{escape(str(confidence.get("note") or "RRG is shown as reference only and does not block the pattern."))}</div>
      </div>"""


def _rrg_reference_meta(rrg: dict) -> str:
    confidence = rrg.get("confidence") or {}
    intent = rrg.get("stock_intent") or {}
    sector = str(rrg.get("sector") or "").strip()
    benchmark = str(rrg.get("benchmark") or "").strip()
    relation = f"{sector} vs {benchmark}" if sector and benchmark else (benchmark or sector or "RRG")
    quadrant = str(intent.get("quadrant") or "-")
    dx = _fmt(intent.get("dx1"))
    dy = _fmt(intent.get("dy1"))
    note = str(confidence.get("note") or "Reference only.")
    return f"{relation} · {quadrant} · head dx {dx} · head dy {dy}. {note}"


def _data_as_of_text(item: dict) -> str:
    value = str(item.get("data_as_of") or "").strip()
    text = f" · Data as of {escape(value)}" if value else ""
    warning = item.get("data_warning") or {}
    message = str(warning.get("message") or "").strip()
    return f"{text} · Data warning: {escape(message)}" if message else text


def _market_data_tags(payload: dict) -> str:
    latest = payload.get("data_as_of_by_market") or {}
    warnings = payload.get("data_warnings_by_market") or {}
    tags = []
    for market, data_as_of in sorted(latest.items()):
        warning_count = len(warnings.get(market) or [])
        suffix = f" · {warning_count} stale" if warning_count else ""
        tags.append(f'<span class="tag">{escape(str(market))}: {escape(str(data_as_of))}{suffix}</span>')
    return "".join(tags)


def _stock_sector(row: dict) -> str:
    market = row.get("market")
    if market not in BENCHMARKS:
        return ""
    sector = row.get("sector") or (row.get("rrg") or {}).get("sector")
    return str(sector) if sector and sector != market else UNCLASSIFIED


def _sector_attribute(row: dict) -> str:
    sector = _stock_sector(row)
    return f' data-sector="{escape(sector)}"' if sector else ""


def _sector_text(row: dict, sector_quadrants: dict | None = None) -> str:
    sector = _stock_sector(row) if sector_quadrants is None else ""
    return f" · {escape(sector)}" if sector else ""


def _sector_search_text(row: dict, sector_quadrants: dict | None) -> str:
    sector = _stock_sector(row) if sector_quadrants is not None else ""
    return f" {escape(sector)}" if sector else ""


def _sector_badge(row: dict, sector_quadrants: dict | None) -> str:
    sector = _stock_sector(row)
    if not sector or sector_quadrants is None:
        return ""
    market = row["market"]
    quadrant = sector_quadrants.get((market, sector))
    quadrant_html = (
        f' · <span class="sector-quadrant-badge quadrant-{quadrant.lower()}">{quadrant.title()}</span>'
        if quadrant else ""
    )
    return (
        f' <button type="button" class="badge sector-badge" '
        f'data-sector-action="sector|{escape(market)}|{escape(sector)}" '
        f'aria-label="Show {escape(sector)} in {escape(market)}">{escape(sector)}{quadrant_html}</button>'
    )


def _candidate_card(candidate: dict, report_dir: Path, sector_quadrants: dict | None = None) -> str:
    evidence = candidate["evidence"]
    tv_symbol = candidate["tradingview_symbol"]
    chart_html = _chart_frame_html(candidate, report_dir, f'{candidate["symbol"]} proof chart', "Current Setup Pattern")
    reasons = "".join(f"<li>{escape(reason)}</li>" for reason in _clean_evidence_lines(evidence.get("reasons", []))[:8])
    tv_url = f"https://www.tradingview.com/chart/?symbol={quote(tv_symbol)}"
    pivot = _fmt(evidence.get("pivot"))
    close = _fmt(evidence.get("current_close"))
    distance = _fmt(evidence.get("distance_to_pivot_pct"), suffix="%")
    volume_ratio = _fmt(evidence.get("volume_dry_up_ratio"))
    lower_timeframe_confirmation = _lower_timeframe_confirmation_html(candidate, report_dir)
    direction_authority = _direction_authority_html(candidate)
    rrg_reference = _rrg_reference_panel(candidate)
    technique = candidate.get("technique", "vcp")
    setup = candidate.get("setup", "all")
    timeframe = str(candidate.get("timeframe", "D1"))
    status = str(evidence.get("status", "qualified"))
    direction = _direction_from_evidence(evidence)
    ema_side = _ema_side(candidate)
    direction_badge = f'<span class="badge {escape(direction)}">{escape(direction.title())}</span>' if direction else ""
    status_class = "triggered" if status.upper() == "TRIGGERED" else "waiting"
    display_setup = _display_setup(candidate)
    change = str(candidate.get("watchlist_change", "FIRST_RUN"))
    change_badge = _change_badge(change)
    previous_score = candidate.get("previous_score")
    previous_status = candidate.get("previous_status")
    previous_text = ""
    if previous_score is not None or previous_status is not None:
        previous_text = f' · Previous: {escape(_fmt(previous_score))} / {escape(str(previous_status or "n/a"))}'

    exness_supported = _is_row_exness_supported(candidate)

    return f"""<article class="result-card" data-filterable="true" data-status="qualified" data-symbol="{escape(candidate["symbol"])}" data-timeframe="{escape(timeframe)}" data-market="{escape(candidate["market"])}"{_sector_attribute(candidate)} data-technique="{escape(technique)}" data-setup="{escape(setup)}" data-direction="{escape(direction)}" data-ema-side="{escape(ema_side)}" data-change="{escape(change)}" data-score="{escape(str(evidence.get("score", 0)))}" data-exness="{str(exness_supported).lower()}" data-symbols="{escape(candidate["symbol"] + " " + candidate["tradingview_symbol"] + " " + candidate["market"] + " " + timeframe + " " + technique + " " + setup + " " + display_setup + " " + direction + " " + change + " " + ("exness" if exness_supported else ""))}{_sector_search_text(candidate, sector_quadrants)}">
  <div class="card-head">
    <div>
      <div class="symbol">{escape(candidate["symbol"])}{_sector_badge(candidate, sector_quadrants)} <span class="badge">{escape(display_setup)}</span>{direction_badge}<span class="badge {status_class}">{escape(status)}</span>{change_badge}{_exness_badge(exness_supported)}</div>
      <div class="meta">{escape(candidate["market"])}{_sector_text(candidate, sector_quadrants)} · {escape(timeframe)} · {escape(technique)} / {escape(setup)}{_data_as_of_text(candidate)}{previous_text} · <a href="{tv_url}" target="_blank" rel="noreferrer">{escape(tv_symbol)}</a></div>
    </div>
    <div class="score">{escape(str(evidence.get("score", 0)))}</div>
  </div>
  <div class="card-content">
    {chart_html}
    <div class="body">
      <div class="metrics">
        <div class="metric"><span>Trigger / pivot</span><strong>{pivot}</strong></div>
        <div class="metric"><span>Current</span><strong>{close}</strong></div>
        <div class="metric"><span>Distance</span><strong>{distance}</strong></div>
        <div class="metric"><span>Volume ratio</span><strong>{volume_ratio}</strong></div>
      </div>
      {rrg_reference}
      {direction_authority}
      <div class="reasons">Candidate evidence:</div>
      <ul>{reasons}</ul>
      {lower_timeframe_confirmation}
    </div>
  </div>
</article>"""


def _lower_timeframe_confirmation_html(item: dict, report_dir: Path) -> str:
    reviews = item.get("lower_timeframe_reviews") or []
    confirmation = item.get("lower_timeframe_confirmation")
    if not reviews and not confirmation:
        return ""

    if not reviews and confirmation:
        reviews = [confirmation]
    summary = "Review lower timeframe"
    if confirmation:
        summary = f"Review lower timeframe: {escape(str(confirmation.get('timeframe') or 'lower TF'))} volume confirmed"

    cards = []
    for review in reviews:
        timeframe = str(review.get("timeframe") or "Lower TF")
        technique = str(review.get("technique") or "")
        setup = str(review.get("setup") or "")
        status = str(review.get("status") or "n/a")
        score = _fmt(review.get("score"))
        trigger = _fmt(review.get("trigger_level"))
        current = _fmt(review.get("current_price"))
        distance = _fmt(review.get("distance_to_pivot_pct"), suffix="%")
        volume_label = str(review.get("volume_label") or "Volume")
        volume_detail = str(review.get("volume_detail") or "Review volume on the lower timeframe chart.")
        chart_path = str(review.get("chart_path") or "")
        chart_html = ""
        if chart_path:
            chart_src, chart_preview_src = _chart_sources(chart_path, report_dir)
            chart_html = f'<a class="chart-tile" href="{chart_src}">{_chart_img(chart_preview_src, f"{timeframe} lower timeframe review chart")}</a>'
        cards.append(
            f"""<div class="lower-tf-card">
        <div class="lower-tf-head">
          <span><strong>{escape(timeframe)}</strong> · {escape(technique)} / {escape(setup)} · {escape(status)}</span>
          <span>score {escape(score)} · trigger {escape(trigger)} · current {escape(current)} · distance {escape(distance)}</span>
        </div>
        <div class="lower-tf-note"><strong>{escape(volume_label)}:</strong> {escape(volume_detail)}</div>
        {chart_html}
      </div>"""
        )
    cards_html = "\n".join(cards)
    return f"""
    <details class="lower-tf-review">
      <summary>{summary}</summary>
      <div class="lower-tf-body">
        <div class="lower-tf-note">Use this lower-timeframe chart for manual review only. Ignore the candidate if the lower timeframe is not compressed enough, has too much empty space, or does not agree with the higher-timeframe setup.</div>
        {cards_html}
      </div>
    </details>"""


def _direction_authority_html(item: dict) -> str:
    authority = item.get("direction_authority") or {}
    if not authority:
        return ""
    decision = str(authority.get("decision_label") or authority.get("decision") or "Watch only")
    bias = str(authority.get("bias") or "n/a")
    phase = str(authority.get("phase") or "n/a")
    confidence = _fmt(authority.get("confidence"))
    trend = _fmt(authority.get("trend_score"))
    momentum = _fmt(authority.get("momentum_score"))
    trade_filter = str(authority.get("trade_filter") or "")
    reasons = authority.get("reasons") or []
    reason_text = " · ".join(str(reason) for reason in reasons[:2])
    return f"""
      <div class="direction-authority">
        <div class="reasons">Direction authority:</div>
        <div class="metrics">
          <div class="metric"><span>Decision</span><strong>{escape(decision)}</strong></div>
          <div class="metric"><span>Phase</span><strong>{escape(phase)}</strong></div>
          <div class="metric"><span>Bias</span><strong>{escape(bias)}</strong></div>
          <div class="metric"><span>Confidence</span><strong>{escape(confidence)}</strong></div>
          <div class="metric"><span>Trend</span><strong>{escape(trend)}</strong></div>
          <div class="metric"><span>Momentum</span><strong>{escape(momentum)}</strong></div>
        </div>
        <ul><li>{escape(trade_filter)}</li>{f"<li>{escape(reason_text)}</li>" if reason_text else ""}</ul>
      </div>"""


def _near_match_card(candidate: dict, report_dir: Path, sector_quadrants: dict | None = None) -> str:
    evidence = candidate["evidence"]
    tv_symbol = candidate["tradingview_symbol"]
    tv_url = f"https://www.tradingview.com/chart/?symbol={quote(tv_symbol)}"
    chart_html = _chart_frame_html(candidate, report_dir, f'{candidate["symbol"]} near-match VCP chart', "Near-Match Pattern")
    content_class = "card-content" if chart_html else "card-content no-chart"
    reasons = "".join(f"<li>{escape(reason)}</li>" for reason in _clean_evidence_lines(evidence.get("reasons", []))[:8])
    failures = "".join(f"<li>{escape(failure)}</li>" for failure in evidence.get("failures", [])[:4])
    distance = _fmt(evidence.get("distance_to_pivot_pct"), suffix="%")
    score = _fmt(candidate.get("near_match_score"))
    technique = candidate.get("technique", "vcp")
    setup = candidate.get("setup", "all")
    timeframe = str(candidate.get("timeframe", "D1"))
    direction = _direction_from_evidence(evidence)
    ema_side = _ema_side(candidate)
    display_setup = _display_setup(candidate)
    change = str(candidate.get("watchlist_change", ""))
    lower_timeframe_confirmation = _lower_timeframe_confirmation_html(candidate, report_dir)
    direction_authority = _direction_authority_html(candidate)
    rrg_reference = _rrg_reference_panel(candidate)

    exness_supported = _is_row_exness_supported(candidate)

    return f"""<article class="near result-card" data-filterable="true" data-status="near" data-symbol="{escape(candidate["symbol"])}" data-timeframe="{escape(timeframe)}" data-market="{escape(candidate["market"])}"{_sector_attribute(candidate)} data-technique="{escape(technique)}" data-setup="{escape(setup)}" data-direction="{escape(direction)}" data-ema-side="{escape(ema_side)}" data-change="{escape(change)}" data-score="{escape(str(evidence.get("score", 0)))}" data-exness="{str(exness_supported).lower()}" data-symbols="{escape(candidate["symbol"] + " " + candidate["tradingview_symbol"] + " " + candidate["market"] + " " + timeframe + " " + technique + " " + setup + " " + display_setup + " " + direction + " " + change + " " + ("exness" if exness_supported else ""))}{_sector_search_text(candidate, sector_quadrants)}">
  <div class="card-head">
    <div>
      <div class="symbol">{escape(candidate["symbol"])}{_sector_badge(candidate, sector_quadrants)} <span class="badge near-badge">Near</span><span class="badge">{escape(display_setup)}</span>{_exness_badge(exness_supported)}</div>
      <div class="meta">{escape(candidate["market"])}{_sector_text(candidate, sector_quadrants)} · {escape(timeframe)} · {escape(technique)} / {escape(setup)}{_data_as_of_text(candidate)} · <a href="{tv_url}" target="_blank" rel="noreferrer">{escape(tv_symbol)}</a></div>
    </div>
    <div class="score">{score}</div>
  </div>
  <div class="{content_class}">
    {chart_html}
    <div class="body">
      <div class="metrics">
        <div class="metric"><span>Distance</span><strong>{distance}</strong></div>
        <div class="metric"><span>Status</span><strong>Near</strong></div>
      </div>
      {rrg_reference}
      {direction_authority}
      <div class="reasons">Passed checks:</div>
      <ul>{reasons}</ul>
      <div class="reasons failures">Failed checks:</div>
      <ul class="failures">{failures}</ul>
      {lower_timeframe_confirmation}
    </div>
  </div>
</article>"""


def _review_setup_card(candidate: dict, report_dir: Path, sector_quadrants: dict | None = None) -> str:
    evidence = candidate["evidence"]
    tv_symbol = candidate["tradingview_symbol"]
    tv_url = f"https://www.tradingview.com/chart/?symbol={quote(tv_symbol)}"
    chart_html = _chart_frame_html(candidate, report_dir, f'{candidate["symbol"]} lifecycle review chart', "Lifecycle Pattern")
    content_class = "card-content" if chart_html else "card-content no-chart"
    reasons = "".join(f"<li>{escape(reason)}</li>" for reason in _clean_evidence_lines(evidence.get("reasons", []))[:8])
    failures = "".join(f"<li>{escape(failure)}</li>" for failure in evidence.get("failures", [])[:5])
    trigger = _fmt(evidence.get("pivot"))
    current = _fmt(evidence.get("current_close"))
    distance = _fmt(evidence.get("distance_to_pivot_pct"), suffix="%")
    score = _fmt(candidate.get("review_score"))
    technique = candidate.get("technique", "vcp")
    setup = candidate.get("setup", "all")
    timeframe = str(candidate.get("timeframe", "D1"))
    status = str(evidence.get("status", "review"))
    display_setup = _display_setup(candidate)
    lower_timeframe_confirmation = _lower_timeframe_confirmation_html(candidate, report_dir)
    direction_authority = _direction_authority_html(candidate)
    rrg_reference = _rrg_reference_panel(candidate)
    exness_supported = _is_row_exness_supported(candidate)
    filter_attributes = _review_setup_filter_attributes(candidate, sector_quadrants)

    return f"""<article class="near result-card" {filter_attributes}>
  <div class="card-head">
    <div>
      <div class="symbol">{escape(candidate["symbol"])}{_sector_badge(candidate, sector_quadrants)} <span class="badge near-badge">Review</span><span class="badge">{escape(display_setup)}</span><span class="badge">{escape(status)}</span>{_exness_badge(exness_supported)}</div>
      <div class="meta">{escape(candidate["market"])}{_sector_text(candidate, sector_quadrants)} · {escape(timeframe)} · {escape(technique)} / {escape(setup)}{_data_as_of_text(candidate)} · <a href="{tv_url}" target="_blank" rel="noreferrer">{escape(tv_symbol)}</a></div>
    </div>
    <div class="score">{score}</div>
  </div>
  <div class="{content_class}">
    {chart_html}
    <div class="body">
      <div class="metrics">
        <div class="metric"><span>Trigger / pivot</span><strong>{trigger}</strong></div>
        <div class="metric"><span>Current</span><strong>{current}</strong></div>
        <div class="metric"><span>Distance</span><strong>{distance}</strong></div>
        <div class="metric"><span>Status</span><strong>{escape(status)}</strong></div>
      </div>
      {rrg_reference}
      {direction_authority}
      <div class="reasons">Detected structure:</div>
      <ul>{reasons}</ul>
      <div class="reasons failures">Why it is not qualified:</div>
      <ul class="failures">{failures}</ul>
      {lower_timeframe_confirmation}
    </div>
  </div>
</article>"""


def _review_setup_filter_attributes(candidate: dict, sector_quadrants: dict | None = None) -> str:
    evidence = candidate.get("evidence", {})
    symbol = str(candidate.get("symbol", ""))
    tradingview_symbol = str(candidate.get("tradingview_symbol", ""))
    market = str(candidate.get("market", ""))
    timeframe = str(candidate.get("timeframe", "D1"))
    technique = str(candidate.get("technique", "vcp"))
    setup = str(candidate.get("setup", "all"))
    direction = _direction_from_evidence(evidence)
    ema_side = _ema_side(candidate)
    change = str(candidate.get("watchlist_change", ""))
    display_setup = _display_setup(candidate)
    exness_supported = _is_row_exness_supported(candidate)
    search_terms = " ".join(
        (
            symbol,
            tradingview_symbol,
            market,
            timeframe,
            technique,
            setup,
            display_setup,
            direction,
            change,
            "exness" if exness_supported else "",
        )
    )
    return (
        f'data-filterable="true" data-status="review" data-symbol="{escape(symbol)}" '
        f'data-timeframe="{escape(timeframe)}" data-market="{escape(market)}" '
        f'data-technique="{escape(technique)}" data-setup="{escape(setup)}" '
        f'data-direction="{escape(direction)}"{_sector_attribute(candidate)} data-ema-side="{escape(ema_side)}" '
        f'data-change="{escape(change)}" data-score="{escape(str(evidence.get("score", 0)))}" '
        f'data-exness="{str(exness_supported).lower()}" data-symbols="{escape(search_terms)}{_sector_search_text(candidate, sector_quadrants)}"'
    )


def _compact_review_setup_card(candidate: dict, report_dir: Path, sector_quadrants: dict | None = None) -> str:
    evidence = candidate.get("evidence", {})
    symbol = str(candidate.get("symbol", ""))
    tradingview_symbol = str(candidate.get("tradingview_symbol", ""))
    market = str(candidate.get("market", ""))
    timeframe = str(candidate.get("timeframe", "D1"))
    technique = str(candidate.get("technique", "vcp"))
    setup = str(candidate.get("setup", "all"))
    status = str(evidence.get("status", "review"))
    display_setup = _display_setup(candidate)
    exness_supported = _is_row_exness_supported(candidate)
    tv_url = f"https://www.tradingview.com/chart/?symbol={quote(tradingview_symbol)}"
    failures = evidence.get("failures", [])
    failure_summary = f" · {escape(str(failures[0]))}" if failures else ""
    chart_preview = _compact_review_charts(candidate, report_dir)
    chart_links = _compact_review_chart_links(candidate, report_dir)
    review_details = _compact_review_details(candidate, report_dir)
    filter_attributes = _review_setup_filter_attributes(candidate, sector_quadrants)

    return f"""<article class="near result-card compact-review" {filter_attributes}>
  <div class="card-head">
    <div>
      <div class="symbol">{escape(symbol)}{_sector_badge(candidate, sector_quadrants)} <span class="badge near-badge">Review</span><span class="badge">{escape(display_setup)}</span><span class="badge">{escape(status)}</span>{_exness_badge(exness_supported)}</div>
      <div class="meta">{escape(market)}{_sector_text(candidate, sector_quadrants)} · {escape(timeframe)} · {escape(technique)} / {escape(setup)}{_data_as_of_text(candidate)} · <a href="{tv_url}" target="_blank" rel="noreferrer">{escape(tradingview_symbol)}</a></div>
    </div>
    <div class="score">{escape(_fmt(candidate.get("review_score")))}</div>
  </div>
  <div class="compact-review-summary">Pivot {escape(_fmt(evidence.get("pivot")))} · Current {escape(_fmt(evidence.get("current_close")))} · Distance {escape(_fmt(evidence.get("distance_to_pivot_pct"), suffix="%"))}{failure_summary}{chart_links}</div>
  {chart_preview}
  {review_details}
</article>"""


def _compact_review_charts(item: dict, report_dir: Path) -> str:
    chart_html = _chart_frame_html(
        item,
        report_dir,
        f'{item.get("symbol", "")} lifecycle review chart',
        "Lifecycle Pattern",
    )
    if not chart_html:
        return ""
    return f'<div class="compact-review-charts">{chart_html}</div>'


def _compact_review_details(item: dict, report_dir: Path) -> str:
    evidence = item.get("evidence") or {}
    reasons = "".join(
        f"<li>{escape(reason)}</li>" for reason in _clean_evidence_lines(evidence.get("reasons", []))[:8]
    )
    failures = "".join(f"<li>{escape(failure)}</li>" for failure in evidence.get("failures", [])[:5])
    rrg_reference = _rrg_reference_panel(item)
    direction_authority = _direction_authority_html(item)
    lower_timeframe_confirmation = _lower_timeframe_confirmation_html(item, report_dir)
    status = str(evidence.get("status", "review"))
    return f"""<details class="compact-review-details" data-lazy-details="true">
    <summary>Full review details</summary>
    <template>
      <div class="body">
        <div class="metrics">
          <div class="metric"><span>Trigger / pivot</span><strong>{escape(_fmt(evidence.get("pivot")))}</strong></div>
          <div class="metric"><span>Current</span><strong>{escape(_fmt(evidence.get("current_close")))}</strong></div>
          <div class="metric"><span>Distance</span><strong>{escape(_fmt(evidence.get("distance_to_pivot_pct"), suffix="%"))}</strong></div>
          <div class="metric"><span>Status</span><strong>{escape(status)}</strong></div>
        </div>
        {rrg_reference}
        {direction_authority}
        <div class="reasons">Detected structure:</div>
        <ul>{reasons}</ul>
        <div class="reasons failures">Why it is not qualified:</div>
        <ul class="failures">{failures}</ul>
        {lower_timeframe_confirmation}
      </div>
    </template>
    <div class="lazy-details-content"></div>
  </details>"""


def _compact_review_chart_links(item: dict, report_dir: Path) -> str:
    chart_paths: list[tuple[str, str]] = []
    if item.get("chart_path"):
        chart_paths.append(("Open pattern chart", str(item["chart_path"])))
    rrg_path = (item.get("rrg") or {}).get("rrg_chart_path")
    if rrg_path:
        chart_paths.append(("Open RRG chart", str(rrg_path)))
    lower_timeframe_rows = list(item.get("lower_timeframe_reviews") or [])
    if item.get("lower_timeframe_confirmation"):
        lower_timeframe_rows.append(item["lower_timeframe_confirmation"])
    for review in lower_timeframe_rows:
        if review.get("chart_path"):
            label = f"Open {review.get('timeframe') or 'lower timeframe'} chart"
            chart_paths.append((label, str(review["chart_path"])))

    links = []
    seen_paths = set()
    for label, chart_path in chart_paths:
        if chart_path in seen_paths:
            continue
        seen_paths.add(chart_path)
        chart_src, _ = _chart_sources(chart_path, report_dir)
        links.append(f'<a href="{chart_src}" target="_blank" rel="noreferrer">{escape(label)}</a>')
    if not links:
        return ""
    return f'<div class="compact-review-links">{"".join(links)}</div>'


def _trigger_warning_card(item: dict, report_dir: Path, sector_quadrants: dict | None = None) -> str:
    evidence = item["evidence"]
    warning = item.get("trigger_warning", {})
    tv_symbol = item["tradingview_symbol"]
    tv_url = f"https://www.tradingview.com/chart/?symbol={quote(tv_symbol)}"
    chart_html = _chart_frame_html(item, report_dir, f'{item["symbol"]} near break warning chart', "Near-Break Pattern")
    content_class = "card-content" if chart_html else "card-content no-chart"
    technique = item.get("technique", "vcp")
    setup = item.get("setup", "all")
    timeframe = str(item.get("timeframe", "D1"))
    direction = _direction_from_evidence(evidence)
    ema_side = _ema_side(item)
    display_setup = _display_setup(item)
    exness_supported = _is_row_exness_supported(item)
    score = _fmt(evidence.get("score"))
    trigger = _fmt(warning.get("trigger_level") or evidence.get("pivot"))
    current = _fmt(evidence.get("current_close"))
    distance = _fmt(warning.get("distance_pct"), suffix="%")
    warning_label = str(warning.get("label") or "Near break")
    note = str(warning.get("note") or "Price is close to the trigger/pivot.")
    lower_timeframe_confirmation = _lower_timeframe_confirmation_html(item, report_dir)
    direction_authority = _direction_authority_html(item)
    rrg_reference = _rrg_reference_panel(item)
    reasons = "".join(f"<li>{escape(reason)}</li>" for reason in _clean_evidence_lines(evidence.get("reasons", []))[:4])
    failures = "".join(f"<li>{escape(failure)}</li>" for failure in evidence.get("failures", [])[:3])
    failure_html = ""
    if failures:
        failure_html = f"""
    <div class="reasons failures">Strict warning:</div>
    <ul class="failures">{failures}</ul>"""
    return f"""<article class="near result-card" data-filterable="true" data-status="warning" data-symbol="{escape(item["symbol"])}" data-timeframe="{escape(timeframe)}" data-market="{escape(item["market"])}"{_sector_attribute(item)} data-technique="{escape(technique)}" data-setup="{escape(setup)}" data-direction="{escape(direction)}" data-ema-side="{escape(ema_side)}" data-change="{escape(str(item.get("watchlist_change", "")))}" data-score="{escape(str(evidence.get("score", 0)))}" data-exness="{str(exness_supported).lower()}" data-symbols="{escape(item["symbol"] + " " + item["tradingview_symbol"] + " " + item["market"] + " " + timeframe + " " + technique + " " + setup + " " + display_setup + " " + direction + " warning near break triggered " + ("exness" if exness_supported else ""))}{_sector_search_text(item, sector_quadrants)}">
  <div class="card-head">
    <div>
      <div class="symbol">{escape(item["symbol"])}{_sector_badge(item, sector_quadrants)} <span class="badge warning-badge">{escape(warning_label)}</span><span class="badge">{escape(display_setup)}</span>{_exness_badge(exness_supported)}</div>
      <div class="meta">{escape(item["market"])}{_sector_text(item, sector_quadrants)} · {escape(timeframe)} · {escape(technique)} / {escape(setup)}{_data_as_of_text(item)} · <a href="{tv_url}" target="_blank" rel="noreferrer">{escape(tv_symbol)}</a></div>
    </div>
    <div class="score">{score}</div>
  </div>
  <div class="{content_class}">
    {chart_html}
    <div class="body">
      <div class="metrics">
        <div class="metric"><span>Trigger / pivot</span><strong>{trigger}</strong></div>
        <div class="metric"><span>Current</span><strong>{current}</strong></div>
        <div class="metric"><span>Distance</span><strong>{distance}</strong></div>
        <div class="metric"><span>Warning</span><strong>{escape(warning_label)}</strong></div>
      </div>
      {rrg_reference}
      <div class="reasons">Warning reason:</div>
      <ul><li>{escape(note)}</li>{reasons}</ul>
      {direction_authority}
      {lower_timeframe_confirmation}
      {failure_html}
    </div>
  </div>
</article>"""


def _not_configured_card(item: dict, sector_quadrants: dict | None = None) -> str:
    evidence = item.get("evidence", {})
    tv_symbol = item["tradingview_symbol"]
    tv_url = f"https://www.tradingview.com/chart/?symbol={quote(tv_symbol)}"
    technique = item.get("technique", "unknown")
    setup = item.get("setup", "all")
    timeframe = str(item.get("timeframe", "D1"))
    ema_side = _ema_side(item)
    failures = "".join(f"<li>{escape(failure)}</li>" for failure in evidence.get("failures", [])[:4])

    exness_supported = _is_row_exness_supported(item)

    return f"""<article class="near result-card" data-filterable="true" data-status="not_configured" data-symbol="{escape(item["symbol"])}" data-timeframe="{escape(timeframe)}" data-market="{escape(item["market"])}"{_sector_attribute(item)} data-technique="{escape(technique)}" data-setup="{escape(setup)}" data-direction="" data-ema-side="{escape(ema_side)}" data-score="0" data-exness="{str(exness_supported).lower()}" data-symbols="{escape(item["symbol"] + " " + item["tradingview_symbol"] + " " + item["market"] + " " + timeframe + " " + technique + " " + setup + " " + ("exness" if exness_supported else ""))}{_sector_search_text(item, sector_quadrants)}">
  <div class="card-head">
    <div>
      <div class="symbol">{escape(item["symbol"])}{_sector_badge(item, sector_quadrants)} <span class="badge near-badge">Not Configured</span></div>
      <div class="meta">{escape(item["market"])}{_sector_text(item, sector_quadrants)} · {escape(timeframe)} · {escape(technique)} / {escape(setup)} · <a href="{tv_url}" target="_blank" rel="noreferrer">{escape(tv_symbol)}</a></div>
    </div>
    <div class="score">Setup {escape(setup.upper())}</div>
  </div>
  <div class="body">
    <div class="metrics">
      <span><strong>Status</strong> not configured</span>
    </div>
    <div class="reasons failures">Reason:</div>
    <ul class="failures">{failures}</ul>
  </div>
</article>"""


def _exness_badge(supported: bool) -> str:
    if not supported:
        return ""
    return '<span class="badge">Exness</span>'


def _ema_side(row: dict) -> str:
    ema_filter = row.get("ema_filter") or {}
    side = str(ema_filter.get("side") or "").strip().lower()
    if side in {"above", "below"}:
        return side
    return ""


def _change_badge(change: str) -> str:
    if not change:
        return ""
    label = _change_label(change)
    css = change.lower().replace("_", "-")
    return f'<span class="badge change-{escape(css)}">{escape(label)}</span>'


def _change_label(change: str) -> str:
    labels = {
        "FIRST_RUN": "First run",
        "NEW": "New",
        "TRIGGERED": "Triggered change",
        "IMPROVED": "Improved",
        "WEAKER": "Weaker",
        "STATUS_CHANGED": "Status changed",
        "UNCHANGED": "Unchanged",
        "DROPPED": "Dropped",
    }
    return labels.get(change, change.replace("_", " ").title())


def _changes_in_rows(candidates: list[dict], dropped: list[dict]) -> list[str]:
    preferred = ["NEW", "TRIGGERED", "IMPROVED", "WEAKER", "STATUS_CHANGED", "UNCHANGED", "DROPPED", "FIRST_RUN"]
    present = {str(item.get("watchlist_change", "")) for item in candidates + dropped if item.get("watchlist_change")}
    return [change for change in preferred if change in present]


def _dropped_card(item: dict, sector_quadrants: dict | None = None) -> str:
    tv_symbol = str(item.get("tradingview_symbol", ""))
    tv_url = f"https://www.tradingview.com/chart/?symbol={quote(tv_symbol)}"
    technique = str(item.get("technique", ""))
    setup = str(item.get("setup", ""))
    timeframe = str(item.get("timeframe", ""))
    market = str(item.get("market", ""))
    direction = str(item.get("direction", ""))
    ema_side = _ema_side(item)
    symbol = str(item.get("symbol", ""))
    exness_supported = _is_row_exness_supported(item)
    display_setup = _display_setup(item)
    score = _fmt(item.get("previous_score"))
    status = str(item.get("previous_status") or "n/a")
    change = str(item.get("watchlist_change", "DROPPED"))
    return f"""<article class="near result-card" data-filterable="true" data-status="dropped" data-symbol="{escape(symbol)}" data-timeframe="{escape(timeframe)}" data-market="{escape(market)}"{_sector_attribute(item)} data-technique="{escape(technique)}" data-setup="{escape(setup)}" data-direction="{escape(direction)}" data-ema-side="{escape(ema_side)}" data-change="{escape(change)}" data-score="{escape(str(item.get("previous_score") or 0))}" data-exness="{str(exness_supported).lower()}" data-symbols="{escape(symbol + " " + tv_symbol + " " + market + " " + timeframe + " " + technique + " " + setup + " " + display_setup + " " + direction + " DROPPED " + ("exness" if exness_supported else ""))}{_sector_search_text(item, sector_quadrants)}">
  <div class="card-head">
    <div>
      <div class="symbol">{escape(symbol)}{_sector_badge(item, sector_quadrants)} <span class="badge">{escape(display_setup)}</span>{_change_badge(change)}{_exness_badge(exness_supported)}</div>
      <div class="meta">{escape(market)}{_sector_text(item, sector_quadrants)} · {escape(timeframe)} · {escape(technique)} / {escape(setup)} · <a href="{tv_url}" target="_blank" rel="noreferrer">{escape(tv_symbol)}</a></div>
    </div>
    <div class="score">{score}</div>
  </div>
  <div class="body">
    <div class="metrics">
      <div class="metric"><span>Previous status</span><strong>{escape(status)}</strong></div>
      <div class="metric"><span>Previous score</span><strong>{score}</strong></div>
    </div>
    <div class="reasons failures">Dropped reason:</div>
    <ul class="failures"><li>Qualified in the previous run, but not qualified in the current run.</li></ul>
  </div>
</article>"""


def _near_matches(rejected: list[dict], limit: int = 20) -> list[dict]:
    scored = []
    for item in rejected:
        evidence = item.get("evidence", {})
        if evidence.get("status") == "data_error":
            continue
        score = _near_match_score(evidence)
        if score <= 0:
            continue
        enriched = dict(item)
        enriched["near_match_score"] = round(score, 2)
        scored.append(enriched)
    scored.sort(key=lambda item: item["near_match_score"], reverse=True)
    return scored[:limit]


def _review_setups(rejected: list[dict], limit: int = REVIEW_SETUP_LIMIT) -> list[dict]:
    scored = []
    for item in rejected:
        evidence = item.get("evidence", {})
        status = str(evidence.get("status", "")).lower()
        if status in {"data_error", "not_configured"}:
            continue
        if not _is_reviewable_setup(item):
            continue
        score = _review_setup_score(item)
        if score <= 0:
            continue
        enriched = dict(item)
        enriched["near_match_score"] = round(max(0.0, _near_match_score(evidence)), 2)
        enriched["review_score"] = round(score, 2)
        scored.append(enriched)
    scored.sort(
        key=lambda item: (
            item["review_score"],
            _score_value(item) or 0.0,
            str(item.get("market", "")),
            str(item.get("symbol", "")),
            str(item.get("setup", "")),
        ),
        reverse=True,
    )
    return scored[:limit]


def _is_reviewable_setup(item: dict) -> bool:
    evidence = item.get("evidence", {})
    if evidence.get("qualified"):
        return False
    if _has_structural_chart_evidence(evidence):
        return True
    if evidence.get("contractions"):
        return evidence.get("pivot") is not None and evidence.get("current_close") is not None
    setup = str(item.get("setup", "")).lower()
    if setup not in {
        "original-vcp",
        "vcp-1c",
        "vcp-2c",
        "vcp-3c",
        "vcp",
        "compression",
        "fb",
        "sb",
        "bb",
        "rb",
        "irb",
        "arb",
    }:
        return False
    score = _numeric(evidence.get("score")) or 0.0
    distance = _numeric(evidence.get("distance_to_pivot_pct"))
    has_trigger_context = evidence.get("pivot") is not None and evidence.get("current_close") is not None
    near_enough = distance is not None and abs(distance) <= 10.0
    return has_trigger_context and score >= 20 and near_enough


def _has_structural_chart_evidence(evidence: dict) -> bool:
    structural_prefixes = (
        "Range description:",
        "Build-up description:",
        "Inner buildup/block description:",
        "Context/range:",
        "Compression zone:",
        "Pivot line values:",
        "Entry trigger level:",
        "Breakout boundary:",
        "Trigger level:",
        "Target boundary:",
        "Stop-loss area:",
    )
    for line in evidence.get("reasons", []) + evidence.get("failures", []):
        text = str(line).strip()
        if text.startswith(structural_prefixes):
            return True
    return False


def _review_setup_score(item: dict) -> float:
    evidence = item.get("evidence", {})
    detector_score = _numeric(evidence.get("score")) or 0.0
    near_score = max(0.0, _near_match_score(evidence))
    structure_bonus = 80.0 if _has_structural_chart_evidence(evidence) else 0.0
    contraction_bonus = 30.0 if evidence.get("contractions") else 0.0
    distance = _numeric(evidence.get("distance_to_pivot_pct"))
    distance_bonus = max(0.0, 20.0 - abs(distance) * 2.0) if distance is not None else 0.0
    status = str(evidence.get("status", "")).upper()
    lifecycle_bonus = 20.0 if status in {"REJECTED", "REJECT", "FAILED", "LATE", "DEVELOPING", "FORMING", "TRIGGERED"} else 0.0
    return detector_score + near_score + structure_bonus + contraction_bonus + distance_bonus + lifecycle_bonus


def _trigger_warnings(rows: list[dict], limit: int = 60) -> list[dict]:
    warnings = []
    for row in rows:
        warning = _trigger_warning(row)
        if warning is None:
            continue
        enriched = dict(row)
        enriched["trigger_warning"] = warning
        warnings.append(enriched)
    warnings.sort(
        key=lambda item: (
            item["trigger_warning"]["priority"],
            abs(float(item["trigger_warning"].get("distance_pct") or 999)),
            -(_score_value(item) or 0.0),
            str(item.get("market", "")),
            str(item.get("symbol", "")),
        )
    )
    return warnings[:limit]


def _trigger_warning(row: dict) -> dict | None:
    evidence = row.get("evidence", {})
    status = str(evidence.get("status", "")).upper()
    if status in {"DATA_ERROR", "NOT_CONFIGURED", "LATE", "FAILED"}:
        return None

    trigger = _numeric(evidence.get("pivot"))
    current = _numeric(evidence.get("current_close"))
    distance = _numeric(evidence.get("distance_to_pivot_pct"))
    if distance is None and trigger and current is not None:
        distance = ((trigger - current) / trigger) * 100
    if trigger is None or current is None or distance is None:
        return None

    if status == "TRIGGERED":
        volume_confirmed = _prefixed_evidence_line(evidence.get("reasons", []), "Trigger volume confirmed:")
        volume_not_confirmed = _prefixed_evidence_line(evidence.get("reasons", []), "Trigger volume not confirmed:")
        label = "Triggered"
        note = "Second trigger / pivot break has already closed and price is still being tracked."
        if volume_confirmed:
            label = "Triggered, volume confirmed"
            note = f"Trigger candle volume confirms the break: {volume_confirmed}"
        elif volume_not_confirmed:
            label = "Triggered, volume not confirmed"
            note = f"Trigger candle closed, but volume is not confirmed: {volume_not_confirmed}"
        return {
            "label": label,
            "note": note,
            "distance_pct": round(distance, 2),
            "trigger_level": trigger,
            "priority": 0,
        }

    active_wait_statuses = {"WAITING", "NEAR_PIVOT", "READY_NEAR_PIVOT", "FORMING"}
    near_strict_failure = row.get("near_match_score") is not None
    if (status in active_wait_statuses or near_strict_failure) and abs(distance) <= TRIGGER_WARNING_DISTANCE_PCT:
        lower_confirmation = row.get("lower_timeframe_confirmation") or {}
        volume_building = _prefixed_evidence_line(evidence.get("reasons", []), "Pre-trigger volume building:")
        volume_watch = _prefixed_evidence_line(evidence.get("reasons", []), "Pre-trigger volume watch:")
        label = "Near break"
        note = f"Current price is within {TRIGGER_WARNING_DISTANCE_PCT:.1f}% of the trigger/pivot."
        priority = 1
        if lower_confirmation:
            label = f"Near break + {lower_confirmation.get('timeframe', 'lower TF')} volume"
            note = (
                f"Current price is within {TRIGGER_WARNING_DISTANCE_PCT:.1f}% of the higher-timeframe trigger/pivot. "
                f"{lower_confirmation.get('note', 'Lower timeframe trigger volume is confirmed.')}"
            )
            priority = 0.5
        elif volume_building:
            label = "Near break, volume building"
            note = (
                f"Current price is within {TRIGGER_WARNING_DISTANCE_PCT:.1f}% of the trigger/pivot. "
                f"Pre-trigger clue only, not confirmation: {volume_building}"
            )
        elif volume_watch:
            note = (
                f"Current price is within {TRIGGER_WARNING_DISTANCE_PCT:.1f}% of the trigger/pivot. "
                f"Pre-trigger volume watch: {volume_watch}"
            )
        if near_strict_failure:
            label = "Near break, strict-failed"
            note = (
                f"Current price is within {TRIGGER_WARNING_DISTANCE_PCT:.1f}% of the trigger/pivot, "
                "but at least one strict setup rule failed."
            )
            priority = 2
        return {
            "label": label,
            "note": note,
            "distance_pct": round(distance, 2),
            "trigger_level": trigger,
            "priority": priority,
        }

    return None


def _prefixed_evidence_line(lines: list, prefix: str) -> str | None:
    for line in lines:
        text = str(line).strip()
        if text.startswith(prefix):
            return text.removeprefix(prefix).strip()
    return None


def _not_configured_rows(rejected: list[dict]) -> list[dict]:
    return [item for item in rejected if item.get("evidence", {}).get("status") == "not_configured"]


_RRG_QUADRANTS = ("IMPROVING", "LEADING", "LAGGING", "WEAKENING")
_SECTOR_TABLE_QUADRANT_ORDER = {"LEADING": 0, "IMPROVING": 1, "WEAKENING": 2, "LAGGING": 3}
_SECTOR_QUADRANT_COLORS = {
    "LEADING": "#16a34a",
    "IMPROVING": "#2563eb",
    "WEAKENING": "#d97706",
    "LAGGING": "#dc2626",
}


def _sector_rrg_axis_bounds(values: list[float]) -> tuple[float, float]:
    max_dev = max((abs(float(value) - 100.0) for value in values), default=2.0)
    padded = max(max_dev * 1.25 + 0.3, 2.0)
    if padded <= 3.0:
        step = 0.5
    elif padded <= 6.0:
        step = 1.0
    elif padded <= 14.0:
        step = 2.0
    else:
        step = 5.0
    half = math.ceil(padded / step) * step
    return 100.0 - half, 100.0 + half


def _sector_rrg_ticks(low: float, high: float) -> list[float]:
    return [low, (low + 100.0) / 2.0, 100.0, (high + 100.0) / 2.0, high]


def _sector_tick_label(value: float) -> str:
    return f"{value:.0f}" if abs(value - round(value)) < 1e-6 else f"{value:.1f}"


def _sector_rrg_move_phrase(quadrant: str, series: list[tuple[float, float]]) -> str:
    quad = str(quadrant or "").upper()
    if len(series) < 2:
        return f"steady in {quad.title()}"
    dx = float(series[-1][0]) - float(series[-2][0])
    dy = float(series[-1][1]) - float(series[-2][1])
    if abs(dx) < 1e-4 and abs(dy) < 1e-4:
        return f"steady in {quad.title()}"
    if quad == "IMPROVING":
        if dx > 0 and (dy >= 0 or dx >= abs(dy)):
            return "rotating toward Leading"
        if dx <= 0 and dy > 0:
            return "gaining momentum in Improving"
        return "slipping back toward Lagging"
    if quad == "LEADING":
        if dx >= 0 and dy > 0:
            return "strengthening in Leading"
        if dx < 0 and dy > 0:
            return "pulling back toward Improving"
        return "rotating toward Weakening"
    if quad == "WEAKENING":
        if dx > 0 and dy > 0:
            return "rebounding toward Leading"
        if dx <= 0 and dy > abs(dx):
            return "turning up toward Improving"
        if dx > 0 and dy <= 0:
            return "drifting lower in Weakening"
        return "rotating toward Lagging"
    if dy > 0 and dx >= 0:
        return "rotating toward Improving"
    if dy > 0 and dx < 0:
        return "turning up toward Improving"
    if dx > 0:
        return "stabilizing in Lagging"
    return "weakening further in Lagging"


def _place_sector_labels(
    entries: list[tuple[int, float, float, str]],
    left: float,
    top: float,
    right: float,
    bottom: float,
    width: float,
    height: float,
) -> dict[int, tuple[float, float, str]]:
    if not entries:
        return {}
    plot_w = width - left - right
    min_y = top + 14.0
    max_y = height - bottom - 8.0
    placed: list[dict] = []
    for idx, x, y, text in entries:
        if x > left + plot_w * 0.62:
            anchor = "end"
            lx = x - 9.0
        else:
            anchor = "start"
            lx = x + 9.0
        est_w = max(24.0, len(text) * 5.8)
        x0 = lx if anchor == "start" else lx - est_w
        x1 = lx + est_w if anchor == "start" else lx
        ly = min(max_y, max(min_y, y - 6.0))
        placed.append({"idx": idx, "lx": lx, "ly": ly, "anchor": anchor, "x0": x0, "x1": x1})

    placed.sort(key=lambda item: item["ly"])
    line_gap = 13.5
    for i in range(1, len(placed)):
        curr = placed[i]
        for j in range(i):
            prev = placed[j]
            if curr["x0"] < prev["x1"] + 4.0 and prev["x0"] < curr["x1"] + 4.0:
                if curr["ly"] - prev["ly"] < line_gap:
                    curr["ly"] = min(max_y, prev["ly"] + line_gap)
    for i in range(len(placed) - 2, -1, -1):
        curr = placed[i]
        for j in range(i + 1, len(placed)):
            nxt = placed[j]
            if curr["x0"] < nxt["x1"] + 4.0 and nxt["x0"] < curr["x1"] + 4.0:
                if nxt["ly"] - curr["ly"] < line_gap:
                    curr["ly"] = max(min_y, nxt["ly"] - line_gap)

    return {item["idx"]: (item["lx"], item["ly"], item["anchor"]) for item in placed}


def _sector_table_html(market: str, items: list[dict]) -> str:
    sorted_rows = sorted(
        items,
        key=lambda item: (
            _SECTOR_TABLE_QUADRANT_ORDER.get(str(item.get("quadrant") or "").upper(), 9),
            -float(item.get("x") or 0.0),
            str(item.get("sector") or ""),
        ),
    )
    body_rows = []
    for item in sorted_rows:
        sector = str(item["sector"])
        quadrant = str(item["quadrant"]).upper()
        badge_cls = quadrant.lower() if quadrant in _SECTOR_TABLE_QUADRANT_ORDER else "neutral"
        x_val = float(item["x"])
        y_val = float(item["y"])
        count = int(item.get("stock_count") or 0)
        body_rows.append(
            f'<tr class="sector-table-row" role="button" tabindex="0" aria-pressed="false" '
            f'data-sector="{escape(sector)}" '
            f'data-sector-action="sector|{escape(market)}|{escape(sector)}" '
            f'data-sector-quadrant="quadrant|{escape(market)}|{escape(quadrant)}">'
            f'<td>{escape(sector)}</td>'
            f'<td><span class="sector-quadrant-badge quadrant-{escape(badge_cls)}">{escape(quadrant.title())}</span></td>'
            f'<td>{x_val:.1f}</td>'
            f'<td>{y_val:.1f}</td>'
            f'<td>{count}</td>'
            '</tr>'
        )
    return (
        f'<div class="sector-table-wrap">'
        f'<table class="sector-table" aria-label="{escape(market)} sector RRG table">'
        '<thead><tr><th>Sector</th><th>Quadrant</th><th>RS-Ratio</th><th>RS-Momentum</th><th>Stocks</th></tr></thead>'
        f'<tbody>{"".join(body_rows)}</tbody>'
        '</table></div>'
    )


def _sector_rrg_chart_html(items: list[dict], market: str, title: str, subtitle: str) -> str:
    valid_items: list[dict] = []
    for item in items:
        clean_series: list[tuple[float, float]] = []
        for point in item.get("series") or []:
            if not isinstance(point, (list, tuple)) or len(point) < 2:
                continue
            x_num = _numeric(point[0])
            y_num = _numeric(point[1])
            if x_num is not None and y_num is not None and math.isfinite(x_num) and math.isfinite(y_num):
                clean_series.append((x_num, y_num))
        if not clean_series:
            continue
        cleaned = dict(item)
        cleaned["series"] = clean_series
        cleaned["x"] = clean_series[-1][0]
        cleaned["y"] = clean_series[-1][1]
        valid_items.append(cleaned)

    if not valid_items:
        return ""

    points = [pt for item in valid_items for pt in item["series"]]
    xs = [pt[0] for pt in points]
    ys = [pt[1] for pt in points]
    x_min, x_max = _sector_rrg_axis_bounds(xs)
    y_min, y_max = _sector_rrg_axis_bounds(ys)
    width, height, left = 640, 420, 46
    right = 34
    top = 36
    bottom = 52
    plot_w = width - left - right
    plot_h = height - top - bottom

    def sx(value: float) -> float:
        return left + (value - x_min) / (x_max - x_min) * plot_w

    def sy(value: float) -> float:
        return top + (y_max - value) / (y_max - y_min) * plot_h

    x100 = sx(100.0)
    y100 = sy(100.0)
    grid_lines = []
    for value in _sector_rrg_ticks(x_min, x_max):
        x = sx(value)
        grid_lines.append(f'<line class="rrg-gridline" x1="{x:.1f}" y1="{top}" x2="{x:.1f}" y2="{height - bottom}"/>')
        grid_lines.append(
            f'<text class="rrg-small-label" x="{x:.1f}" y="{height - 34}" text-anchor="middle">{_sector_tick_label(value)}</text>'
        )
    for value in _sector_rrg_ticks(y_min, y_max):
        y = sy(value)
        grid_lines.append(f'<line class="rrg-gridline" x1="{left}" y1="{y:.1f}" x2="{width - right}" y2="{y:.1f}"/>')
        grid_lines.append(
            f'<text class="rrg-small-label" x="{left - 6}" y="{y + 4:.1f}" text-anchor="end">{_sector_tick_label(value)}</text>'
        )

    latest_dates = sorted({str(item.get("latest_date")) for item in valid_items if item.get("latest_date")})
    latest_text = f" · Latest RRG row: {latest_dates[-1]}" if latest_dates else ""
    sorted_items = sorted(valid_items, key=_rrg_overview_rank, reverse=True)
    coords_by_idx: dict[int, list[tuple[float, float]]] = {}
    label_entries: list[tuple[int, float, float, str]] = []
    for idx, item in enumerate(sorted_items):
        coords = [(sx(x), sy(y)) for x, y in item["series"]]
        coords_by_idx[idx] = coords
        label_entries.append((idx, coords[-1][0], coords[-1][1], str(item["sector"])))
    label_positions = _place_sector_labels(label_entries, left, top, right, bottom, width, height)

    marker_prefix = _rrg_marker_prefix(f"sector-{market}")
    marker_defs = []
    series_groups = []
    for idx, item in enumerate(sorted_items):
        coords = coords_by_idx[idx]
        sector_name = str(item["sector"])
        quadrant = str(item["quadrant"]).upper()
        color = _SECTOR_QUADRANT_COLORS.get(quadrant, "#64748b")
        marker_id = f"{marker_prefix}-arrow-{idx}"
        marker_defs.append(
            f'<marker id="{escape(marker_id)}" viewBox="0 0 10 10" refX="8.5" refY="5" '
            'markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse">'
            f'<path class="rrg-arrow-head" d="M 0 0 L 10 5 L 0 10 z" style="color:{color}"></path>'
            '</marker>'
        )
        tail_parts = []
        if len(coords) >= 2:
            points_attr = " ".join(f"{px:.1f},{py:.1f}" for px, py in coords)
            tail_parts.append(
                f'<polyline class="rrg-tail sector-tail-polyline" points="{points_attr}" '
                f'fill="none" stroke="{color}" stroke-width="1.8" stroke-opacity="0.18"/>'
            )
            seg_total = max(1, len(coords) - 1)
            for seg_idx in range(seg_total):
                ax, ay = coords[seg_idx]
                bx, by = coords[seg_idx + 1]
                seg_opacity = 0.18 + 0.77 * ((seg_idx + 1) / seg_total)
                tail_parts.append(
                    f'<line class="rrg-tail sector-tail-seg" x1="{ax:.1f}" y1="{ay:.1f}" '
                    f'x2="{bx:.1f}" y2="{by:.1f}" stroke="{color}" stroke-width="2.1" stroke-opacity="{seg_opacity:.2f}"/>'
                )
            for px, py in coords[:-1]:
                tail_parts.append(f'<circle class="sector-step-dot" cx="{px:.1f}" cy="{py:.1f}" r="2.8" fill="{color}"/>')
            x0, y0 = coords[-2]
            x1, y1 = coords[-1]
            dist = math.hypot(x1 - x0, y1 - y0)
            if dist > 0.5:
                trim = min(7.5, dist * 0.35)
                end_x = x1 - (x1 - x0) / dist * trim
                end_y = y1 - (y1 - y0) / dist * trim
                tail_parts.append(
                    f'<line class="sector-tail-arrow" x1="{x0:.1f}" y1="{y0:.1f}" '
                    f'x2="{end_x:.1f}" y2="{end_y:.1f}" stroke="{color}" stroke-width="2.6" '
                    f'marker-end="url(#{escape(marker_id)})"/>'
                )

        x_pt, y_pt = coords[-1]
        lx, ly, anchor = label_positions[idx]
        x_val = float(item["x"])
        y_val = float(item["y"])
        stock_count = int(item.get("stock_count") or 0)
        move_phrase = str(item.get("move") or "")
        latest_date = str(item.get("latest_date") or "")
        escaped_sector = escape(sector_name)
        action = f"sector|{escape(market)}|{escaped_sector}"
        series_groups.append(
            f'<g class="sector-series" role="button" tabindex="0" aria-label="{escaped_sector}" '
            f'data-sector="{escaped_sector}" '
            f'data-sector-action="{action}" '
            f'data-sector-quadrant="quadrant|{escape(market)}|{escape(quadrant)}" '
            f'data-quadrant="{escape(quadrant)}" '
            f'data-rs-ratio="{x_val:.1f}" '
            f'data-rs-momentum="{y_val:.1f}" '
            f'data-stock-count="{stock_count}" '
            f'data-move="{escape(move_phrase)}" '
            f'data-latest-date="{escape(latest_date)}">'
            f'<title>{escaped_sector} · {escape(quadrant.title())} · RS-Ratio {x_val:.1f} · RS-Momentum {y_val:.1f} · {stock_count} stocks</title>'
            f'{"".join(tail_parts)}'
            f'<circle class="sector-hit" cx="{x_pt:.1f}" cy="{y_pt:.1f}" r="14" fill="transparent"/>'
            f'<circle class="rrg-dot sector-point" cx="{x_pt:.1f}" cy="{y_pt:.1f}" r="5.5" fill="{color}"/>'
            f'<text class="rrg-label sector-point-label" x="{lx:.1f}" y="{ly:.1f}" text-anchor="{anchor}">{escaped_sector}</text>'
            '</g>'
        )

    labels = []
    for quadrant, lx, ly, anchor in (
        ("IMPROVING", left + 12, top + 20, "start"),
        ("LEADING", width - right - 12, top + 20, "end"),
        ("LAGGING", left + 12, height - bottom - 10, "start"),
        ("WEAKENING", width - right - 12, height - bottom - 10, "end"),
    ):
        quad_cls = quadrant.lower()
        labels.append(
            f'<text class="rrg-label rrg-quad-label quad-{quad_cls}" x="{lx}" y="{ly}" text-anchor="{anchor}" '
            f'role="button" tabindex="0" data-sector-action="quadrant|{escape(market)}|{quadrant}" '
            f'data-quadrant-label="{quadrant}">{quadrant.title()}</text>'
        )

    table_html = _sector_table_html(market, valid_items)
    return f"""
        <div class="rrg-chart-shell sector-rrg" data-sector-market="{escape(market)}">
          <div class="rrg-chart-title"><strong>{escape(title)}</strong><span>{escape(subtitle)} · center line = 100{escape(latest_text)}</span></div>
          <div class="sector-chart-wrap">
            <svg class="rrg-svg" viewBox="0 0 {width} {height}" role="group" aria-label="{escape(title)}">
              <defs>{''.join(marker_defs)}</defs>
              <rect class="rrg-quad-bg rrg-quad-improving" x="{left}" y="{top}" width="{max(0, x100 - left):.1f}" height="{max(0, y100 - top):.1f}"/>
              <rect class="rrg-quad-bg rrg-quad-leading" x="{x100:.1f}" y="{top}" width="{max(0, width - right - x100):.1f}" height="{max(0, y100 - top):.1f}"/>
              <rect class="rrg-quad-bg rrg-quad-lagging" x="{left}" y="{y100:.1f}" width="{max(0, x100 - left):.1f}" height="{max(0, height - bottom - y100):.1f}"/>
              <rect class="rrg-quad-bg rrg-quad-weakening" x="{x100:.1f}" y="{y100:.1f}" width="{max(0, width - right - x100):.1f}" height="{max(0, height - bottom - y100):.1f}"/>
              {''.join(grid_lines)}
              <line class="rrg-axis" x1="{left}" y1="{y100:.1f}" x2="{width - right}" y2="{y100:.1f}"/>
              <line class="rrg-axis" x1="{x100:.1f}" y1="{top}" x2="{x100:.1f}" y2="{height - bottom}"/>
              {''.join(labels)}
              <g class="sector-series-layer">{''.join(series_groups)}</g>
              <text class="rrg-legend" x="{left + plot_w / 2:.1f}" y="{height - 10}" text-anchor="middle">RS-Ratio</text>
              <text class="rrg-legend" x="{width - 12}" y="{top + plot_h / 2:.1f}" text-anchor="middle" transform="rotate(90 {width - 12} {top + plot_h / 2:.1f})">RS-Momentum</text>
            </svg>
            <div class="sector-tooltip" role="tooltip" hidden></div>
          </div>
          {table_html}
        </div>
"""


def _sector_rrg_items(chart: dict) -> list[dict]:
    raw_sectors = chart.get("sectors")
    sectors = [item for item in raw_sectors if isinstance(item, dict)] if isinstance(raw_sectors, list) else []

    items: list[dict] = []
    for index, item in enumerate(sectors, start=1):
        sector_name = str(item.get("sector") or "").strip()
        raw_series = item.get("series")
        if not sector_name or not isinstance(raw_series, list):
            continue
        series: list[tuple[float, float]] = []
        latest_date = ""
        for point in raw_series:
            if not isinstance(point, dict):
                continue
            x_num = _numeric(point.get("x"))
            y_num = _numeric(point.get("y"))
            if x_num is not None and y_num is not None and math.isfinite(x_num) and math.isfinite(y_num):
                series.append((x_num, y_num))
                if point.get("date"):
                    latest_date = str(point["date"])
        if not series:
            continue
        quadrant = str(item.get("quadrant") or "").upper()
        if quadrant not in _SECTOR_TABLE_QUADRANT_ORDER:
            x_latest, y_latest = series[-1]
            if x_latest >= 100 and y_latest >= 100:
                quadrant = "LEADING"
            elif x_latest < 100 and y_latest >= 100:
                quadrant = "IMPROVING"
            elif x_latest >= 100 and y_latest < 100:
                quadrant = "WEAKENING"
            else:
                quadrant = "LAGGING"
        raw_count = item.get("stock_count")
        try:
            rrg_count = int(raw_count) if raw_count is not None else 0
        except (TypeError, ValueError):
            rrg_count = 0
        stock_count = rrg_count
        items.append(
            {
                "symbol": str(index),
                "sector": sector_name,
                "quadrant": quadrant,
                "x": series[-1][0],
                "y": series[-1][1],
                "series": series,
                "latest_date": latest_date,
                "stock_count": stock_count,
                "move": _sector_rrg_move_phrase(quadrant, series),
            }
        )
    return items


def _sector_report_controls(
    charts: dict, rows: list[dict], markets: list[str], all_rows: list[dict] | None = None,
    *, stock_rrg_by_market: dict[str, list[dict]] | None = None,
    missing_benchmarks: list[str] = (),
) -> tuple[str, str, str]:
    if not isinstance(charts, dict):
        charts = {}
    sectors_by_market = defaultdict(set)
    symbol_counts: dict[tuple[str, str], set[str]] = defaultdict(set)
    for row in rows:
        if sector := _stock_sector(row):
            sectors_by_market[row["market"]].add(sector)
    for row in (all_rows if all_rows is not None else rows):
        if sector := _stock_sector(row):
            symbol = str(row.get("symbol") or "").strip().upper()
            if symbol:
                symbol_counts[(str(row.get("market") or ""), sector)].add(symbol)

    groups = []
    plots = []
    stock_markets = set(markets) | set(stock_rrg_by_market or {}) | set(missing_benchmarks)
    for market in sorted(stock_markets.intersection(BENCHMARKS)):
        raw_chart = charts.get(market)
        chart = raw_chart if isinstance(raw_chart, dict) else {}
        items = _sector_rrg_items(chart)
        for item in items:
            item["stock_count"] = max(len(symbol_counts.get((market, item["sector"]), set())), item["stock_count"])

        names = sectors_by_market[market] | {item["sector"] for item in items}
        options = [
            f'<option value="sector|{escape(market)}|{escape(name)}" data-stock-count="{len(symbol_counts.get((market, name), set()))}">{escape(name)}</option>'
            for name in sorted(names)
        ]
        chart_html = ""
        if items:
            options.extend(
                f'<option value="quadrant|{escape(market)}|{quadrant}">{quadrant.title()} sectors</option>'
                for quadrant in _RRG_QUADRANTS
            )
            benchmark = str(chart.get("benchmark") or "Benchmark")
            chart_html = _sector_rrg_chart_html(items, market, f"{market} Sector RRG", f"vs {benchmark}")
        elif market in missing_benchmarks:
            ticker = BENCHMARKS[market][0]
            chart_html = (
                f'<div class="rrg-chart-shell"><p class="rrg-chart-empty">{escape(market)} sector RRG unavailable: '
                f'benchmark {escape(ticker)} has no data in this scan</p></div>'
            )
        if stock_rrg_by_market is not None:
            stock_chart = _rrg_overview_chart_svg(
                [item for item in stock_rrg_by_market.get(market, []) if item.get("series")],
                market,
                f"Daily RRG Chart - {market}",
                "Detailed daily RRG for the selected market",
                stock_chart=True,
            )
            if chart_html or stock_chart:
                if not stock_chart:
                    stock_chart = (
                        f'<div class="rrg-chart-shell" data-stock-rrg-market="{escape(market)}">'
                        f'<div class="rrg-chart-title"><strong>Daily RRG Chart - {escape(market)}</strong></div>'
                        '<div class="rrg-chart-empty">Individual stock RRG data is unavailable for this report.</div></div>'
                    )
                plots.append(
                    f'<section class="stock-rrg-row" data-stock-rrg-section="{escape(market)}" '
                    f'aria-label="{escape(market)} RRG charts">{chart_html}{stock_chart}</section>'
                )
        elif chart_html:
            plots.append(chart_html)
        groups.append(f'<optgroup label="{escape(market)}">{"".join(options)}</optgroup>')

    if not groups:
        return "", "", ""
    control = (
        '<select id="sectorFilter" aria-label="Sector"><option value="all">All sectors</option>'
        + "".join(groups) + "</select>"
    )
    charts_html = (
        f'<section class="sector-rrg-grid" aria-label="Sector RRG Charts">{"".join(plots)}</section>'
        if plots
        else ""
    )
    status_card = '<div id="sectorStatusCard" class="sector-status-card" hidden aria-live="polite"></div>'
    return control, charts_html, status_card


def _rrg_market_overview_section(payload: dict, rows: list[dict], *, separate_stock_charts: bool = False) -> str:
    detail_items = _rrg_overview_items(rows)
    original_representatives = _rrg_market_representative_items(payload, detail_items)
    overview = payload.get("d1_market_overview")
    representative_items = original_representatives
    stockcharts_notes = ""
    if overview is not None:
        representative_items = _rrg_overview_items(overview["representatives"], include_unavailable=True)
        if unavailable := overview["unavailable"]:
            stockcharts_notes = (
                '<p class="filter-count">StockCharts unavailable for: ' + escape(", ".join(unavailable)) + "</p>"
            )
        if as_of := overview.get("stockcharts_as_of"):
            fetched_at = datetime.fromisoformat(as_of).strftime("%Y-%m-%d %H:%M UTC")
            stockcharts_notes += f'<p class="filter-count">StockCharts data as of {fetched_at}</p>'
    if not representative_items:
        return ""

    available = [item for item in representative_items if item.get("available", True)]
    representative_by_market = _rrg_items_by_market(representative_items)
    supportive = sum(1 for item in available if item["quadrant"] in {"LEADING", "IMPROVING"})
    risk = sum(1 for item in available if item["quadrant"] in {"WEAKENING", "LAGGING"})
    ratio = f"{supportive}:{risk}"
    status_cards = "\n".join(
        _rrg_market_status_card(market, market_items)
        for market, market_items in sorted(representative_by_market.items())
    )

    drawable_items = [item for item in available if _rrg_focus_drawable(item)]
    focus_hint = " Click a market or symbol to see only its trail." if drawable_items else ""
    all_chart = _rrg_overview_chart_svg(
        drawable_items,
        "all",
        "Market Representative RRG",
        "Fixed D1 representative trails",
        note_html=stockcharts_notes,
        interactive=True,
    )
    if not all_chart:
        all_chart = (
            '<div class="rrg-chart-shell" data-rrg-market="all">'
            '<div class="rrg-chart-empty">Representative RRG data is unavailable for this report.</div>'
            f'{stockcharts_notes}</div>'
        )
    charts = [all_chart]
    original_by_market = _rrg_items_by_market(original_representatives)
    for market, market_items in sorted(_rrg_items_by_market(detail_items).items()):
        if separate_stock_charts and market in BENCHMARKS:
            continue
        if market == "Crypto" and original_by_market.get(market):
            market_items = [item for item in original_by_market[market] if item.get("available", True)]
        market_chart = _rrg_overview_chart_svg(
            market_items,
            market,
            f"Daily RRG Chart - {market}",
            "Detailed daily RRG for the selected market",
            hidden=True,
        )
        if market_chart:
            charts.append(market_chart)

    marker_prefixes = {_rrg_marker_prefix("all")}
    marker_prefixes.update(_rrg_marker_prefix(item["market"]) for item in detail_items)
    marker_prefixes.update(_rrg_marker_prefix(f"sector-{market}") for market in BENCHMARKS)
    focus_number = 0
    for market, items in sorted(representative_by_market.items()):
        by_symbol = defaultdict(list)
        for item in items:
            if _rrg_focus_drawable(item):
                by_symbol[_rrg_symbol_focus_key(item)].append(item)
        market_key = f"market|{market}"
        focus_sets = [
            (key, symbol_items[0]["symbol"], symbol_items, market_key if len(by_symbol) == 1 else "")
            for key, symbol_items in by_symbol.items()
        ]
        if len(by_symbol) > 1:
            focus_sets.append((market_key, market, [item for group in by_symbol.values() for item in group], ""))
        for key, name, focus_items, alias in focus_sets:
            marker_prefix = f"rrg-focus-{focus_number}"
            while marker_prefix in marker_prefixes:
                focus_number += 1
                marker_prefix = f"rrg-focus-{focus_number}"
            focus_number += 1
            charts.append(_rrg_overview_chart_svg(
                focus_items, market, f"{name} RRG", "Fixed D1 representative trails", hidden=True,
                note_html=stockcharts_notes, focus_key=key, focus_alias=alias, marker_prefix=marker_prefix,
            ))

    return f"""
      <section class="rrg-overview">
        <div class="overview-head">
          <div>
            <h2>Market RRG Overview</h2>
            <p>Fixed D1 representatives show each market's current quadrant and observed movement.{focus_hint}</p>
          </div>
          <div class="overview-score">
            <div><strong>{len(representative_by_market)}</strong><span>Markets</span></div>
            <div><strong>{len(available)}</strong><span>Representative trails</span></div>
            <div><strong>{escape(ratio)}</strong><span>Support / risk</span></div>
          </div>
        </div>
        <div class="market-status-grid">{status_cards}</div>
        <div class="rrg-mode-row">
          <div id="rrgChartMode" class="filter-count" aria-live="polite">All markets: representative RRG trails</div>
          <button id="rrgShowAll" type="button" hidden>Show all markets</button>
        </div>
        {"".join(charts)}
      </section>
"""


def _rrg_overview_items(rows: list[dict], include_unavailable: bool = False) -> list[dict]:
    by_symbol: dict[tuple[str, str, str], dict] = {}
    valid_quadrants = {"LEADING", "IMPROVING", "WEAKENING", "LAGGING"}
    for row in rows:
        rrg = row.get("rrg") or {}
        intent = rrg.get("stock_intent") or {}
        quadrant = str(intent.get("quadrant") or "").upper()
        available = quadrant in valid_quadrants
        if not available and not include_unavailable:
            continue
        source_symbol = str(row.get("symbol") or "").strip()
        symbol = str(row.get("display_symbol") or source_symbol).strip()
        if not source_symbol or not symbol:
            continue
        item = {
            "symbol": symbol,
            "source_symbol": source_symbol,
            "market": str(row.get("market") or "Unknown"),
            "timeframe": str(row.get("timeframe") or ""),
            "setup": str(row.get("setup") or ""),
            "status": str((row.get("evidence") or {}).get("status") or ""),
            "score": _score_value(row) or 0.0,
            "quadrant": quadrant if available else "UNAVAILABLE",
            "available": available,
            "x": _numeric((rrg.get("latest") or {}).get("x")) or _numeric(intent.get("x")) or 0.0,
            "y": _numeric((rrg.get("latest") or {}).get("y")) or _numeric(intent.get("y")) or 0.0,
            "dx": _numeric(intent.get("dx1")) or 0.0,
            "dy": _numeric(intent.get("dy1")) or 0.0,
            "series": _rrg_overview_series(rrg, intent) if available else [],
            "latest_date": _rrg_latest_date(rrg) if available else "",
        }
        key = (item["timeframe"], item["market"], source_symbol)
        if key not in by_symbol or _rrg_overview_rank(item) > _rrg_overview_rank(by_symbol[key]):
            by_symbol[key] = item
    return list(by_symbol.values())


def _rrg_market_representative_items(payload: dict, fallback_items: list[dict]) -> list[dict]:
    representatives = (payload.get("rrg_reference") or {}).get("market_representatives") or []
    items = _rrg_overview_items(representatives, include_unavailable=True)
    if items:
        return sorted(items, key=lambda item: (str(item.get("market") or ""), str(item.get("symbol") or "")))
    by_market = _rrg_items_by_market(fallback_items)
    return [
        sorted(market_items, key=_rrg_overview_rank, reverse=True)[0]
        for _market, market_items in sorted(by_market.items())
        if market_items
    ]


def _rrg_items_by_market(items: list[dict]) -> dict[str, list[dict]]:
    by_market: dict[str, list[dict]] = defaultdict(list)
    for item in items:
        by_market[str(item.get("market") or "Unknown")].append(item)
    return by_market


def _rrg_overview_rank(item: dict) -> tuple[float, float, float]:
    quadrant_bonus = {
        "LEADING": 4.0,
        "IMPROVING": 3.0,
        "WEAKENING": 2.0,
        "LAGGING": 1.0,
    }.get(str(item.get("quadrant")), 0.0)
    return (
        quadrant_bonus,
        float(item.get("dy") or 0.0) + float(item.get("dx") or 0.0),
        float(item.get("score") or 0.0),
    )


def _rrg_overview_series(rrg: dict, intent: dict) -> list[tuple[float, float]]:
    series = []
    for point in rrg.get("rrg_series") or rrg.get("series") or []:
        x = _numeric((point or {}).get("x"))
        y = _numeric((point or {}).get("y"))
        if x is not None and y is not None:
            series.append((x, y))
    if len(series) >= 2:
        return series[-10:]

    latest = rrg.get("latest") or {}
    x = _numeric(latest.get("x")) or _numeric(intent.get("x"))
    y = _numeric(latest.get("y")) or _numeric(intent.get("y"))
    dx = _numeric(intent.get("dx1")) or 0.0
    dy = _numeric(intent.get("dy1")) or 0.0
    if x is None or y is None:
        return []
    if dx or dy:
        return [(x - dx, y - dy), (x, y)]
    return [(x, y)]


def _rrg_overview_chart_svg(
    items: list[dict], market: str = "all", title: str = "Daily RRG Chart",
    subtitle: str = "Tail: older -> current", hidden: bool = False, *,
    sector_chart: bool = False, note_html: str = "", stock_chart: bool = False,
    interactive: bool = False, focus_key: str = "", focus_alias: str = "", marker_prefix: str = "",
) -> str:
    points = [point for item in items for point in item.get("series", [])]
    if not points:
        return ""

    xs = [float(point[0]) for point in points] + [100.0]
    ys = [float(point[1]) for point in points] + [100.0]
    axis_bounds = _rrg_focus_axis_bounds if focus_key else _rrg_axis_bounds
    x_min, x_max = axis_bounds(xs)
    y_min, y_max = axis_bounds(ys)
    width, height, left = (480, 320, 46) if sector_chart else (1000, 560, 72)
    right = 38
    top = 44
    bottom = 58
    plot_w = width - left - right
    plot_h = height - top - bottom

    def sx(value: float) -> float:
        return left + (value - x_min) / (x_max - x_min) * plot_w

    def sy(value: float) -> float:
        return top + (y_max - value) / (y_max - y_min) * plot_h

    x100 = sx(100.0)
    y100 = sy(100.0)
    grid_lines = []
    x_ticks = _rrg_focus_ticks(x_min, x_max) if focus_key else [
        (value, _fmt(value)) for value in
        ((x_min, 100, x_max) if sector_chart else _rrg_tick_values(x_min, x_max))
    ]
    y_ticks = _rrg_focus_ticks(y_min, y_max) if focus_key else [
        (value, _fmt(value)) for value in
        ((y_min, 100, y_max) if sector_chart else _rrg_tick_values(y_min, y_max))
    ]
    for value, label in x_ticks:
        x = sx(value)
        grid_lines.append(f'<line class="rrg-gridline" x1="{x:.1f}" y1="{top}" x2="{x:.1f}" y2="{height - bottom}"/>')
        grid_lines.append(f'<text class="rrg-small-label" x="{x:.1f}" y="{height - 24}" text-anchor="middle">{label}</text>')
    for value, label in y_ticks:
        y = sy(value)
        grid_lines.append(f'<line class="rrg-gridline" x1="{left}" y1="{y:.1f}" x2="{width - right}" y2="{y:.1f}"/>')
        grid_lines.append(
            f'<text class="rrg-small-label" x="{left - 6}" y="{y + 4:.1f}" text-anchor="end">{label}</text>'
        )

    latest_dates = sorted({str(item.get("latest_date")) for item in items if item.get("latest_date")})
    latest_text = f" · Latest RRG row: {latest_dates[-1]}" if latest_dates else ""
    sorted_items = sorted(items, key=_rrg_overview_rank, reverse=True)
    label_symbols = {str(item.get("symbol")) for item in sorted_items[:24]}
    marker_prefix = marker_prefix or _rrg_marker_prefix(f"sector-{market}" if sector_chart else market)
    marker_defs = []
    paths = []
    for index, item in enumerate(sorted_items):
        series = item.get("series") or [(item.get("x", 100.0), item.get("y", 100.0))]
        if not series:
            continue
        color = _rrg_quadrant_color(str(item.get("quadrant")))
        coords = [(sx(float(x)), sy(float(y))) for x, y in series]
        x, y = coords[-1]
        symbol = str(item.get("symbol"))
        clickable = interactive and _rrg_focus_drawable(item)
        if clickable:
            paths.append(
                f'<g role="button" tabindex="0" aria-label="Show only {escape(symbol)}" '
                f'{_rrg_focus_control_attrs(_rrg_symbol_focus_key(item), symbol)}>'
                f'<circle class="rrg-focus-hit" cx="{x:.1f}" cy="{y:.1f}" r="14" fill="transparent"/>'
            )
        marker_id = f"{marker_prefix}-arrow-{index}"
        marker_defs.append(
            f'<marker id="{escape(marker_id)}" viewBox="0 0 10 10" refX="8.5" refY="5" '
            'markerWidth="7.2" markerHeight="7.2" orient="auto-start-reverse">'
            f'<path class="rrg-arrow-head" d="M 0 0 L 10 5 L 0 10 z" style="color:{color}"></path>'
            '</marker>'
        )
        history_coords = coords[:-1]
        if len(history_coords) >= 2:
            history_path = " ".join(
                f"{'M' if point_index == 0 else 'L'} {x:.1f} {y:.1f}"
                for point_index, (x, y) in enumerate(history_coords)
            )
            paths.append(
                f'<path class="rrg-tail rrg-history-tail" d="{history_path}" stroke="{color}">'
                f'<title>{escape(str(item.get("symbol")))} historical RRG tail</title></path>'
            )
        if focus_key:
            paths.extend(
                f'<circle class="rrg-history-dot" cx="{past_x:.1f}" cy="{past_y:.1f}" r="3" fill="{color}"/>'
                for past_x, past_y in history_coords
            )
        if not sector_chart:
            paths.append(
                f'<circle class="rrg-dot" cx="{x:.1f}" cy="{y:.1f}" r="5.6" fill="{color}">'
                f'<title>{escape(symbol)} current</title></circle>'
            )
        if len(coords) >= 2:
            start_x, start_y = coords[-2]
            arrow_path = f"M {start_x:.1f} {start_y:.1f} L {x:.1f} {y:.1f}"
            paths.append(
                f'<path class="rrg-tail rrg-direction-head" d="{arrow_path}" stroke="{color}" '
                f'marker-end="url(#{escape(marker_id)})">'
                f'<title>{escape(symbol)} direction: previous to current</title></path>'
            )
        if sector_chart:
            name = escape(item["sector"])
            quadrant = escape(item["quadrant"])
            action = f"sector|{escape(market)}|{name}"
            x_value, y_value = series[-1]
            paths.append(
                f'<g role="button" tabindex="0" aria-label="{name}" data-sector-action="{action}" '
                f'data-sector-quadrant="quadrant|{escape(market)}|{quadrant}">'
                f'<title>{name} · {quadrant.title()} · {x_value:.2f}, {y_value:.2f} · {escape(item["latest_date"])}</title>'
                f'<circle cx="{x:.1f}" cy="{y:.1f}" r="12" fill="transparent"/>'
                f'<circle class="rrg-dot" cx="{x:.1f}" cy="{y:.1f}" r="7.5" fill="{color}"/>'
                f'<text class="rrg-label" x="{x + 9:.1f}" y="{y - 7:.1f}">{escape(symbol)}</text></g>'
            )
        elif symbol in label_symbols:
            label_x = min(width - right - 4, x + 8)
            label_y = max(top + 12, y - 8)
            paths.append(f'<text class="rrg-label" x="{label_x:.1f}" y="{label_y:.1f}">{escape(symbol)}</text>')
        if clickable:
            paths.append('</g>')

    hidden_attr = " hidden" if hidden else ""
    shell = f'data-rrg-market="{escape(market)}"'
    shell_class = "rrg-chart-shell"
    legend = ""
    svg_role = 'role="img" aria-label="Daily RRG overview chart"'
    axis_prefix = "JdK "
    if interactive:
        svg_role = 'role="group" aria-label="Daily RRG overview chart"'
    if focus_key:
        shell = f'data-rrg-focus-shell="{escape(focus_key)}"'
        if focus_alias:
            shell += f' data-rrg-focus-alias="{escape(focus_alias)}"'
        svg_role = f'role="img" aria-label="{escape(title)}"'
    if stock_chart:
        shell = f'data-stock-rrg-market="{escape(market)}"'
        svg_role = f'role="img" aria-label="{escape(title)}"'
    if sector_chart:
        shell = f'data-sector-market="{escape(market)}"'
        shell_class += " sector-rrg"
        svg_role = f'role="group" aria-label="{escape(title)}"'
        axis_prefix = ""
        buttons = "".join(
            f'<button type="button" data-sector-action="sector|{escape(market)}|{escape(item["sector"])}">'
            f'{escape(item["symbol"])} · {escape(item["sector"])}</button>'
            for item in items
        )
        legend = f'<div class="sector-legend">{buttons}</div>'
    labels = []
    for quadrant, x, y, anchor in (
        ("IMPROVING", left + 12, top + 22, "start"),
        ("LEADING", width - right - 12, top + 22, "end"),
        ("LAGGING", left + 12, height - bottom - 12, "start"),
        ("WEAKENING", width - right - 12, height - bottom - 12, "end"),
    ):
        action = ""
        if sector_chart:
            action = f' role="button" tabindex="0" data-sector-action="quadrant|{escape(market)}|{quadrant}"'
        label = quadrant.title() if sector_chart else quadrant
        labels.append(
            f'<text class="rrg-label" x="{x}" y="{y}" text-anchor="{anchor}"{action}>{label}</text>'
        )
    return f"""
        <div class="{shell_class}" {shell}{hidden_attr}>
          <div class="rrg-chart-title"><strong>{escape(title)}</strong><span>{escape(subtitle)} · center line = 100{escape(latest_text)}</span></div>
          <svg class="rrg-svg" viewBox="0 0 {width} {height}" {svg_role}>
            <defs>{''.join(marker_defs)}</defs>
            <rect x="{left}" y="{top}" width="{max(0, x100 - left):.1f}" height="{max(0, y100 - top):.1f}" fill="#123251" opacity=".54"/>
            <rect x="{x100:.1f}" y="{top}" width="{max(0, width - right - x100):.1f}" height="{max(0, y100 - top):.1f}" fill="#12391f" opacity=".58"/>
            <rect x="{left}" y="{y100:.1f}" width="{max(0, x100 - left):.1f}" height="{max(0, height - bottom - y100):.1f}" fill="#3b1518" opacity=".58"/>
            <rect x="{x100:.1f}" y="{y100:.1f}" width="{max(0, width - right - x100):.1f}" height="{max(0, height - bottom - y100):.1f}" fill="#3a240d" opacity=".58"/>
            {''.join(grid_lines)}
            <line class="rrg-axis" x1="{left}" y1="{y100:.1f}" x2="{width - right}" y2="{y100:.1f}"/>
            <line class="rrg-axis" x1="{x100:.1f}" y1="{top}" x2="{x100:.1f}" y2="{height - bottom}"/>
            {''.join(paths)}
            {''.join(labels)}
            <text class="rrg-legend" x="{left}" y="{height - 8}">{axis_prefix}RS-Ratio</text>
            <text class="rrg-legend" x="{width - 12}" y="{top}" transform="rotate(90 {width - 12} {top})">{axis_prefix}RS-Momentum</text>
          </svg>
          {legend}{note_html}
        </div>
"""


def _rrg_marker_prefix(market: str) -> str:
    safe = "".join(ch.lower() if ch.isalnum() else "-" for ch in str(market))
    return f"rrg-{safe.strip('-') or 'all'}"


def _rrg_focus_axis_bounds(values: list[float]) -> tuple[float, float]:
    low, high = min(values), max(values)
    span = high - low
    padding = max(span * 0.05, (0.2 - span) / 2)
    return low - padding, high + padding


def _rrg_focus_ticks(low: float, high: float) -> list[tuple[float, str]]:
    exponent = min(2, math.floor(math.log10((high - low) / 3)))
    scale = 10.0 ** exponent
    for multiplier in (5, 2.5, 2, 1, 0.5):
        step = multiplier * scale
        if step > 100:
            continue
        first = math.ceil((low - 100) / step - 1e-9)
        last = math.floor((high - 100) / step + 1e-9)
        if last - first >= 3:
            break

    # Keep 100 on the grid even when a very wide axis needs more than eight ticks at step 100.
    first = max(first, min(-3, last - 7))
    last = min(last, first + 7)
    decimals = max(0, -exponent + (multiplier in (2.5, 0.5)))
    labels = [f"{100 + index * step:.{decimals}f}" for index in range(first, last + 1)]
    return [(float(label), label) for label in labels]


def _rrg_axis_bounds(values: list[float]) -> tuple[float, float]:
    low = min(values)
    high = max(values)
    low = min(low, 96.0)
    high = max(high, 104.0)
    padding = max((high - low) * 0.14, 0.8)
    return low - padding, high + padding


def _rrg_tick_values(low: float, high: float) -> list[float]:
    start = int(low)
    end = int(high) + 1
    return [float(value) for value in range(start, end + 1) if value % 2 == 0]


def _rrg_quadrant_color(quadrant: str) -> str:
    return {
        "LEADING": "#22c55e",
        "IMPROVING": "#38bdf8",
        "WEAKENING": "#f97316",
        "LAGGING": "#ef4444",
    }.get(quadrant, "#cbd5e1")


def _rrg_latest_date(rrg: dict) -> str:
    for point in reversed(rrg.get("rrg_series") or rrg.get("series") or []):
        for key in ("end", "date", "start"):
            value = (point or {}).get(key)
            if value:
                return str(value)
    latest = rrg.get("latest") or {}
    for key in ("end", "date", "start"):
        value = latest.get(key)
        if value:
            return str(value)
    return ""


def _rrg_market_status(items: list[dict]) -> str:
    available = [
        item
        for item in items
        if item.get("available", True) and item.get("quadrant") != "UNAVAILABLE"
    ]
    if not available:
        return "UNAVAILABLE"
    if len(available) < len(items):
        return "PARTIAL"
    quadrants = {str(item.get("quadrant") or "") for item in available}
    return next(iter(quadrants)) if len(quadrants) == 1 else "MIXED"


def _rrg_direction_arrow(item: dict) -> str:
    if not item.get("available", True):
        return "—"
    dx = float(item.get("dx") or 0.0)
    dy = float(item.get("dy") or 0.0)
    if dx >= 0 and dy > 0:
        return "↗"
    if dx < 0 and dy >= 0:
        return "↖"
    if dx > 0 and dy <= 0:
        return "↘"
    if dx <= 0 and dy < 0:
        return "↙"
    return "→"


def _rrg_focus_drawable(item: dict) -> bool:
    series = item.get("series")
    return bool(item.get("available", True) and series and all(
        math.isfinite(x) and math.isfinite(y) for x, y in series
    ))


def _rrg_symbol_focus_key(item: dict) -> str:
    return f'symbol|{item["market"]}|{item["source_symbol"]}'


def _rrg_focus_control_attrs(key: str, name: str) -> str:
    return f'data-rrg-focus="{escape(key)}" data-rrg-focus-name="{escape(name)}"'


def _rrg_market_status_card(market: str, items: list[dict]) -> str:
    status = _rrg_market_status(items)
    symbol_rows = []
    for item in items:
        quadrant = str(item.get("quadrant") or "UNAVAILABLE")
        if item.get("available", True):
            coordinates = f"RS {_fmt(item.get('x'))} · Mom {_fmt(item.get('y'))}"
            movement = f"{_rrg_direction_arrow(item)} dx {_fmt(item.get('dx'))} / dy {_fmt(item.get('dy'))}"
        else:
            coordinates = "RRG data unavailable"
            movement = "—"
        name = str(item.get("symbol") or "")
        content = (
            f'<span class="market-status-symbol-line"><b>{escape(name)}</b><span>{escape(quadrant.title())}</span></span>'
            f'<span class="market-status-symbol-line"><span>{escape(coordinates)}</span><em>{escape(movement)}</em></span>'
        )
        if _rrg_focus_drawable(item):
            attrs = _rrg_focus_control_attrs(_rrg_symbol_focus_key(item), name)
            symbol_rows.append(
                f'<button type="button" class="market-status-symbol" {attrs} aria-pressed="false">{content}</button>'
            )
        else:
            symbol_rows.append(f'<div class="market-status-symbol">{content}</div>')
    market_name = f'<strong>{escape(market)}</strong>'
    if any(_rrg_focus_drawable(item) for item in items):
        attrs = _rrg_focus_control_attrs(f"market|{market}", market)
        market_name = f'<button type="button" {attrs} aria-pressed="false">{market_name}</button>'
    return (
        f'<article class="market-status-card status-{escape(status.lower())}" data-market-status="{escape(status)}">'
        f'<div class="market-status-head">{market_name}<span>{escape(status.title())}</span></div>'
        f'<div class="market-status-symbols">{"".join(symbol_rows)}</div>'
        '</article>'
    )


def _coverage_section(
    scanned_by_market: dict[str, list[str]], data_errors_by_market: dict[str, int], exness_stocks: dict | None = None,
) -> str:
    total = sum(len(symbols) for symbols in scanned_by_market.values())
    markets = []
    for market, symbols in sorted(scanned_by_market.items()):
        symbol_text = "".join(f'<span class="symbol-chip">{escape(symbol)}</span>' for symbol in symbols)
        data_errors = data_errors_by_market.get(market, 0)
        data_error_text = ""
        if data_errors:
            data_error_text = f'<div class="data-errors">Data unavailable for {data_errors} symbol(s) from this provider.</div>'
        catalogue_note = ""
        if market == "US stock" and exness_stocks:
            updated = (exness_stocks.get("article_updated_at") or "unknown")[:10]
            catalogue_note = (
                f'<p class="section-note">Exness stock list: {exness_stocks["count"]} symbols '
                f'(updated {escape(updated)}, source {escape(exness_stocks["source"])})</p>'
            )
        markets.append(
            f"""<div class="coverage-market" data-filterable="true" data-status="coverage" data-timeframe="" data-market="{escape(market)}" data-technique="" data-setup="" data-symbols="{escape(" ".join(symbols) + " " + market)}">
  <h3>{escape(market)} ({len(symbols)})</h3>
  {catalogue_note}
  <div class="symbols">{symbol_text}</div>
  {data_error_text}
</div>"""
        )
    return f"""<details id="coverageSection" class="coverage">
  <summary>Scanned Universe ({total} symbols)</summary>
  <div class="coverage-grid">
    {"".join(markets)}
  </div>
</details>"""


def _scanned_symbols_by_market(rows: list[dict]) -> dict[str, list[str]]:
    grouped: dict[str, list[str]] = defaultdict(list)
    for row in rows:
        grouped[row.get("market", "unknown")].append(row.get("symbol", "unknown"))
    return {market: sorted(set(symbols)) for market, symbols in sorted(grouped.items())}


def _setups_in_rows(rows: list[dict]) -> list[str]:
    setups = sorted({str(row.get("setup", "all")) for row in rows if row.get("setup")})
    return [setup for setup in setups if setup != "all"]


def _techniques_in_rows(rows: list[dict]) -> list[str]:
    return sorted({str(row.get("technique", "unknown")) for row in rows if row.get("technique")})


def _timeframes_in_rows(rows: list[dict], payload: dict) -> list[str]:
    fallback = str(payload.get("timeframe") or payload.get("config", {}).get("timeframe", "D1"))
    timeframes = sorted({str(row.get("timeframe", fallback)) for row in rows if row.get("timeframe", fallback)})
    return timeframes or [fallback]


def _data_errors_by_market(rejected: list[dict]) -> dict[str, int]:
    grouped: dict[str, set[str]] = defaultdict(set)
    for row in rejected:
        if row.get("evidence", {}).get("status") == "data_error":
            grouped[row.get("market", "unknown")].add(row.get("symbol", "unknown"))
    return {market: len(symbols) for market, symbols in sorted(grouped.items())}


def _display_setup(row: dict) -> str:
    technique = str(row.get("technique", ""))
    setup = str(row.get("setup", "all"))
    if technique == "minervini-vcp":
        if setup == "vcp-1c":
            return "VCP 1C"
        if setup == "vcp-2c":
            return "VCP 2C"
        if setup == "vcp-3c":
            return "VCP 3C"
        return "Original VCP"
    if technique == "experimental-ema21-compression" or setup == "compression":
        return "Compression"
    if setup == "vcp" and technique == "nhathoai":
        return "NH VCP"
    if setup and setup != "all":
        return setup.upper()
    return technique or "unknown"


def _direction_from_evidence(evidence: dict) -> str:
    lines = evidence.get("reasons", []) + evidence.get("failures", [])
    direction = _line_value(lines, "Direction:")
    if direction:
        normalized = direction.strip().lower()
        if normalized in {"long", "short"}:
            return normalized
    status = str(evidence.get("status", "")).lower()
    if "_long" in status:
        return "long"
    if "_short" in status:
        return "short"
    return ""


def _clean_evidence_lines(lines: list[str]) -> list[str]:
    cleaned = []
    skip_prefixes = (
        "Pattern:",
        "Direction:",
        "Status:",
        "Score:",
        "Reason:",
        "Manual review note:",
    )
    for line in lines:
        stripped = str(line).strip()
        if not stripped or stripped.startswith(skip_prefixes):
            continue
        if stripped.startswith("- "):
            stripped = stripped[2:].strip()
        cleaned.append(stripped)
    return cleaned


def _line_value(lines: list[str], prefix: str) -> str | None:
    for line in lines:
        stripped = str(line).strip()
        if stripped.startswith(prefix):
            return stripped.removeprefix(prefix).strip()
    return None


def _near_match_score(evidence: dict) -> float:
    reasons = evidence.get("reasons", [])
    failures = evidence.get("failures", [])
    distance = evidence.get("distance_to_pivot_pct")
    proximity_bonus = 0.0
    if isinstance(distance, int | float):
        proximity_bonus = max(0.0, 10 - abs(distance))
    return len(reasons) * 10 - len(failures) * 5 + proximity_bonus


def _relative_path(path: str, report_dir: Path) -> str:
    if not path:
        return ""
    path_obj = Path(path)
    if path_obj.is_absolute():
        return relpath(path_obj, report_dir.resolve())
    resolved = path_obj.resolve()
    if resolved.exists():
        return relpath(resolved, report_dir.resolve())
    try:
        return str(resolved.relative_to(report_dir.resolve()))
    except ValueError:
        return path


def _chart_sources(path: str, report_dir: Path) -> tuple[str, str]:
    full_src = escape(_relative_path(path, report_dir))
    preview_path = _preview_path(path)
    if preview_path is not None and preview_path.exists():
        preview_src = escape(_relative_path(str(preview_path), report_dir))
        return (full_src if Path(path).is_file() else preview_src), preview_src
    return full_src, full_src


def _preview_path(path: str) -> Path | None:
    if not path or Path(path).parent.name == "preview":
        return None
    path_obj = Path(path)
    return path_obj.parent / "preview" / path_obj.name


def _fmt(value: object, suffix: str = "") -> str:
    if value is None:
        return "n/a"
    if isinstance(value, float):
        return f"{value:.2f}{suffix}"
    return f"{value}{suffix}"
