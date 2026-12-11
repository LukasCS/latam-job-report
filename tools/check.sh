#!/usr/bin/env bash
# Runs the whole pipeline headless on a fresh data folder and checks the results.
# Usage: tools/check.sh   (uses $PYTHON, default python3, with duckdb installed)
set -euo pipefail
cd "$(dirname "$0")/.."
PY=${PYTHON:-python3}
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
export JOBREPORT_DATA="$WORK/data"
pass=0
ok() { pass=$((pass + 1)); echo "ok $pass - $1"; }

"$PY" -m unittest discover -s tests -t . >"$WORK/tests.log" 2>&1 || { cat "$WORK/tests.log"; exit 1; }
ok "unit tests: $(grep -o 'Ran [0-9]* tests' "$WORK/tests.log")"

first=$("$PY" -m jobreport backfill --start 2026-09-14 --end 2026-12-06 2>/dev/null)
echo "   $first"
echo "$first" | grep -q "loaded 84 days" || { echo "backfill did not load 84 days"; exit 1; }
ok "backfill of 84 days passed every data-quality check"

again=$("$PY" -m jobreport backfill --start 2026-09-14 --end 2026-12-06 2>/dev/null)
[ "$first" = "$again" ] || { echo "second backfill gave different tables"; echo "$again"; exit 1; }
ok "running the backfill again gives the same row counts"

"$PY" -m jobreport check 2>/dev/null | grep -q "all 10 checks passed"
ok "check command: all 10 checks passed"

"$PY" -m jobreport run --date 2026-12-07 >/dev/null 2>&1
ok "one more day (2026-12-07) runs on top of the backfill"

"$PY" -m jobreport report --site "$WORK/site" 2>/dev/null | grep -q "wrote 12 weekly pages"
[ "$(ls "$WORK/site/weeks" | wc -l)" -eq 12 ] || { echo "expected 12 week pages"; exit 1; }
grep -q "Synthetic data." "$WORK/site/index.html"
grep -q "Week of November 30, 2026" "$WORK/site/index.html"
ok "report: 12 week pages, latest is the week of Nov 30, synthetic-data banner present"

real=$(JOBREPORT_DATA="$WORK/real" "$PY" -m jobreport backfill --start 2026-09-14 --end 2026-12-10 \
  --source getonbrd --input snapshots/getonbrd-2026-12-11.jsonl 2>/dev/null)
echo "   $real"
echo "$real" | grep -q "loaded 88 days" || { echo "the Get on Board snapshot did not load"; exit 1; }
JOBREPORT_DATA="$WORK/real" "$PY" -m jobreport report --site "$WORK/real-site" 2>/dev/null | grep -q "wrote 12 weekly pages"
grep -q "Real postings" "$WORK/real-site/index.html"
grep -q "Week of November 30, 2026" "$WORK/real-site/index.html"
ok "the committed Get on Board snapshot passes every data-quality check; 12 week pages with the real-data banner"

printf '{"source":"file","source_id":"X","title":"Dev","company":"A","country":"Chile","published_at":"2027-01-01T00:00:00Z"}\n' >"$WORK/future.jsonl"
set +e
"$PY" -m jobreport run --date 2026-12-08 --source file --input "$WORK/future.jsonl" >/dev/null 2>"$WORK/gate.log"
code=$?
set -e
[ "$code" -eq 3 ] && grep -q "published no later" "$WORK/gate.log" || { cat "$WORK/gate.log"; echo "gate exit $code"; exit 1; }
ok "a posting dated in the future stops the run with exit code 3"

echo "all $pass checks passed"
