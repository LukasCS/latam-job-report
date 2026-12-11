import contextlib
import io
import json
import shutil
import tempfile
import unittest
from datetime import date
from html.parser import HTMLParser
from pathlib import Path

import duckdb

from jobreport import __main__ as cli
from jobreport import getonbrd, pipeline, report, sample

DAY = date(2026, 10, 7)


def posting(**over):
    p = {"source": "file", "source_id": "F-1", "title": "Backend Engineer", "company": "Acme SpA",
         "country": "Chile", "city": "Santiago", "remote": "Remoto", "seniority": "Sr",
         "salary": {"min": 2000, "max": 3000, "currency": "USD", "period": "month"},
         "tags": ["python", "postgresql"], "description_html": "<p>Python and <b>PostgreSQL</b></p>",
         "published_at": "2026-10-06T10:00:00-03:00", "url": "https://example.invalid/jobs/F-1"}
    p.update(over)
    return p


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def run_file(self, rows, day=DAY):
        f = Path(self.dir) / f"in-{day}.jsonl"
        f.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        return pipeline.run_day(day, "file", f, self.dir)

    def q(self, sql):
        con = duckdb.connect(str(Path(self.dir) / "warehouse.duckdb"), read_only=True)
        try:
            return con.execute(sql).fetchall()
        finally:
            con.close()


class SampleTest(unittest.TestCase):
    def test_same_day_gives_same_postings(self):
        self.assertEqual(sample.postings_for(DAY), sample.postings_for(DAY))

    def test_weekend_has_fewer_postings(self):
        self.assertLess(len(sample.postings_for(date(2026, 10, 10))), len(sample.postings_for(date(2026, 10, 9))))


class CleaningTest(Base):
    def test_fields_are_normalized(self):
        self.run_file([posting(country="  Brasil ", remote="100% remoto", seniority=None,
                               title="Sênior Desenvolvedor Backend 🚀",
                               salary={"min": 270000, "max": 216000, "currency": "BRL", "period": "year"})])
        row = self.q("SELECT country_code, remote, seniority, title, salary_min_usd, salary_max_usd, "
                     "salary_was_swapped, role_family FROM core.postings")[0]
        # 216000 BRL a year / 5.4 BRL per USD / 12 months = 3333 USD a month
        self.assertEqual(row, ("BR", "remote", "senior", "Sênior Desenvolvedor Backend", 3333, 4167, True, "backend"))

    def test_description_html_is_stripped_and_skills_found(self):
        self.run_file([posting()])
        self.assertEqual(self.q("SELECT description FROM core.postings")[0][0], "Python and PostgreSQL")
        skills = {r[0] for r in self.q("SELECT skill FROM core.posting_skills")}
        self.assertTrue({"Python", "PostgreSQL"} <= skills, skills)

    def test_rejected_rows_keep_a_reason(self):
        self.run_file([posting(), posting(source_id="F-2", company=""), posting(source_id="F-3", country="Atlantis")])
        self.assertEqual(sorted(r[0] for r in self.q("SELECT reason FROM core.rejected")),
                         ["no company", "unknown country: atlantis"])
        self.assertEqual(self.q("SELECT count(*) FROM core.postings")[0][0], 1)

    def test_reposts_are_counted_once(self):
        self.run_file([posting(),
                       posting(source_id="F-1-r1", company="ACME SpA", published_at="2026-10-06T18:00:00-03:00"),
                       posting(source_id="F-9", published_at="2026-08-01T10:00:00-03:00")])
        self.assertEqual(self.q("SELECT count(*) FROM core.postings")[0][0], 2)  # the August one is a new opening
        self.assertEqual(self.q("SELECT posting_id FROM core.reposts"), [("file:F-1-r1",)])

    def test_same_id_on_two_days_is_one_posting(self):
        self.run_file([posting()], DAY)
        self.run_file([posting()], date(2026, 10, 8))
        self.assertEqual(self.q("SELECT count(*) FROM core.postings")[0][0], 1)
        self.assertEqual(self.q("SELECT reason FROM core.reposts"), [("same id seen again",)])

    def test_implausible_salary_is_dropped_but_posting_kept(self):
        # a local amount mislabeled as USD
        self.run_file([posting(salary={"min": 2500000, "max": 3000000, "currency": "USD", "period": "month"})])
        self.assertEqual(self.q("SELECT salary_mid_usd, salary_dropped FROM core.postings"), [(None, True)])


class QualityGateTest(Base):
    def test_posting_from_the_future_fails_the_run(self):
        with self.assertRaises(pipeline.QualityError) as cm:
            self.run_file([posting(published_at="2026-10-20T10:00:00-03:00")])
        self.assertIn("published no later than the day it was loaded", str(cm.exception))

    def test_empty_day_fails_the_run(self):
        with self.assertRaises(pipeline.QualityError) as cm:
            self.run_file([])
        self.assertIn("raw.postings has rows for", str(cm.exception))

    def test_broken_line_loads_nothing(self):
        self.run_file([posting()])
        bad = Path(self.dir) / "bad.jsonl"
        bad.write_text(json.dumps(posting(source_id="F-2")) + "\n{not json\n", encoding="utf-8")
        with self.assertRaises(json.JSONDecodeError):
            pipeline.run_day(DAY, "file", bad, self.dir)
        self.assertEqual(self.q("SELECT count(*) FROM raw.postings")[0][0], 1)

    def test_cli_returns_3_when_a_check_fails(self):
        f = Path(self.dir) / "future.jsonl"
        f.write_text(json.dumps(posting(published_at="2026-12-01T10:00:00-03:00")) + "\n", encoding="utf-8")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = cli.main(["--data", self.dir, "run", "--date", DAY.isoformat(), "--source", "file", "--input", str(f)])
        self.assertEqual(code, 3)
        self.assertIn("data-quality checks failed", err.getvalue())


class BackfillAndReportTest(Base):
    def test_backfill_is_repeatable_and_matches_daily_runs(self):
        start, end = date(2026, 9, 14), date(2026, 9, 27)
        _, first = pipeline.backfill(start, end, data_dir=self.dir)
        _, again = pipeline.backfill(start, end, data_dir=self.dir)
        self.assertEqual(first, again)
        other = tempfile.mkdtemp()
        try:
            d = start
            while d <= end:
                daily = pipeline.run_day(d, data_dir=other)
                d = date.fromordinal(d.toordinal() + 1)
            self.assertEqual(first, daily)
        finally:
            shutil.rmtree(other, ignore_errors=True)
        self.assertEqual(first["mart.weekly_overview"], 2)
        self.assertEqual(first["raw.postings"],
                         first["core.postings"] + first["core.rejected"] + first["core.reposts"])

    def test_report_pages(self):
        pipeline.backfill(date(2026, 9, 14), date(2026, 10, 1), data_dir=self.dir)
        site = Path(self.dir) / "site"
        weeks = report.build(site, self.dir)
        self.assertEqual([w.isoformat() for w in weeks], ["2026-09-14", "2026-09-21"])  # Sep 28 week not complete
        page = (site / "index.html").read_text(encoding="utf-8")
        self.assertIn("Synthetic data.", page)
        self.assertIn("Week of September 21, 2026", page)
        self.assertIn('href="weeks/2026-09-14.html"', page)
        Balanced().check(page)
        data = json.loads((site / "weeks.json").read_text(encoding="utf-8"))
        self.assertEqual(sorted(data), ["2026-09-14", "2026-09-21"])

    def test_report_escapes_text_from_postings(self):
        self.run_file([posting(company="<script>alert(1)</script> SpA")])
        con = duckdb.connect(str(Path(self.dir) / "warehouse.duckdb"))
        try:
            data = report.collect(con, date(2026, 10, 5))
        finally:
            con.close()
        data["skills"].append({"skill": "<b>x</b>", "category": "c", "postings": 1, "share": 1.0, "share_4w_ago": None})
        page = report.render(data, [date(2026, 10, 5)])
        self.assertNotIn("<b>x</b>", page)
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", page)


def api_job(**over):
    """One job as the Get on Board API answers it (fields trimmed to the ones read)."""
    a = {"title": "Semi Senior Backend Developer", "remote": True, "remote_modality": "remote_local",
         "countries": ["Remote"], "min_salary": 2300, "max_salary": 2500, "published_at": 1796928223,
         "description": "<p>long text</p>",
         "company": {"data": {"attributes": {"name": "Acme SpA", "country": "CL"}}},
         "seniority": {"data": {"attributes": {"locale_key": "semi_senior"}}},
         "tags": {"data": [{"attributes": {"name": "Go"}}, {"attributes": {"name": "AWS"}}]}}
    a.update(over)
    return {"id": "backend-acme-remote", "type": "job", "attributes": a}


class GetOnBoard(Base):
    def test_api_job_becomes_a_raw_posting(self):
        p = getonbrd.to_raw(api_job())
        self.assertEqual(p["source_id"], "backend-acme-remote")
        self.assertEqual(p["country"], "CL")  # "Remote" only: the company's country
        self.assertEqual((p["remote"], p["seniority"]), ("remote", "semi senior"))
        self.assertEqual(p["salary"], {"min": 2300, "max": 2500, "currency": "USD", "period": "month"})
        self.assertEqual(p["tags"], ["Go", "AWS"])
        self.assertEqual(p["description_html"], "")  # posting texts are not kept
        self.assertEqual(p["published_at"], "2026-12-10T18:43:43Z")
        self.assertEqual(p["url"], "https://www.getonbrd.com/jobs/backend-acme-remote")

    def test_named_country_wins_and_missing_salary_stays_empty(self):
        p = getonbrd.to_raw(api_job(countries=["Remote", "Peru"], min_salary=None, max_salary=None,
                                    remote_modality="no_remote", remote=False))
        self.assertEqual((p["country"], p["salary"], p["remote"]), ("Peru", None, "onsite"))

    def test_snapshot_feeds_the_pipeline_day_by_day(self):
        snap = Path(self.dir) / "snap.jsonl"
        jobs = [api_job(), {**api_job(), "id": "other"}, api_job(title="Data Engineer", published_at=1796928223 - 86400)]
        jobs[2]["id"] = "older"
        getonbrd.write_snapshot(snap, [getonbrd.to_raw(j) for j in jobs])
        days, counts = pipeline.backfill(date(2026, 12, 9), date(2026, 12, 10), "getonbrd", self.dir, snap)
        self.assertEqual((days, counts["raw.postings"], counts["core.postings"]), (2, 3, 2))  # "other" is a repost
        con = duckdb.connect(str(Path(self.dir) / "warehouse.duckdb"))
        try:
            data = report.collect(con, date(2026, 12, 7))
        finally:
            con.close()
        data["sources"], data["last_day"] = ["getonbrd"], date(2026, 12, 10)
        page = report.render(data, [date(2026, 12, 7)])
        self.assertIn("Real postings", page)
        self.assertNotIn("Synthetic data.", page)
        Balanced().check(page)

    def test_getonbrd_needs_a_snapshot(self):
        with self.assertRaises(ValueError):
            pipeline.extract(DAY, "getonbrd", None, self.dir)


class Balanced(HTMLParser):
    VOID = {"meta", "br", "rect", "line", "img", "input", "hr", "link"}

    def check(self, text):
        self.stack = []
        self.feed(text)
        self.close()
        if self.stack:
            raise AssertionError(f"unclosed tags: {self.stack}")

    def handle_starttag(self, tag, attrs):
        if tag not in self.VOID:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        pass

    def handle_endtag(self, tag):
        if tag in self.VOID:
            return
        if not self.stack or self.stack[-1] != tag:
            raise AssertionError(f"</{tag}> does not close {self.stack[-1:] or 'anything'}")
        self.stack.pop()


if __name__ == "__main__":
    unittest.main()
