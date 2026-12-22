#!/usr/bin/env bash
set -euo pipefail

branch=data/stockcharts
snapshot=stockcharts_rrg.json
exness_snapshot=exness_stocks.json
us_snapshot=stockcharts_us_rrg.json
temp_dir=
result=failed

finish() {
    local status=$?
    if [[ -n "$temp_dir" ]]; then
        rm -rf -- "$temp_dir" >&2 || true
    fi
    printf '%s StockCharts relay: %s (exit %d)\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$result" "$status"
}
trap finish EXIT

if (( $# < 1 || $# > 2 )); then
    echo "Usage: bash stockcharts_relay.sh REPO_DIR [PYTHON]" >&2
    exit 2
fi
python=${2:-python3}
cd -P -- "$1"
if [[ "$(git rev-parse --show-toplevel)" != "$PWD" ]]; then
    echo "REPO_DIR must be the root of the dedicated relay clone." >&2
    exit 2
fi

git_dir=$(git rev-parse --absolute-git-dir)
exec 9>"$git_dir/stockcharts-relay.lock"
flock -n -E 75 9 || {
    status=$?
    if (( status == 75 )); then
        result="another run holds the lock"
        exit 0
    fi
    result="could not acquire relay lock"
    exit "$status"
}

dirty=$(git status --porcelain)
if [[ -n "$dirty" ]]; then
    echo "The dedicated relay clone has uncommitted changes." >&2
    exit 1
fi

git fetch origin >&2
remote_ref=refs/remotes/origin/$branch
if git show-ref --verify --quiet "refs/heads/$branch"; then
    git switch "$branch" >&2
    if git show-ref --verify --quiet "$remote_ref"; then
        git merge --ff-only "$remote_ref" >&2
    fi
elif git show-ref --verify --quiet "$remote_ref"; then
    git switch --no-track -c "$branch" "$remote_ref" >&2
elif [[ "$(git symbolic-ref -q HEAD || true)" != "refs/heads/$branch" ]]; then
    git switch --orphan "$branch" >&2
fi

temp_root=${TMPDIR:-$HOME/.cache/tmp}
mkdir -p -- "$temp_root"
temp_dir=$(mktemp -d "$temp_root/stockcharts-relay.XXXXXXXX")
git archive refs/remotes/origin/main scripts/fetch_stockcharts_rrg.py scripts/fetch_exness_stocks.py scripts/fetch_stockcharts_us_rrg.py filter_pattern | tar -x -C "$temp_dir"

fetched=0
if "$python" "$temp_dir/scripts/fetch_stockcharts_rrg.py" --out "$temp_dir/$snapshot" >&2; then
    cp -- "$temp_dir/$snapshot" "$snapshot"
    git add -- "$snapshot"
    fetched=1
else
    echo "StockCharts fetch failed; retaining the previous snapshot." >&2
fi

if "$python" "$temp_dir/scripts/fetch_exness_stocks.py" --out "$temp_dir/$exness_snapshot" >&2; then
    cp -- "$temp_dir/$exness_snapshot" "$exness_snapshot"
    git add -- "$exness_snapshot"
    fetched=1
else
    echo "Exness fetch failed; retaining the previous snapshot." >&2
fi

if EXNESS_STOCKS_CACHE="$PWD/$exness_snapshot" "$python" "$temp_dir/scripts/fetch_stockcharts_us_rrg.py" --out "$temp_dir/$us_snapshot" >&2; then
    cp -- "$temp_dir/$us_snapshot" "$us_snapshot"
    git add -- "$us_snapshot"
    fetched=1
else
    echo "StockCharts US stock fetch failed; retaining the previous snapshot." >&2
fi

if (( fetched == 0 )); then
    result="fetch failed"
    exit 1
fi

result=unchanged
if ! git diff --cached --quiet -- "$snapshot" "$exness_snapshot" "$us_snapshot"; then
    result="commit failed"
    git commit -m "Refresh StockCharts and Exness relay" >&2
    result=updated
fi
success=$result
result="push failed"
git push origin "refs/heads/$branch:refs/heads/$branch" >&2
result=$success
