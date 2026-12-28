from __future__ import annotations

from pathlib import Path

import yaml


def test_pages_workflow_uses_broad_d1_universe_for_sp500_coverage() -> None:
    workflow = Path(".github/workflows/scanner-pages-v2.yml").read_text()

    assert "D1_UNIVERSE: broad" in workflow


def test_pages_workflow_enables_parallel_chart_rendering() -> None:
    workflow = Path(".github/workflows/scanner-pages-v2.yml").read_text()

    assert 'CHART_RENDER_WORKERS: "4"' in workflow
    assert "--chart-workers \"$CHART_RENDER_WORKERS\"" in workflow


def test_pages_workflow_splits_d1_crypto_into_parallel_shards() -> None:
    workflow = Path(".github/workflows/scanner-pages-v2.yml").read_text()

    assert "id: crypto-0" in workflow
    assert "label: Crypto 1/3" in workflow
    assert "id: crypto-1" in workflow
    assert "label: Crypto 2/3" in workflow
    assert "id: crypto-2" in workflow
    assert "label: Crypto 3/3" in workflow
    assert workflow.count('markets: "Crypto"') >= 6
    assert workflow.count("shard_count: 3") >= 6


def test_pages_workflow_scans_exness_indices_in_a_parallel_d1_shard() -> None:
    workflow = Path(".github/workflows/scanner-pages-v2.yml").read_text()

    assert "id: index" in workflow
    assert "label: Index CFD" in workflow
    assert 'markets: "Index"' in workflow


def test_pages_workflow_uses_compact_per_shard_state_instead_of_restoring_full_site() -> None:
    workflow = Path(".github/workflows/scanner-pages-v2.yml").read_text()

    assert "STATE_BRANCH: scanner-state" in workflow
    assert "Restore previous D1 shard state" in workflow
    assert "Restore previous H4 shard state" in workflow
    assert "watchlist-state" in workflow
    assert "git archive origin/gh-pages" not in workflow
    assert 'public/previous/d1-shard-${{ matrix.shard.id }}.json' in workflow
    assert 'public/previous/h4-shard-${{ matrix.shard.id }}.json' in workflow


def test_pages_workflow_deploys_public_directly_without_pushing_generated_site() -> None:
    workflow = Path(".github/workflows/scanner-pages-v2.yml").read_text()

    assert "Save compact scanner state" in workflow
    assert "Save generated site branch" not in workflow
    assert "git branch -M gh-pages" not in workflow
    assert 'if ! git push --force origin "HEAD:${STATE_BRANCH}"' in workflow
    assert "path: public" in workflow
    assert "pages-public" not in workflow


def test_pages_workflow_builds_lightweight_site_index() -> None:
    workflow = Path(".github/workflows/scanner-pages-v2.yml").read_text()

    assert "Build site entry report" in workflow
    assert "python -m filter_pattern.cli site-index" in workflow


def test_pages_workflow_validates_asset_integrity_and_size_before_upload() -> None:
    workflow = Path(".github/workflows/scanner-pages-v2.yml").read_text()

    validation = "python -m filter_pattern.cli validate-site --root public --max-bytes 1000000000"
    assert "Validate Pages size and chart assets" in workflow
    assert validation in workflow
    assert workflow.index(validation) < workflow.index("actions/upload-pages-artifact")


def test_pages_workflow_uses_unique_trigger_commits_for_scheduled_refreshes() -> None:
    workflow = Path(".github/workflows/scanner-pages-v2.yml").read_text()

    assert "actions: write" in workflow
    assert "- scanner-trigger" in workflow
    assert "trigger_scan:" in workflow
    assert "github.event_name != 'push'" in workflow
    assert 'git push --force origin "HEAD:scanner-trigger"' in workflow
    assert workflow.count("if: github.event_name == 'push'") >= 2


def test_pages_workflow_verifies_the_served_deployment_marker() -> None:
    workflow = Path(".github/workflows/scanner-pages-v2.yml").read_text()

    assert "public/deployment.json" in workflow
    assert '"run_id": "${{ github.run_id }}"' in workflow
    assert "Verify served deployment" in workflow
    assert (
        "PAGE_URL: ${{ steps.deployment.outputs.page_url || steps.deployment_retry.outputs.page_url"
        " || steps.deployment_retry2.outputs.page_url }}"
    ) in workflow
    assert 'MARKER_URL="${PAGE_URL%/}/deployment.json"' in workflow
    assert workflow.index("public/deployment.json") < workflow.index("actions/upload-pages-artifact")
    assert workflow.index("actions/deploy-pages@v5") < workflow.index("Verify served deployment")


def test_pages_workflow_retries_transient_deploy_failures() -> None:
    workflow = Path(".github/workflows/scanner-pages-v2.yml").read_text()
    steps = yaml.safe_load(workflow)["jobs"]["deploy"]["steps"]
    by_name = {step["name"]: step for step in steps}
    names = [step["name"] for step in steps]

    assert by_name["Upload Pages artifact"]["uses"] == "actions/upload-pages-artifact@v5"
    assert by_name["Upload Pages artifact"]["with"]["include-hidden-files"] is True
    attempts = ["Deploy to GitHub Pages", "Deploy to GitHub Pages (attempt 2)", "Deploy to GitHub Pages (attempt 3)"]
    order = ["Upload Pages artifact", attempts[0], "Wait before Pages deploy attempt 2", attempts[1],
             "Wait before Pages deploy attempt 3", attempts[2], "Verify served deployment"]
    assert [names.index(name) for name in order] == sorted(names.index(name) for name in order)
    assert all(by_name[name]["uses"] == "actions/deploy-pages@v5" for name in attempts)
    assert by_name[attempts[0]].get("continue-on-error") is True
    assert by_name[attempts[1]].get("continue-on-error") is True
    assert "continue-on-error" not in by_name[attempts[2]]
    assert by_name[attempts[1]]["if"] == "${{ steps.deployment.outcome == 'failure' }}"
    assert "steps.deployment_retry.outcome == 'failure'" in by_name[attempts[2]]["if"]
    assert "Wait for Pages artifact" not in names
    assert "actions/deploy-pages@v4" not in workflow

    first, second, third = (by_name[name]["id"] for name in attempts)
    assert len({first, second, third}) == 3
    assert by_name["Wait before Pages deploy attempt 2"]["if"] == f"${{{{ steps.{first}.outcome == 'failure' }}}}"
    assert by_name[attempts[1]]["if"] == f"${{{{ steps.{first}.outcome == 'failure' }}}}"
    both_failed = f"${{{{ steps.{first}.outcome == 'failure' && steps.{second}.outcome == 'failure' }}}}"
    assert by_name["Wait before Pages deploy attempt 3"]["if"] == both_failed
    assert by_name[attempts[2]]["if"] == both_failed
    page_url = (
        f"${{{{ steps.{first}.outputs.page_url || steps.{second}.outputs.page_url"
        f" || steps.{third}.outputs.page_url }}}}"
    )
    deploy_job = yaml.safe_load(workflow)["jobs"]["deploy"]
    assert deploy_job["environment"]["url"] == page_url
    assert by_name["Verify served deployment"]["env"]["PAGE_URL"] == page_url


def test_pages_artifact_includes_d1_stockcharts_diagnostics() -> None:
    workflow = Path(".github/workflows/scanner-pages-v2.yml").read_text()
    steps = yaml.safe_load(workflow)["jobs"]["deploy"]["steps"]
    by_name = {step["name"]: step for step in steps}
    build = by_name["Build combined D1 report"]
    upload = by_name["Upload Pages artifact"]

    assert "--stockcharts-debug public/debug/stockcharts.json" in build["run"]
    assert upload["with"]["path"] == "public"
    assert steps.index(build) < steps.index(upload)


def test_pages_fetches_stockcharts_relay_before_d1_build() -> None:
    workflow = Path(".github/workflows/scanner-pages-v2.yml").read_text()
    steps = yaml.safe_load(workflow)["jobs"]["deploy"]["steps"]
    by_name = {step["name"]: step for step in steps}
    fetch = by_name["Fetch StockCharts relay data"]
    build = by_name["Build combined D1 report"]

    assert fetch["continue-on-error"] is True
    assert fetch["if"] == build["if"]
    assert steps.index(fetch) < steps.index(build)
    assert "git fetch --depth=1 origin refs/heads/data/stockcharts" in fetch["run"]
    assert "git show FETCH_HEAD:stockcharts_rrg.json" in fetch["run"]
    assert '--stockcharts-relay "$RUNNER_TEMP/stockcharts_rrg.json"' in build["run"]


def test_pages_deploy_attempts_fit_inside_the_job_timeout() -> None:
    deploy_job = yaml.safe_load(Path(".github/workflows/scanner-pages-v2.yml").read_text())["jobs"]["deploy"]
    attempts = [step for step in deploy_job["steps"] if step.get("uses") == "actions/deploy-pages@v5"]

    assert len(attempts) == 3
    for step in attempts:
        assert step["with"]["timeout"] <= 300000
        assert step["timeout-minutes"] <= 6
    pauses = sum(
        int(step["run"].split()[-1]) for step in deploy_job["steps"] if step["name"].startswith("Wait before Pages deploy")
    )
    verify = next(step for step in deploy_job["steps"] if step["name"] == "Verify served deployment")
    verify_minutes = verify["timeout-minutes"]
    assert verify_minutes <= 13
    build_minutes = 15
    worst_case = build_minutes + sum(step["timeout-minutes"] for step in attempts) + pauses / 60 + verify_minutes
    assert worst_case <= deploy_job["timeout-minutes"]


def test_exness_relay_restored_before_us_stock_shard_scans():
    jobs = yaml.safe_load(Path(".github/workflows/scanner-pages-v2.yml").read_text())["jobs"]
    for timeframe in ("D1", "H4"):
        steps = jobs[f"scan_{timeframe.lower()}_shard"]["steps"]
        fetch = next(step for step in steps if step["name"] == "Fetch Exness stock relay data")
        scan = next(step for step in steps if step["name"] == f"Scan {timeframe} shard")
        assert fetch["continue-on-error"] is True
        assert fetch["if"] == "matrix.shard.id == 'us-stock'"
        assert "git show FETCH_HEAD:exness_stocks.json" in fetch["run"]
        assert "EXNESS_STOCKS_CACHE=" in fetch["run"]
        assert steps.index(fetch) < steps.index(scan)
    build = next(step for step in jobs["deploy"]["steps"] if step["name"] == "Build combined D1 report")
    assert "--exness-debug public/debug/exness_stocks.json" in build["run"]


def test_pages_workflow_uses_fast_scan_and_combine_options() -> None:
    jobs = yaml.safe_load(Path(".github/workflows/scanner-pages-v2.yml").read_text())["jobs"]
    for timeframe in ("D1", "H4"):
        scan_step = next(
            step for step in jobs[f"scan_{timeframe.lower()}_shard"]["steps"] if step["name"] == f"Scan {timeframe} shard"
        )
        assert "--preview-only-reviews" in scan_step["run"]
        assert "--no-html" in scan_step["run"]

        build_step = next(
            step for step in jobs["deploy"]["steps"] if step["name"] == f"Build combined {timeframe} report"
        )
        assert "--paged" in build_step["run"]
        assert f"--out-dir scanner-state/{timeframe.lower()}" in build_step["run"]
        assert build_step["run"].count("filter_pattern.cli watchlist-state") == 1
        assert "--out \"scanner-state/" not in build_step["run"]


def test_pages_workflow_runs_compass_in_parallel_and_tolerates_failure() -> None:
    jobs = yaml.safe_load(Path(".github/workflows/scanner-pages-v2.yml").read_text())["jobs"]
    compass = jobs["compass"]
    deploy = jobs["deploy"]

    assert "needs" not in compass
    assert compass["if"] == jobs["scan_d1_shard"]["if"]
    compass_steps = {step["name"]: step for step in compass["steps"]}
    assert "python -m filter_pattern.compass_publish --out public/compass" in compass_steps["Refresh experimental D1 Market Compass"]["run"]
    assert compass_steps["Upload Market Compass artifact"]["uses"] == "actions/upload-artifact@v4"
    assert compass_steps["Upload Market Compass artifact"]["with"]["name"] == "market-compass"
    assert compass_steps["Upload Market Compass artifact"]["with"]["path"] == "public/compass"

    assert set(deploy["needs"]) == {"scan_d1_shard", "scan_h4_shard", "compass"}
    assert "needs.compass.result" not in deploy["if"]
    deploy_steps = {step["name"]: step for step in deploy["steps"]}
    assert "Refresh experimental D1 Market Compass" not in deploy_steps
    download = deploy_steps["Download Market Compass artifact"]
    assert download["id"] == "download_compass"
    assert download["if"] == "needs.compass.result == 'success'"
    assert download["continue-on-error"] is True
    assert download["with"]["name"] == "market-compass"
    assert download["with"]["path"] == "${{ runner.temp }}/market-compass"

    validate = deploy_steps["Validate and install Market Compass artifact"]
    assert validate["if"] == "needs.compass.result == 'success'"
    assert validate["env"]["COMPASS_TMP"] == "${{ runner.temp }}/market-compass"
    assert validate["env"]["COMPASS_DOWNLOAD_OUTCOME"] == "${{ steps.download_compass.outcome }}"
    step_names = [step["name"] for step in deploy["steps"]]
    assert step_names.index("Download Market Compass artifact") < step_names.index("Validate and install Market Compass artifact")
    assert step_names.index("Validate and install Market Compass artifact") < step_names.index("Build combined D1 report")


def test_pages_workflow_validates_compass_artifact_before_installing(tmp_path: Path) -> None:
    import os
    import shutil
    import subprocess
    import sys

    jobs = yaml.safe_load(Path(".github/workflows/scanner-pages-v2.yml").read_text())["jobs"]
    deploy_steps = {step["name"]: step for step in jobs["deploy"]["steps"]}
    script = deploy_steps["Validate and install Market Compass artifact"]["run"]

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    python_shim = bin_dir / "python"
    python_shim.symlink_to(sys.executable)
    base_env = {**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}

    def run_case(name: str, files: dict[str, str], outcome: str = "success") -> tuple[subprocess.CompletedProcess, Path]:
        work = tmp_path / name
        compass_tmp = work / "runner_temp" / "market-compass"
        compass_tmp.mkdir(parents=True)
        for rel, content in files.items():
            (compass_tmp / rel).write_text(content, encoding="utf-8")
        repo = work / "repo"
        stale = repo / "public" / "compass"
        stale.mkdir(parents=True)
        (stale / "stale.txt").write_text("old", encoding="utf-8")
        proc = subprocess.run(
            ["bash", "-c", script],
            cwd=repo,
            env={**base_env, "COMPASS_TMP": str(compass_tmp), "COMPASS_DOWNLOAD_OUTCOME": outcome},
            capture_output=True,
            text=True,
            check=False,
        )
        return proc, repo / "public" / "compass"

    valid = {"results.json": "{}", "manifest.json": "{}", "index.html": "<html></html>"}
    proc, target = run_case("valid", valid)
    assert proc.returncode == 0
    assert (target / "results.json").is_file()
    assert (target / "manifest.json").is_file()
    assert (target / "index.html").is_file()
    assert not (target / "stale.txt").exists()

    for label, broken, outcome in [
        ("truncated_results", {**valid, "results.json": "{bad"}, "success"),
        ("truncated_manifest", {**valid, "manifest.json": "{bad"}, "success"),
        ("missing_index", {"results.json": "{}", "manifest.json": "{}"}, "success"),
        ("download_failed", valid, "failure"),
    ]:
        proc, target = run_case(label, broken, outcome=outcome)
        assert proc.returncode == 0
        assert not target.exists(), f"{label} should leave public/compass absent"
        assert "::warning::" in proc.stdout + proc.stderr
