# LatAm Tech Job Report

A data pipeline that takes software job postings from 9 Latin American countries, cleans them into a
DuckDB warehouse, checks the data, and publishes a weekly report page.

**About the data:** the job boards this was meant to read could not be reached from the machine it was
built on, so the pipeline runs on a **synthetic sample**: a seeded generator (`jobreport/sample.py`) that
writes postings in the same raw format a job board would give, including the untidy parts (country names
in three languages, salaries in local currency or per year, swapped minimum and maximum, reposts, HTML
descriptions, missing companies). Every number on the report page comes from that sample and says nothing
about the real job market. A real source can be plugged in with `--source file` (see below).

Demo page: `docs/index.html` (built from the sample, 12 weeks from 2026-09-14 to 2026-12-06).

## What it does

```
extract  ->  data/raw/<source>/<day>.jsonl         one file per day, written whole or not at all
load     ->  raw.postings                          that day's rows replaced in one transaction
transform->  staging.postings                      every field parsed and cleaned
             core.rejected / core.reposts          rows set aside, each with a reason
             core.postings, core.posting_skills    one row per distinct job; skills found in the text
             mart.weekly_overview / _country /
             _skill / _salary                      the tables the report reads
check    ->  10 data-quality rules (each a query that must return 0 rows)
report   ->  site/index.html, site/weeks/<monday>.html, site/weeks.json
```

Cleaning rules, all in `sql/`:

- Country, remote type and seniority are mapped through the lookup tables in `seeds/` (for example
  `Brasil`, `brazil` and `BR` become `BR`; `Ssr`, `Semi Senior` and `Pleno` become `mid`). When a posting
  has no seniority, it is taken from the title.
- Salaries are turned into US dollars per month with the rates in `seeds/fx_rates.csv`. Those rates are
  fixed example values, not live rates. Swapped minimum and maximum are put back in order. A salary outside
  150 to 40,000 USD a month is treated as an input error: the salary is dropped and the posting kept.
- A posting is a repost when its id was already loaded, or when the same company, title and country was
  posted 30 days or less before. Reposts are counted once.
- Skills (38 of them, in `seeds/skills.csv`) are found with regular expressions over the tags, title and
  description.

Data-quality rules (`jobreport/pipeline.py`, `CHECKS`): unique posting id, required fields filled, known
country, known remote and seniority values, salary minimum not above maximum, salary inside the plausible
range, publication date not after the load date, every raw row in exactly one of postings, rejected or
reposts, weekly totals adding up to the postings table, and every skill link pointing at a posting. A daily
run also fails when the day has no rows. A failed rule stops the run with exit code 3, so a scheduler sees
the failure.

## Run it

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt            # duckdb only
python -m jobreport backfill --start 2026-09-14 --end 2026-12-06
python -m jobreport report --site site     # open site/index.html
python -m jobreport run --date 2026-12-07  # one more day; default is yesterday
python -m jobreport check
tools/check.sh                             # unit tests plus the whole pipeline on a fresh folder
```

The warehouse goes to `./data` unless `JOBREPORT_DATA` points somewhere else.

### Using a real source

`python -m jobreport run --date 2026-12-07 --source file --input postings.jsonl` loads a JSON Lines file
with one posting per line in this shape (the generator writes the same shape):

```json
{"source_id": "123", "title": "Backend Engineer", "company": "Acme SpA", "country": "Chile",
 "city": "Santiago", "remote": "Remoto", "seniority": "Sr",
 "salary": {"min": 2000000, "max": 2500000, "currency": "CLP", "period": "month"},
 "tags": ["python", "aws"], "description_html": "<p>...</p>",
 "published_at": "2026-12-07T10:00:00-03:00", "url": "https://..."}
```

Writing the downloader for a specific job board is left to whoever has access to it; that part was not
built or tested here.

## Measured

On the machine it was built on (4 cores, Python 3.13, DuckDB 2.0.1), from the sample:

| | |
|---|---|
| Raw rows for 84 days (2026-09-14 to 2026-12-06) | 5,571 |
| Rejected (no company) | 74 |
| Reposts set aside | 284 |
| Distinct postings | 5,213 |
| Posting-to-skill links | 17,770 |
| Postings whose salary was dropped as implausible | 8 |
| Postings whose salary minimum and maximum were swapped back | 102 |
| Backfill of 84 days, then transform and checks | 7.76 to 7.79 s (3 runs) |
| One more day on top (transform rebuilds every table) | 3.04 to 3.14 s (3 runs) |
| Report, 12 weekly pages | 0.19 s |
| Unit tests | 15, all passing |
| `tools/check.sh` | 7 checks passing, 34.7 s |

The generator puts two trends into the sample on purpose, and the warehouse finds them back: postings
asking for LLM work went from 12.2% of the week of Sep 14 to 24.2% of the week of Nov 30, and postings
asking for jQuery went from 13.3% to 5.0% (table `mart.weekly_skill`). The report page lists the 15
most asked-for skills of each week, so it shows the LLM rise in both weeks but jQuery only in the first:
at 5.0% it is no longer in the top 15.

### Run again on a laptop (2026-12-11)

`python tools/see_it_run.py` runs all of the above in Docker (`python:3.13-slim`, DuckDB 2.0.1, limited to
4 CPUs), compares the rebuilt report with the committed `docs/`, and opens the report in Chrome (7 of 7):

| | |
|---|---|
| Every row count above, and the four trend numbers | the same |
| Backfill of 84 days, then transform and checks | 5.55 to 5.80 s (3 runs) |
| One more day on top | 1.93 to 2.41 s (3 runs) |
| Report, 12 weekly pages | 0.12 to 0.15 s |
| `tools/check.sh` | 7 checks passing, 15 unit tests, 26.3 s |
| Report built again | identical to the committed `docs/` |

![The report page](docs/report.png)

## Scheduling

`.github/workflows/check.yml` runs `tools/see_it_run.py` on every push and publishes the demo page in `docs/`
at https://lukascs.github.io/latam-job-report/. `.github/workflows/weekly.yml` runs the pipeline for the
last 12 full weeks and publishes that page instead. It is started by hand; its Monday schedule is written in
the file but switched off, so nothing runs by itself.
Two other versions of this project build on it: the transformations as a dbt project with tests and
generated docs, and an Airflow DAG with retries, backfill and quality gates.

## License

MIT
