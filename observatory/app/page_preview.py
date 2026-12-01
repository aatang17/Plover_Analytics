"""The signed-out preview of data dashboards, separate from answer limits."""

import hashlib
import json
import logging
import re
import secrets
import sqlite3
import time
from contextlib import closing
from urllib.parse import urlencode

from fastapi import Request
from fastapi.responses import RedirectResponse

from . import accounts, seo, visits

LIMIT = 3
COOKIE = "pa_page_preview"
MAX_AGE = 365 * 24 * 60 * 60
PRIVATE = "private, no-store"

# Account screens, documentation and shared research material do not use a preview.
PUBLIC_PAGES = {
    "admin.html", "api.html", "assistant.html", "clip.html", "connect.html",
    "contact.html", "datasets.html", "desk.html", "index.html", "manual.html",
    "methodology.html", "my.html", "privacy.html", "researchers.html", "save.html",
    "signin.html", "snapshot.html", "terms.html", "write.html",
}

COMPANY_PARAMS = {
    "agm.html": ("company",),
    "buyback.html": ("c",),
    "company.html": ("code", "c"),
    "customs-lens.html": ("c", "code"),
    "earnings.html": ("c",),
    "facilities.html": ("code",),
    "financials.html": ("c",),
    "governance.html": ("c",),
    "holdings.html": ("c",),
    "ownership.html": ("c",),
    "risks.html": ("c",),
    "shorts.html": ("c",),
    "stakes.html": ("c",),
    "us-companies.html": ("t",),
    "us-company.html": ("t",),
    "us-pay.html": ("t",),
    "us-stock.html": ("t",),
}


def applies(page):
    return (accounts.enabled() and accounts.allowed_emails() is None
            and page.endswith(".html") and page not in PUBLIC_PAGES
            and not seo._VERIFICATION.fullmatch(page))


def _preview_key(page, params):
    names = COMPANY_PARAMS.get(page)
    if not names:
        return page
    # URLSearchParams.get() on the page uses the first occurrence of each name.
    candidates = (params.getlist(name) for name in names)
    company = next((values[0] for values in candidates if values and values[0]), "")
    company = company.strip().upper()
    if names == ("t",):
        company = company.replace(".", "-")
        if page == "us-company.html" and re.fullmatch(r"(?:CIK:)?0*[0-9]{1,10}", company):
            company = company.removeprefix("CIK:").lstrip("0") or "0"
        elif not re.fullmatch(r"[A-Z][A-Z0-9-]{0,9}", company):
            company = ""
    elif not re.fullmatch(r"[0-9A-Z]{4}", company):
        company = "8035" if page == "customs-lens.html" and not company else ""
    return page + "?" + company


def _open_preview(cookie, key, legacy_page=None):
    """Return (allowed, new cookie). A transaction shares the limit across tabs and servers."""
    path = accounts.DB_PATH.with_name("page-previews.sqlite")
    now = int(time.time())
    cookie = cookie if re.fullmatch(r"[\w-]{32}", cookie or "", flags=re.ASCII) else ""
    visitor = hashlib.sha256(cookie.encode()).hexdigest()
    with closing(sqlite3.connect(str(path), timeout=2)) as conn, conn:
        conn.execute("CREATE TABLE IF NOT EXISTS previews ("
                     "visitor TEXT PRIMARY KEY, pages TEXT NOT NULL, expires_at INTEGER NOT NULL)")
        conn.execute("CREATE INDEX IF NOT EXISTS previews_expiry ON previews (expires_at)")
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT pages FROM previews WHERE visitor = ? AND expires_at > ?",
                           (visitor, now)).fetchone() if cookie else None
        if row is None:
            cookie = secrets.token_urlsafe(24)
            visitor = hashlib.sha256(cookie.encode()).hexdigest()
            conn.execute("DELETE FROM previews WHERE expires_at <= ?", (now,))
            conn.execute("INSERT INTO previews VALUES (?, ?, ?)",
                         (visitor, json.dumps([key]), now + MAX_AGE))
            return True, cookie

        pages = json.loads(row[0])
        if key in pages:
            return True, None
        if legacy_page in pages:
            # Old entries only stored the dashboard. Its first visit under
            # the new rules pins that existing slot to the requested page.
            pages[pages.index(legacy_page)] = key
        else:
            if len(pages) >= LIMIT:
                return False, None
            pages.append(key)
        conn.execute("UPDATE previews SET pages = ? WHERE visitor = ?",
                     (json.dumps(pages), visitor))
        return True, None


def apply(page, scope, response):
    response.headers["Cache-Control"] = PRIVATE
    request = Request(scope)
    if request.method != "GET" or visits._is_bot(request.headers.get("user-agent", "")):
        return response
    if accounts.session_is_live(request.cookies.get(accounts.COOKIE)):
        return response
    key = _preview_key(page, request.query_params)
    try:
        allowed, new_cookie = _open_preview(request.cookies.get(COOKIE), key,
                                            legacy_page=page if key != page else None)
    except sqlite3.Error:
        logging.getLogger(__name__).exception("Could not check data page previews")
        return response

    if not allowed:
        target = "/" + page
        if request.url.query:
            target += "?" + request.url.query
        query = urlencode({"reason": "page-preview", "returnTo": target})
        return RedirectResponse("/signin.html?" + query, status_code=302,
                                headers={"Cache-Control": PRIVATE})
    if page == "company.html":
        scope["plover_company_preview"] = True
    if new_cookie:
        response.set_cookie(COOKIE, new_cookie, max_age=MAX_AGE, httponly=True,
                            samesite="lax", secure=seo.is_https(request))
    return response
