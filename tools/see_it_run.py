"""Runs the pipeline the way the README says, measures it, and opens the report in Chrome.

    python tools/see_it_run.py

In Docker (python:3.13-slim, limited to 4 CPUs) on a copy of the project:
1. pip install -r requirements.txt, then 3 timed runs on a fresh data folder each: the backfill of 84 days
   (2026-09-14 to 2026-12-06), one more day (2026-12-07) and the report. The row counts of the README table are read
   from the warehouse after the first run.
2. tools/check.sh (unit tests plus the whole pipeline on a fresh folder), timed.
3. The report is built again and compared with the committed docs/ (the demo page).
In Chrome: the report page shows the synthetic-data banner and the latest week, a week page opens from it, and the
LLM and jQuery shares of the first and last week are read from the page.

Needs Docker, Playwright and Chrome. Exit code 1 when a check fails.
"""
import functools
import http.server
import pathlib
import re
import subprocess
import sys
import tempfile
import threading

from playwright.sync_api import sync_playwright

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
results = []

COUNTS = """
import duckdb
c = duckdb.connect('/tmp/d/warehouse.duckdb', read_only=True)
for name, q in [
    ('raw rows', 'select count(*) from raw.postings'),
    ('rejected', 'select count(*) from core.rejected'),
    ('reposts', 'select count(*) from core.reposts'),
    ('distinct postings', 'select count(*) from core.postings'),
    ('skill links', 'select count(*) from core.posting_skills'),
    ('salary dropped as implausible', 'select count(*) from core.postings where salary_dropped'),
    ('salary min and max swapped back', 'select count(*) from core.postings where salary_was_swapped'),
]:
    print('count', name, '=', c.execute(q).fetchone()[0])
for skill in ('LLM', 'jQuery'):
    for week in ('2026-09-14', '2026-11-30'):
        s = c.execute('select share from mart.weekly_skill where skill = ? and week_start = ?', [skill, week]).fetchone()
        print('share', skill, week, '=', round(s[0] * 100, 1) if s else None)
print('duckdb', duckdb.__version__)
"""


def check(name, good, detail=""):
    results.append(bool(good))
    print(("ok   " if good else "FAIL ") + name, detail, flush=True)


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def main():
    out = pathlib.Path(tempfile.mkdtemp(prefix="jobreport-"))
    runs = " ".join(
        f"rm -rf /tmp/d; echo '== run {i}';"
        " python -m jobreport backfill --start 2026-09-14 --end 2026-12-06 2>&1 | sed 's/^/backfill: /';"
        + (" python -c \"$COUNTS\";" if i == 1 else "") +
        " python -m jobreport run --date 2026-12-07 2>&1 | sed 's/^/day: /';"
        " python -m jobreport report --site /tmp/s 2>&1 | sed 's/^/report: /';"
        for i in (1, 2, 3))
    script = ("mkdir /w && cd /src && tar --exclude=./data --exclude=./site -cf - . | tar --no-same-owner -xf - -C /w && cd /w"
              " && pip install -q -r requirements.txt 2>&1 | tail -1; python --version; export JOBREPORT_DATA=/tmp/d; "
              + runs +
              " echo '== check'; s=$(date +%s.%N); bash tools/check.sh 2>&1; echo \"check exit $? in $(echo \"$(date +%s.%N) - $s\" | bc 2>/dev/null || python -c \"print(round($(date +%s.%N)-$s,1))\") s\";"
              " echo '== demo'; rm -rf /tmp/d /out/site; python -m jobreport backfill --start 2026-09-14 --end 2026-12-06 >/dev/null 2>&1;"
              " python -m jobreport report --site /out/site >/dev/null 2>&1; diff -r /src/docs /out/site | grep -v '\\.png' | head -20; echo '== end'")
    ran = subprocess.run(["docker", "run", "--rm", "--cpus=4", "-e", "COUNTS=" + COUNTS, "-v", f"{ROOT}:/src:ro", "-v", f"{out}:/out",
                          "-v", "jobreport-pip:/root/.cache/pip", "python:3.13-slim", "bash", "-c", script], capture_output=True, timeout=1800)
    said = ran.stdout.decode("utf-8", "replace") + ran.stderr.decode("utf-8", "replace")
    print("     " + (re.search(r"Python \S+", said) or re.search(r"$", said)).group(0) + ", "
          + (re.search(r"duckdb \S+", said) or re.search(r"$", said)).group(0) + ", 4 CPUs")

    loaded = re.findall(r"backfill: loaded 84 days", said)
    check("3 runs: the backfill of 84 days passes every data-quality check", len(loaded) == 3, "" if len(loaded) == 3 else said[-2000:])
    for part in ("backfill", "day", "report"):
        took = [float(t) for t in re.findall(rf"^{part}: took ([\d.]+) s", said, re.M)]
        print(f"     {part}: " + ", ".join(f"{t:.2f} s" for t in took))
    for name, n in re.findall(r"^count (.+?) = (\d+)", said, re.M):
        print(f"     {name}: {int(n):,}")
    for skill, week, share in re.findall(r"^share (\S+) (\S+) = (\S+)", said, re.M):
        print(f"     warehouse, postings asking for {skill} in the week of {week}: {share}%")
    check("tools/check.sh passes", re.search(r"check exit 0", said) is not None,
          ((re.findall(r"all \d+ checks passed", said) or [""])[-1]) + "; "
          + (re.search(r"Ran \d+ tests", said) or re.search(r"$", said)).group(0) + "; "
          + (re.search(r"check exit \d+ in (\S+) s", said) or re.search(r"()$", said)).group(1) + " s")
    demo = said[said.find("== demo") + 7:said.find("== end")].strip()
    check("the report built again matches the committed demo page in docs/", "== end" in said and not demo, demo[:600])

    site = out / "site"
    if not (site / "index.html").exists():
        check("the report page opens in Chrome", False, "no report was built")
    else:
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(site)))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        problems = []
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(channel="chrome", headless=True)
                page = browser.new_page(viewport={"width": 1200, "height": 900})
                page.on("pageerror", lambda e: problems.append(str(e)))
                page.on("requestfailed", lambda r: problems.append(f"failed {r.url}"))
                page.goto(f"http://127.0.0.1:{server.server_address[1]}/")
                text = page.inner_text("body")
                check("the report shows the synthetic-data banner and the week of November 30, 2026",
                      "Synthetic data." in text and "Week of November 30, 2026" in text)
                page.screenshot(path=ROOT / "docs" / "report.png", full_page=True)
                share = ("(s) => { const r = [...document.querySelectorAll('tr')].find((t) => t.cells[0] && t.cells[0].textContent.trim() === s);"
                         " return r ? [...r.cells].map((c) => c.textContent.trim()).find((t) => t.endsWith('%')) : null; }")
                last = {s: page.evaluate(share, s) for s in ("LLM", "jQuery")}
                page.click("a[href='weeks/2026-09-14.html']")
                page.wait_for_load_state()
                check("a week page opens from the report", "September 14, 2026" in page.inner_text("body"), page.url)
                first = {s: page.evaluate(share, s) for s in ("LLM", "jQuery")}
                for s in ("LLM", "jQuery"):
                    print(f"     page, postings asking for {s}: {first[s]} in the week of Sep 14, {last[s]} in the week of Nov 30"
                          + ("" if last[s] else " (not among the 15 skills the page lists for that week)"))
                check("the page shows the LLM share of both weeks and jQuery in the first", first["LLM"] and last["LLM"] and first["jQuery"])
                check("no script errors and nothing fails to load", not problems, "; ".join(problems)[:400])
                browser.close()
        finally:
            server.shutdown()
    print(sum(results), "of", len(results))
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
