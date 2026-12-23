# -*- coding: utf-8 -*-
"""JPX margin balances (app/adapters/jpx_margin.py): the 過去推移表 page is found
by name, each workbook is told apart by what it is, and the combined table JPX
publishes from 25 September 2026 is read by its stacked headers with the two
summed series built from checked parts. No network, no data/ files."""
import datetime
import pathlib
import tempfile
import unittest
from unittest.mock import patch

from app.adapters import jpx_margin as a
from app.adapters import xlsx

ROOT = pathlib.Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "jpx_margin_combined_20261104.xlsx"

INDEX = u'''
<a href="/markets/statistics-equities/margin/01.html">銘柄別信用取引残高</a>
<a href="/markets/statistics-equities/margin/04.html"><span>信用取引現在高</span></a>
<a href="/markets/statistics-equities/margin/05.html"><span>信用取引現在高　過去推移表</span></a>
'''
INDEX_NO_TEXT = u'''
<a href="/markets/statistics-equities/margin/01.html"><img src="a.png"></a>
<a href="/markets/statistics-equities/margin/05.html"><img src="b.png"></a>
'''


class HistoryPage(unittest.TestCase):
    def test_found_by_link_text_whatever_the_number(self):
        self.assertEqual(a.history_page(INDEX),
                         "https://www.jpx.co.jp/markets/statistics-equities/margin/05.html")

    def test_found_by_page_title_when_links_carry_no_words(self):
        titles = {"https://www.jpx.co.jp/markets/statistics-equities/margin/01.html": u"<title>銘柄別</title>",
                  "https://www.jpx.co.jp/markets/statistics-equities/margin/05.html": u"<title>信用取引現在高　過去推移表 | JPX</title>"}
        self.assertEqual(a.history_page(INDEX_NO_TEXT, fetch_page=lambda u: titles[u]),
                         "https://www.jpx.co.jp/markets/statistics-equities/margin/05.html")

    def test_last_known_address_when_nothing_matches(self):
        self.assertEqual(a.history_page(u"<p>nothing</p>", fetch_page=lambda u: ""), a.PAGE)


class CombinedTable(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.book = xlsx.sheets(FIXTURE.read_bytes())

    def test_layout_is_told_from_the_header_not_the_file_name(self):
        self.assertEqual(a.layout_of(self.book), a.LAYOUT_COMBINED)

    def test_published_figures_and_summed_series(self):
        got = a._read_combined(list(self.book.values())[0])
        week = datetime.date(2026, 10, 30)
        self.assertEqual(got["proprietary.sales.shares"][week], 78597.0)
        self.assertEqual(got["negotiable.sales.shares"][week], 77755.0)
        self.assertEqual(got["total.sales.shares"][week], 349230.0)
        self.assertEqual(got["total.purchases.value"][week], 6505887.0)
        # customers = standardised 委託 (192,876) + negotiable 委託 (77,755)
        self.assertEqual(got["customer.sales.shares"][week], 192876.0 + 77755.0)
        # standardised = 自己 (78,597) + standardised 委託 (192,876)
        self.assertEqual(got["standardized.sales.shares"][week], 78597.0 + 192876.0)
        self.assertNotIn("std-customer.sales.shares", got)
        self.assertEqual(sorted(got), sorted("%s.%s.%s" % (s, side, k)
                                             for s in ("customer", "proprietary", "total", "negotiable", "standardized")
                                             for side in ("sales", "purchases") for k in ("shares", "value")))
        self.assertEqual(min(got["total.sales.shares"]), datetime.date(2026, 9, 25))

    def test_parts_must_make_the_published_total(self):
        book = xlsx.sheets(FIXTURE.read_bytes())
        grid = list(book.values())[0]
        row = [r for r in grid if a._week(xlsx.cell_text(grid[r].get("A"))) == datetime.date(2026, 10, 30)][0]
        grid[row]["N"] = (u"999999", False)
        with self.assertRaises(a.ValidationError) as ctx:
            a._read_combined(grid)
        self.assertIn(u"合計", str(ctx.exception))


WEEK_FIXTURE = ROOT / "tests" / "fixtures" / "jpx_margin_week_20261127.xlsx"
WEEKLY = "".join('<a href="/x-att/%s_mtcurrent.%s">f</a>' % (d, e)
                 for d in ("20261127", "20261120") for e in ("xlsx", "pdf"))


class WeeklyFile(unittest.TestCase):
    def grid(self):
        return list(xlsx.sheets(WEEK_FIXTURE.read_bytes()).values())[0]

    def test_the_weekly_page_is_not_the_history_page(self):
        self.assertTrue(a.weekly_page(INDEX).endswith("/margin/04.html"))
        self.assertEqual(sorted(a.weekly_urls(WEEKLY, a.WEEKLY_PAGE)),
                         [datetime.date(2026, 11, 20), datetime.date(2026, 11, 27)])
        with self.assertRaises(a.ValidationError):
            a.weekly_urls("<p>moved</p>", a.WEEKLY_PAGE)

    def test_figures_are_the_long_run_files_own(self):
        # the row for 2026-11-27 in JPX's long-run file of 1 December 2026
        got, week = a._read_week(self.grid(), "week-20261127"), datetime.date(2026, 11, 27)
        for code, value in (("proprietary.sales.shares", 85426.0), ("proprietary.purchases.value", 2029.0),
                            ("negotiable.purchases.shares", 1766931.0), ("total.sales.value", 669878.0),
                            ("total.purchases.shares", 3264324.0),
                            ("customer.sales.shares", 177286.0 + 89163.0),
                            ("standardized.purchases.value", 2029.0 + 2832092.0)):
            self.assertEqual(got[code], {week: value}, code)
        self.assertEqual(len(got), 20)

    def test_a_file_for_another_week_or_with_a_wrong_figure_is_refused(self):
        with self.assertRaises(a.ValidationError):
            a._read_week(self.grid(), "week-20261204")
        grid = self.grid()
        row = [r for r in grid if a._first_token(xlsx.cell_text(grid[r].get("B"))) == u"信用取引残高合計"][0]
        grid[row]["E"] = (u"999999", False)
        with self.assertRaises(a.ValidationError):
            a._read_week(grid, "week-20261127")

    def test_only_weeks_the_long_run_file_lacks_are_added_and_they_are_kept(self):
        combined, week = FIXTURE.read_bytes(), WEEK_FIXTURE.read_bytes()
        with tempfile.TemporaryDirectory() as d, patch.object(a, "_cache_dir", lambda: d):
            def fetch(page):
                return lambda u: page.encode() if u.endswith(".html") else week
            one = WEEKLY.replace("20261120", "20261023")     # the long-run fixture reaches 30 October
            with patch.object(a.boj_ts, "fetch_bytes", fetch(one)):
                got = a._later_weeks(combined, a.WEEKLY_PAGE)
            self.assertEqual([b["week"] for b in got], ["2026-11-27"])
            # the week leaves the page: the kept copy still supplies it
            with patch.object(a.boj_ts, "fetch_bytes", fetch(one.replace("20261127", "20261016"))):
                kept = a._later_weeks(combined, a.WEEKLY_PAGE)
            self.assertEqual([b["b64"] for b in kept], [b["b64"] for b in got])


if __name__ == "__main__":
    unittest.main()
