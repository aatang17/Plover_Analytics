import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import accounts, page_preview
from app.main import RevalidatedStatic, WEB_DIR


class PagePreviewTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        for override in (
            patch.dict(os.environ, ACCOUNTS_ENABLED="1", ACCOUNTS_ALLOWED_EMAILS=""),
            patch.object(accounts, "DB_PATH", Path(directory.name) / "workspace.db"),
            patch.object(accounts, "_conn", None),
            patch.object(accounts, "_LIVE_SESSIONS", {}),
        ):
            override.start()
            self.addCleanup(override.stop)

    def client(self):
        app = FastAPI()
        app.include_router(accounts.router)
        app.mount("/", RevalidatedStatic(directory=str(WEB_DIR), html=True))
        client = TestClient(app, headers={"User-Agent": "Mozilla/5.0"}, follow_redirects=False)
        self.addCleanup(client.close)
        return client

    def test_preview_survives_prerender_and_returns_to_requested_page(self):
        client = self.client()
        first = client.get("/cpi.html")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.headers["cache-control"], "private, no-store")
        self.assertIn(page_preview.COOKIE, client.cookies)
        self.assertEqual(client.get("/cpi.html?ref=newsletter").status_code, 200)
        self.assertEqual(client.get("/gdp.html").status_code, 200)
        self.assertEqual(client.get("/labour.html").status_code, 200)

        target = "/us-treasury.html?maturity=10y&ref=test"
        blocked = client.get(target)
        self.assertEqual(blocked.status_code, 302)
        self.assertEqual(blocked.headers["cache-control"], "private, no-store")
        location = urlsplit(blocked.headers["location"])
        self.assertEqual(location.path, "/signin.html")
        self.assertEqual(parse_qs(location.query), {"reason": ["page-preview"], "returnTo": [target]})
        self.assertEqual(client.get("/cpi.html").status_code, 200)
        self.assertEqual(client.get("/manual.html").status_code, 200)
        self.assertEqual(client.get(target, headers={"User-Agent": "Googlebot"}).status_code, 200)

        link = accounts.issue_link("reader@example.com", target, "http://testserver/")
        token = parse_qs(urlsplit(link).query)["token"][0]
        session = client.post("/api/v1/account/session", json={"token": token})
        self.assertEqual(session.status_code, 200)
        self.assertEqual(session.json()["returnTo"], target)
        self.assertEqual(client.get(target).status_code, 200)
        self.assertEqual(client.post("/api/v1/account/signout").status_code, 200)
        self.assertEqual(client.get(target).status_code, 302)

        with patch.dict(os.environ, ACCOUNTS_ALLOWED_EMAILS="invited@example.com"):
            self.assertEqual(client.get(target).status_code, 200)

    def test_different_companies_on_one_dashboard_count_separately(self):
        client = self.client()
        first = client.get("/company.html?code=7203")
        self.assertEqual(first.status_code, 200)
        self.assertIn('<meta name="plover-company-preview">', first.text)
        self.assertEqual(client.get("/company.html?ref=test&c=7203&fin=bs").status_code, 200)
        self.assertEqual(client.get("/company.html?code=6758").status_code, 200)
        self.assertEqual(client.get("/company.html?code=8306").status_code, 200)

        target = "/company.html?code=9984&basis=parent"
        blocked = client.get(target)
        self.assertEqual(blocked.status_code, 302)
        self.assertEqual(parse_qs(urlsplit(blocked.headers["location"]).query),
                         {"reason": ["page-preview"], "returnTo": [target]})
        self.assertEqual(client.get("/company.html?code=7203").status_code, 200)

        link = accounts.issue_link("reader@example.com", target, "http://testserver/")
        token = parse_qs(urlsplit(link).query)["token"][0]
        self.assertEqual(client.post("/api/v1/account/session", json={"token": token}).status_code, 200)
        signed_in = client.get(target)
        self.assertEqual(signed_in.status_code, 200)
        self.assertNotIn('name="plover-company-preview"', signed_in.text)

    def test_ticker_spelling_and_view_options_reuse_a_preview(self):
        client = self.client()
        for path in ("/us-stock.html?t=brk.b", "/us-stock.html?view=owners&t=BRK-B",
                     "/us-stock.html?t=AAPL", "/us-stock.html?t=MSFT"):
            self.assertEqual(client.get(path).status_code, 200, path)
        self.assertEqual(client.get("/us-stock.html?t=NVDA").status_code, 302)

    def test_legacy_company_dashboard_slot_binds_to_the_first_page_reopened(self):
        _, cookie = page_preview._open_preview(None, "holdings.html")
        page_preview._open_preview(cookie, "cpi.html")
        page_preview._open_preview(cookie, "gdp.html")
        client = self.client()
        client.cookies.set(page_preview.COOKIE, cookie)
        self.assertEqual(client.get("/holdings.html?c=7239").status_code, 200)
        self.assertEqual(client.get("/holdings.html?c=7046").status_code, 302)
        self.assertEqual(client.get("/holdings.html?c=7239&ref=test").status_code, 200)

    def test_concurrent_requests_share_the_remaining_allowance(self):
        _, cookie = page_preview._open_preview(None, "cpi.html")
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda page: page_preview._open_preview(cookie, page),
                                    ["boj.html", "labour.html", "gdp.html"]))
        self.assertEqual(sum(allowed for allowed, _ in results), 2)
