"""The FSA results workbooks are found by heading and link words, because their
numbered file names move (app/adapters/fsa_bank_results.py)."""
import unittest

from app.adapters import fsa_bank_results as a

PAGE = u'''<h2 class="mt0"><a id="major banks"></a>主要行等の決算の概要</h2>
<li>（<img src="x.gif"><a href="/status/ginkou_kessan/06.xlsx">2008年３月以降</a>）</li>
<li>（<a href="/status/ginkou_kessan/02.xlsx">2007年９月以前</a>）</li>
<h2 class="mt0"><a id="regional_banks"></a>地域銀行の決算の概要</h2>
<li>過去計数は<a href="/status/ginkou_kessan/03.xlsx">こちら</a></li>'''


class Workbooks(unittest.TestCase):
    def test_found_whatever_they_are_called(self):
        base = "https://www.fsa.go.jp/status/ginkou_kessan/"
        self.assertEqual(a.workbook_urls(PAGE), {"major": base + "06.xlsx", "regional": base + "03.xlsx"})
        self.assertEqual(a.workbook_urls(PAGE.replace("06.xlsx", "11.xlsx"))["major"], base + "11.xlsx")

    def test_a_changed_page_is_refused_not_guessed(self):
        for page in (PAGE.replace(u"地域銀行", u"その他"), PAGE.replace(u"以前", u"")):
            with self.assertRaises(a.ValidationError):
                a.workbook_urls(page)


if __name__ == "__main__":
    unittest.main()
