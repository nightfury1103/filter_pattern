from __future__ import annotations

import json
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest

from filter_pattern.cli import main
from filter_pattern.report import PAGE_CARD_COUNT, result_payload, validate_published_site, write_html_payload
from tests.test_report_chart import _candidate


def _fixture() -> dict:
    markets = ("US stock", "Vietnam stock", "Crypto", "Commodity", "Forex")

    def rows(prefix, status, count):
        values = []
        for i in range(count):
            market = markets[i % len(markets)]
            symbol = "AAPL" if i == 0 else f"{prefix}{i}"
            item = _candidate(symbol, ("bb", "dd", "irb")[i % 3], 77 + i % 24, status)
            item.update(
                market=market, sector="Information Technology" if market == "US stock" else "Technology",
                timeframe=("D1", "H4")[i % 2], technique=("nhathoai", "minervini-vcp")[i % 2],
                watchlist_change=("NEW", "UNCHANGED", "IMPROVED")[i % 3], previous_score=85,
                tradingview_symbol=f"TEST:{symbol}<&",
            )
            item["evidence"]["reasons"] = ["Direction: Short" if i % 2 else "Direction: Long"]
            item["ema_filter"] = {"side": "below" if i % 2 else "above"}
            values.append(item)
        return values

    candidates = rows("C", "WAITING", 18)
    # Across-market symbol collision plus equal-score tie in the winning status.
    candidates[5]["symbol"] = "AAPL"
    candidates[5]["evidence"]["score"] = candidates[0]["evidence"]["score"]
    candidates[5]["market"] = "Vietnam stock"
    rejected = rows("N", "not_configured", 18)
    payload = result_payload(candidates, rejected, {"timeframe": "D1"})
    payload["near_matches"] = rows("NEAR", "FAILED", 18)
    payload["review_setups"] = rows("REVIEW", "FAILED", 310)
    payload["watchlist_dropped"] = rows("DROP", "WAITING", 18)
    for item in payload["watchlist_dropped"]:
        item["watchlist_change"] = "DROPPED"
    payload["sector_rrg"] = {
        "US stock": {
            "benchmark": "SPY",
            "sectors": [{
                "sector": "Information Technology", "quadrant": "LEADING", "stock_count": 3,
                "series": [{"date": "2026-06-01", "x": 101.0, "y": 101.2}],
            }],
        },
    }
    return payload


class _ReportMarkup(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.items = []
        self.options = {}
        self.quadrants = {}
        self.select = None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if attrs.get("data-filterable") == "true":
            dataset = {key[5:]: value for key, value in attrs.items() if key.startswith("data-")}
            if "ema-side" in dataset:
                dataset["emaSide"] = dataset.pop("ema-side")
            self.items.append({"dataset": dataset, "isCard": tag == "article"})
        if tag == "select":
            self.select = attrs["id"]
            self.options[self.select] = []
        if tag == "option" and self.select:
            self.options[self.select].append(attrs.get("value", ""))
        if "data-sector-quadrant" in attrs:
            key = attrs["data-sector-quadrant"]
            self.quadrants.setdefault(key, []).append(attrs["data-sector-action"])

    def handle_endtag(self, tag):
        if tag == "select":
            self.select = None


def _read_index(html):
    return json.loads(re.search(r'<script type="application/json" id="cardPageIndex">(.*?)</script>', html).group(1))


def test_paged_matching_matches_inline_for_every_filter_option(tmp_path):
    payload = _fixture()
    inline_html = write_html_payload(payload, tmp_path / "inline.html").read_text()
    paged_html = write_html_payload(payload, tmp_path / "index.html", paged=True).read_text()
    inline, paged = _ReportMarkup(inline_html), _ReportMarkup(paged_html)
    assert paged.options == inline.options
    assert inline.quadrants
    assert set(item["dataset"]["status"] for item in inline.items) == {
        "coverage", "qualified", "near", "warning", "review", "dropped", "not_configured"
    }
    keys = {
        "timeframeFilter": "timeframe", "marketFilter": "market", "sectorFilter": "sector",
        "brokerFilter": "broker", "statusFilter": "status", "techniqueFilter": "technique",
        "setupFilter": "setup", "directionFilter": "direction", "changeFilter": "change",
        "scoreFilter": "minimumScore", "dedupFilter": "dedupMode",
    }
    defaults = {**dict.fromkeys(keys.values(), "all"), "text": "", "minimumScore": 0, "dedupMode": "off"}
    cases = [
        {keys[control]: int(value) if control == "scoreFilter" else value}
        for control, values in inline.options.items() for value in values if value
    ]
    cases.extend([
        {"text": "aapl"}, {"text": "test:aapl<&"}, {"text": "technology"}, {"text": "no match"},
        {"text": "review", "direction": "short", "minimumScore": 85, "dedupMode": "symbol"},
        {"status": "coverage", "timeframe": "H4", "broker": "exness", "minimumScore": 95},
        {"status": "qualified", "market": "US stock", "broker": "exness", "change": "NEW"},
        {"text": "aapl", "dedupMode": "symbol"},
        {"sector": next(iter(inline.quadrants)), "status": "review", "setup": "bb"},
    ])
    functions = ("recordFromElement", "pagedRecords", "dedupRank", "isBetterDedupCard", "matchRecords")
    script = "\n".join(re.search(rf"    function {name}\(.*?\n    }}", paged_html, re.S).group()
                       for name in functions)
    script += """
const assert = require('node:assert/strict');
const fs = require('node:fs');
const {baseline, initial, index, cases, defaults, quadrants} = JSON.parse(fs.readFileSync(0, 'utf8'));
const element = row => ({dataset: row.dataset, classList: {contains: () => row.isCard}});
const coverageSection = {querySelectorAll: () => initial.filter(row => !row.isCard).map(element)};
const sections = new Map();
for (const row of initial.filter(row => row.isCard)) {
  const key = row.dataset.status;
  if (!sections.has(key)) sections.set(key, []);
  sections.get(key).push(element(row));
}
const document = {querySelectorAll: () => Array.from(sections, ([key, children]) => ({
  dataset: {cardSection: key}, querySelector: () => ({children})
}))};
const inline = baseline.map(row => recordFromElement(element(row)));
const paged = pagedRecords(index);
assert.equal(paged.length, inline.length);
for (let i = 0; i < inline.length; ++i) {
  inline[i].id = paged[i].id = i;
  for (const key of index.keys) {
    assert.equal(paged[i].dataset[key], inline[i].dataset[key] || '');
    if (paged[i].element) assert.equal(paged[i].element.dataset[key] || '', inline[i].dataset[key] || '');
  }
}
const sectors = new Map(Object.entries(quadrants).map(([key, values]) => [key, new Set(values)]));
function summarize(records, filters) {
  const {visible, visibleResults, sectionCounts, shownStockCount, filtersActive} = matchRecords(records, filters, sectors);
  return {ids: visible.map(row => row.id), visibleResults, sectionCounts, shownStockCount, filtersActive};
}
for (const input of [{}, ...cases]) {
  const filters = {...defaults, ...input};
  assert.deepEqual(summarize(paged, filters), summarize(inline, filters), JSON.stringify(filters));
}
const one = summarize(paged, {...defaults, status: 'qualified', text: 'aapl', dedupMode: 'symbol'});
assert.equal(one.visibleResults, 1);
assert.equal(one.sectionCounts.get('qualified'), 1);
assert.equal(one.shownStockCount, 1);
assert.equal(paged[one.ids[0]].dataset.market, 'US stock');
const coverage = summarize(paged, {...defaults, status: 'coverage', timeframe: 'H4', minimumScore: 95});
assert.equal(coverage.visibleResults, 0);
assert.equal(coverage.ids.length, 5);
"""
    node = shutil.which("node") or str(Path.home() / ".local/bin/node")
    result = subprocess.run(
        [node, "-e", script], text=True, capture_output=True, timeout=20,
        input=json.dumps({
            "baseline": inline.items, "initial": paged.items, "index": _read_index(paged_html),
            "cases": cases, "defaults": defaults, "quadrants": inline.quadrants,
        }),
    )
    assert result.returncode == 0, result.stderr


def test_fragments_round_trip_and_offline_matches_default(tmp_path):
    payload = _fixture()
    chart = tmp_path / "charts" / "preview" / "sample.jpg"
    chart.parent.mkdir(parents=True)
    chart.write_bytes(b"image")
    for row in (payload["candidates"][0], payload["review_setups"][-1]):
        row["chart_path"] = str(chart)
    inline = write_html_payload(payload, tmp_path / "inline.html").read_text()
    paged = write_html_payload(payload, tmp_path / "index.html", paged=True).read_text()
    assert 'id="cardPageIndex"' not in inline
    assert 'src="charts/preview/sample.jpg"' in paged
    assert 'loading="eager" fetchpriority="high"' in paged
    assert paged.count("<noscript>") == 1
    assert 'location.replace("index.offline.html")' in paged
    assert (tmp_path / "index.offline.html").read_text() == inline
    expected = re.findall(r'<article class="[^"]*result-card[^"]*"[^>]*>.*?</article>', inline, re.S)
    index = _read_index(paged)
    fragment_cards = [card for name in index["fragments"] for card in json.loads((tmp_path / name).read_text())]
    assert len(index["fragments"]) >= 2
    assert fragment_cards == [
        re.sub(r'<noscript><img [^>]*></noscript>', '', card)
        for record, card in zip(
            (r for r in index["records"] if index["dictionaries"]["section"][r[0]]),
            expected, strict=True,
        )
        if record[1] >= 0
    ]
    assert len(_ReportMarkup(paged).items) == 5 + 6 * PAGE_CARD_COUNT
    assert any("data-lazy-details" in card for card in fragment_cards)
    assert validate_published_site(tmp_path)["checked_assets"] == 1


def test_validate_site_checks_fragments_and_fragment_only_assets(tmp_path):
    payload = _fixture()
    asset = tmp_path / "charts" / "only-in-fragment.jpg"
    asset.parent.mkdir()
    asset.write_bytes(b"image")
    payload["review_setups"][-1]["chart_path"] = str(asset)
    html = write_html_payload(payload, tmp_path / "index.html", paged=True).read_text()
    assert asset.name not in html
    assert validate_published_site(tmp_path)["checked_assets"] == 1

    assert main(["validate-site", "--root", str(tmp_path)]) == 0
    asset.unlink()
    with pytest.raises(ValueError, match="only-in-fragment.jpg"):
        validate_published_site(tmp_path)
    assert main(["validate-site", "--root", str(tmp_path)]) == 2
    asset.write_bytes(b"image")

    fragment = tmp_path / _read_index(html)["fragments"][0]
    original = fragment.read_bytes()
    fragment.unlink()
    with pytest.raises(ValueError, match="Missing card fragment"):
        validate_published_site(tmp_path)
    fragment.write_bytes(original + b" ")
    with pytest.raises(ValueError, match="Card fragment hash mismatch"):
        validate_published_site(tmp_path)
    fragment.write_bytes(original)
    index = _read_index(html)
    index["records"].pop()
    altered = re.sub(
        r'(<script type="application/json" id="cardPageIndex">).*?(</script>)',
        lambda match: match[1] + json.dumps(index) + match[2], html,
    )
    (tmp_path / "index.html").write_text(altered)
    with pytest.raises(ValueError, match="count does not match"):
        validate_published_site(tmp_path)


def test_watchlist_state_multiple_inputs_and_legacy_single_input(tmp_path):
    inputs = []
    for symbol in ["AAPL", "MSFT"]:
        source = tmp_path / symbol / "results.json"
        source.parent.mkdir()
        source.write_text(json.dumps({"candidates": [_candidate(symbol, "bb", 94, "WAITING")]}))
        inputs.append(str(source))
    state_dir = tmp_path / "states"
    assert main(["watchlist-state", "--input", inputs[0], "--input", inputs[1], "--out-dir", str(state_dir)]) == 0
    assert {path.name for path in state_dir.iterdir()} == {"AAPL.json", "MSFT.json"}
    legacy = tmp_path / "legacy.json"
    assert main(["watchlist-state", "--input", inputs[0], "--out", str(legacy)]) == 0
    assert legacy.read_bytes() == (state_dir / "AAPL.json").read_bytes()
    assert json.loads((state_dir / "MSFT.json").read_text())["candidates"][0]["symbol"] == "MSFT"
    assert main(["watchlist-state", "--input", *inputs, "--out", str(legacy)]) == 2
