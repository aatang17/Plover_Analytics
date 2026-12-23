"""A night when the sector holdings are not due still counts as reached, so the
watch does not report a weekly job as stopped (app/backfill.py)."""
import datetime
import pathlib
import tempfile
import unittest
from unittest.mock import patch

import duckdb

from app import backfill, heartbeat


class NotDue(unittest.TestCase):
    def run_with(self, journal):
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / "sec.duckdb"
            con = duckdb.connect(str(path))
            con.execute("CREATE TABLE us_index_snapshots (index_name VARCHAR, as_of DATE)")
            con.execute("INSERT INTO us_index_snapshots VALUES ('S&P 500 Energy (XLE holdings)', ?)",
                        [datetime.date.today() - datetime.timedelta(days=5)])
            con.close()
            seen = []
            with patch.object(backfill, "LIVE_SEC", path), patch.object(heartbeat, "journal", lambda: journal), \
                    patch.object(backfill, "record_check", lambda *a: seen.append(a)), \
                    patch.object(backfill, "fresh_copy", side_effect=AssertionError("not due")):
                backfill.refresh_us_sectors()
        return seen

    def test_recorded_as_unchanged(self):
        self.assertEqual([s[:2] for s in self.run_with({})], [("us-sectors", "unchanged")])

    def test_a_failure_stays_on_record(self):
        seen = self.run_with({"us-sectors": {"outcome": "failed", "detail": "exited 1"}})
        self.assertEqual(seen, [("us-sectors", "failed", "exited 1")])


if __name__ == "__main__":
    unittest.main()
