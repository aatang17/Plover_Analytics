"""Shared tables are built once however many readers ask (app/build_once.py),
and a new copy of the site builds the US ones before it takes readers."""
import asyncio
import threading
import time
import unittest
from unittest.mock import patch

from app import build_once, main, sec_api, sec_metrics, sec_shares, stock_recipes, us_link


def together(n, fn):
    gate, out = threading.Barrier(n), []

    def run():
        gate.wait()
        out.append(fn())
    threads = [threading.Thread(target=run) for _ in range(n)]
    [t.start() for t in threads]
    [t.join(10) for t in threads]
    return out


class BuildOnceTest(unittest.TestCase):
    def slow(self, calls, value):
        def build(cur):
            calls.append(1)
            time.sleep(0.1)
            return value
        return build

    def test_each_memo_builds_once_for_callers_arriving_together(self):
        for module in (stock_recipes, us_link):
            calls = []
            version = (sec_api, "file_version") if module is stock_recipes else (us_link, "_version")
            with patch.object(version[0], version[1], lambda: "v1"), patch.dict(module._MEMO, clear=True):
                got = together(6, lambda: module._memo(None, "k", self.slow(calls, 7)))
            self.assertEqual((got, len(calls)), ([7] * 6, 1), module.__name__)

    def test_every_filers_ratios_are_built_once(self):
        calls = []
        with patch.object(sec_api, "file_version", lambda: "v1"), patch.dict(sec_metrics._CACHE, clear=True), \
                patch.object(sec_metrics, "_compute_all", self.slow(calls, [{"cik": 1}])), \
                patch.object(sec_shares, "merge_successors", lambda rows: rows):
            got = together(6, lambda: sec_metrics.all_rows(None))
        self.assertEqual((got, len(calls)), ([[{"cik": 1}]] * 6, 1))

    def test_a_failed_build_lets_the_next_caller_try(self):
        with self.assertRaises(ValueError):
            with build_once.building("x"):
                raise ValueError()
        with build_once.building("x"), build_once.building("x"), build_once.building("y"):
            pass
        self.assertEqual(build_once._BUILDS, {})


class WarmBeforeReadersTest(unittest.TestCase):
    def run_warm(self):
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(main._warm_us_tables())
        finally:
            loop.close()

    def test_it_waits_for_the_build(self):
        done = []
        with patch.object(stock_recipes, "warm_pages", lambda: (time.sleep(0.1), done.append(1))):
            self.run_warm()
        self.assertEqual(done, [1])

    def test_a_failed_or_endless_build_still_opens_the_site(self):
        def broken():
            raise RuntimeError("no database")
        with patch.object(stock_recipes, "warm_pages", broken):
            self.run_warm()
        hold = threading.Event()
        with patch.object(stock_recipes, "warm_pages", lambda: hold.wait(5)), patch.object(main, "US_WARM_LIMIT", 0.1):
            began = time.monotonic()
            self.run_warm()
        hold.set()
        self.assertLess(time.monotonic() - began, 2)


if __name__ == "__main__":
    unittest.main()
