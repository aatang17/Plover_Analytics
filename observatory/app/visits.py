"""Server-side visit counting: traffic as the server itself sees it.

Script-tag analytics (Plausible, Google Analytics) are blocked by default on
the bank and fund networks this product is aimed at, so they undercount
exactly the readers that matter. Counting inside the app sees every request,
blocker or not, and needs no third party and no cookie banner.

A visitor is HMAC(daily salt, address + user agent), truncated: stable for one
UTC day so a session counts once, unlinkable across days, and not reversible
to an address. No address is ever stored. The salt lives beside the log on the
volume, so a restart does not split a day's visitors in two.

That identity deliberately dies at midnight, which makes "did this reader come
back next week" unanswerable. A reader who accepts the banner is given a
durable random id in a cookie instead, and their events are keyed on a hash of
it: the same person across days, still no address and still nothing that says
who they are. Consent is the whole difference between the two identities, so
the cookie is issued by one endpoint the reader's own click reaches, never set
by the counter as a side effect of serving a page. Declining is recorded the
same way — a stored "no" is what stops the banner asking again.

Two things need no consent and are measured for everyone: the count of readers
active in the last few minutes, which lives in memory and is never written
down, and how long a page was open, which the page reports at the moment it
closes. Neither stores anything on the reader's machine, and both are keyed on
whichever identity that reader already has.

Writes take the same shape as the admin audit trail (see admin_api.py):
append-only JSONL under data/, no DuckDB write path anywhere (CLAUDE.md,
Ingest Guardrails 5), and no failure able to reach a response. Events are
buffered and flushed in batches, so a kill loses at most the live buffer —
immaterial for a visit counter.

The counts are an estimate and the admin page says so: one office behind one
address on one browser version reads as a single visitor, while one person on
a laptop and a phone reads as two.
"""
import binascii
import collections
import datetime
import hashlib
import hmac
import json
import os
import re
import time
import urllib.parse
from threading import Lock

from . import ask_log, db, geoip, visit_orgs

ANALYTICS_DIR = db.DATA_DIR / "analytics"
SALT_PATH = ANALYTICS_DIR / "salt"

VISITOR_CHARS = 12
MAX_PATH_CHARS = 200

# The reader's stored choice, and the durable id that a "yes" buys. The id is
# opaque and random: it is not derived from anything about the reader, so it
# says nothing if it leaks and can be thrown away by clearing cookies.
PING_PATH = "/api/v1/visit/ping"
CONSENT_PATH = "/api/v1/visit/consent"
# One invisible pixel every page's styles ask for (web/assets/tokens.css):
# counted as a browser like any other asset, but never cached, so it still
# arrives when the scripts are blocked and the styles came from the cache.
DRAWN_PATH = "/api/v1/visit/drawn"

CONSENT_COOKIE = "pa_consent"
VISITOR_COOKIE = "pa_vid"
CONSENT_MAX_AGE = 60 * 60 * 24 * 365  # a year, then the choice is asked again
VID_CHARS = 32

# Set on a browser that signs in to the admin console (app/admin_api.py), so
# the team's own reading is left out on any network, a phone included. It
# holds "1" and nothing else. Our addresses (OUR_ADDRESSES) are left out too.
TEAM_COOKIE = "pa_team"
TEAM_MAX_AGE = 60 * 60 * 24 * 365

# A reader's Plover account session (app/accounts.py COOKIE).
SESSION_COOKIE = "pa_session"

# How recently a request must have arrived for its visitor to count as here
# now. Open pages send a keep-alive inside this window, so a reader sitting
# still on one page stays counted; anything without scripts drops off it.
LIVE_SECONDS = 300
LIVE_MAX = 5000
CRAWL_PAGES = 10
CRAWL_SECONDS = 10

# A link we hand out with a tag on it (ploveranalytics.com/?ref=yt) says which
# post or ad a reader came from: the referrer cannot, because the YouTube and
# TikTok apps send none. The tag is read off the address of a page read and
# kept on that event; nothing is stored on the reader's machine. `utm_source`
# is read too, since ad platforms write their own links that way.
SOURCE_PARAMS = ("ref", "utm_source")
_SOURCE_TAG = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}$")
# What a shared page address names. A company code (?c=7203, ?t=AAPL) or the
# dataset on a page that holds several (?dataset=wages-jp on Labour). Only a
# short code is kept. A chart setting, a question or a click id is not: the
# address bar is text anyone can type, and changing the chart does not load
# a new page.
_PAGE_KEYS = ("c", "code", "t")
_PAGE_CODE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,11}$")
_DATASET_CODE = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")
# The tag on every data address a chart's Copy Code writes (format.js).
CODE_TAG = "code"
# Held in memory so a sign-up later the same day can say which tag brought the
# reader (app/accounts.py). Visitor -> (tag, day). Gone on a restart, which
# loses only the tag of a reader who signs up after one.
SOURCES_MAX = 20000

# Gap that ends a session. Thirty minutes is the industry's convention and is
# kept so the number can be compared with anyone else's.
SESSION_GAP_SECONDS = 1800

# A page reported as open for longer than this was left open, not read. Capped
# rather than dropped: the visit happened, and dropping the long tail would
# flatter the median.
MAX_DWELL_SECONDS = 3600

# A reader is engaged once one page was visible this long, by the page's own
# closing report, or when signed in. Loading a page and running its scripts is
# something a scraper driving a browser does too; staying is much rarer.
ENGAGED_SECONDS = 10

# Batch size and age at which the buffer is written out.
FLUSH_EVERY = 25
FLUSH_SECONDS = 60

# Ceiling on how much log a single summary will parse, so the admin page cannot
# be made slow by a year of accumulated traffic.
MAX_LINES = 500000

# Static files are requests, not visits: one page pulls a dozen and they would
# swamp every count on the page.
ASSET_SUFFIXES = (".css", ".js", ".map", ".png", ".jpg", ".jpeg", ".gif",
                  ".svg", ".webp", ".ico", ".woff", ".woff2", ".ttf", ".txt",
                  ".xml", ".csv", ".pdf", ".json")

# Substrings of a user agent that mean "not a person". An absent agent counts
# too: real browsers always send one, so a blank belongs to the platform's
# healthcheck or a script.
BOT_MARKERS = ("bot", "crawler", "spider", "crawl", "slurp", "curl", "wget",
               "python-requests", "httpx", "go-http-client", "java/",
               "okhttp", "headless", "phantom", "monitor", "uptime",
               "pingdom", "healthcheck", "health-check", "kube-probe",
               "railway", "preview", "scraper", "fetcher", "archiver",
               "facebookexternalhit", "embedly", "feedfetcher",
               # Google's own fetchers that do not say "bot": the Search
               # Console inspection tool, the crawler for its other products,
               # the read-aloud renderer and the ownership check. Together they
               # were the largest "readership" on the site for a month.
               "google-inspectiontool", "googleother", "google-read-aloud",
               "google-site-verification", "google favicon", "google-safety",
               "lighthouse", "pagespeed", "webpagetest", "gtmetrix",
               # AI assistants fetching a page on a user's behalf. Still not a
               # reader of this site.
               "chatgpt-user", "claude-user", "perplexity-user",
               "meta-externalagent", "cohere-ai", "anthropic-ai",
               "mistralai-user", "bytespider", "omgili",
               # Libraries and tools that identify themselves honestly.
               "scrapy", "aiohttp", "python-urllib", "python/", "node-fetch",
               "axios/", "libwww", "httpclient", "postman", "insomnia",
               "dataprovider", "censys", "zgrab", "nuclei", "masscan",
               "wappalyzer", "netcraft")

# The fetchers that work for an AI product, and what each one is doing. They
# are automated traffic and are counted as such — none of them is a reader —
# but lumping them in with crawlers and uptime monitors throws away the one
# question worth asking of them: is anything out there answering questions
# about this site, and from which pages?
#
# Three purposes, and they are different facts:
#   training - taking the text to train on. No reader at the other end.
#   search   - building an index that can later cite a page. A reader may
#              follow, and arrives with the assistant's site as the referrer.
#   asked    - fetched right now because a person asked that assistant about
#              this page. The closest thing to a reader in this table, though
#              still not a visit: the person read the answer, not the page.
#
# The label and the purpose are OUR reading of each vendor's published
# documentation, not something the request states. The user agent is, as
# always, a claim anyone can copy.
AI_AGENTS = (
    ("chatgpt-user", "ChatGPT", "asked"),
    ("oai-searchbot", "OpenAI SearchBot", "search"),
    ("gptbot", "OpenAI GPTBot", "training"),
    ("claude-user", "Claude", "asked"),
    ("claude-searchbot", "Claude SearchBot", "search"),
    ("claudebot", "Anthropic ClaudeBot", "training"),
    ("anthropic-ai", "Anthropic", "training"),
    ("perplexity-user", "Perplexity", "asked"),
    ("perplexitybot", "Perplexity", "search"),
    ("duckassistbot", "DuckDuckGo Assist", "search"),
    ("mistralai-user", "Mistral", "asked"),
    ("meta-externalagent", "Meta AI", "training"),
    ("bytespider", "ByteDance", "training"),
    ("amazonbot", "Amazon", "training"),
    ("applebot", "Apple", "search"),
    ("ccbot", "Common Crawl", "training"),
    ("cohere-ai", "Cohere", "training"),
    ("diffbot", "Diffbot", "training"),
    ("youbot", "You.com", "search"),
    ("timpibot", "Timpi", "search"),
    ("omgilibot", "Webz.io", "training"),
)

# Sites where a person asks an assistant a question and can then click through
# to a source. An arrival carrying one of these as its referrer is a reader who
# reached us through an answer — the thing the AI fetchers above are only ever
# a proxy for. Matched on the host, so a country domain counts too.
AI_REFERRER_HOSTS = ("chatgpt.com", "openai.com", "claude.ai", "anthropic.com",
                     "perplexity.ai", "copilot.microsoft.com", "gemini.google.com",
                     "bard.google.com", "you.com", "phind.com", "poe.com",
                     "deepseek.com", "kagi.com", "mistral.ai", "grok.com", "x.ai")

# Substrings of a network operator's name that mean "a data centre, not a
# home or an office". Matched against the DB-IP operator name, lower-cased,
# and used only to keep such visits out of the People figure — they are still
# counted everywhere else. Undercounting is the accepted direction: a reader
# behind iCloud Private Relay leaves through Cloudflare or Akamai and is not
# counted as a person, which the admin page discloses.
#
# "google llc" rather than "google", or Google Fiber's subscribers would be
# machines. "apple" is deliberately absent for the same reason.
HOSTING_MARKERS = ("amazon", "google llc", "google cloud", "microsoft",
                   "digitalocean", "ovh", "hetzner", "linode", "akamai",
                   "cloudflare", "fastly", "scaleway", "tencent", "alibaba",
                   "huawei cloud", "oracle", "m247", "hostroyale", "hostpapa",
                   "vultr", "the constant company", "choopa", "leaseweb",
                   "contabo", "ionos", "godaddy", "psychz", "colocrossing",
                   "quadranet", "zenlayer", "datacamp", "gcore", "g-core",
                   "hostinger", "namecheap", "hostwinds", "kamatera", "upcloud",
                   "equinix", "rackspace", "servers.com", "hostkey", "selectel",
                   "timeweb", "sharktech", "ipxo", "webnx", "limestone", "nocix",
                   "frantech", "ramnode", "hivelocity", "reliablesite",
                   "hostdime", "datacenter", "data center", "hosting", "cloud",
                   "server", "vps", "dedicated", "colocation")

_SALT = []
_BUFFER = []
_LOCK = Lock()
_LAST_FLUSH = [time.monotonic()]

# Visitors already confirmed to be running a browser today. A page render pulls
# styles, scripts and images; a script fetching HTML pulls none — so an asset
# request is the evidence that separates a reader from something wearing a
# browser's user agent. One confirmation per visitor per day is recorded, never
# the assets themselves: a page load is a dozen of them and logging each would
# multiply the log for no extra information.
_BROWSER_DAY = [""]
_BROWSER_SEEN = set()
MAX_BROWSER_SEEN = 100000

# Who is on the site right now: visitor -> what they last asked for and when.
# Memory only, never written to the log — "right now" has no history, and a
# restart that empties it costs five minutes of a number nobody stores.
_LIVE = {}
_SOURCES = {}

# Recent page views, so a page's own reports can be put back with the view they
# belong to. A reader without the cookie is known by address and browser, and
# a phone can open the page over one address and send its "still here" and
# "closed after 21 s" over another (two connections, two exits from the
# carrier). Those reports then arrive as a second visitor who never opened a
# page, and neither half passes the reader test: in the first days of November
# 2026 that was one reader in eight. Entries: [epoch, visitor, path, country,
# network, joined]. Memory only; a restart forgets the last half hour.
VIEWS_MAX = 4000
REJOIN_SECONDS = 1800
ALIASES_MAX = 20000
_VIEWS = collections.deque(maxlen=VIEWS_MAX)
# Visitor a page's report arrived as -> (visitor that opened the page, day).
# A reader matched to their own view is kept too, so a tab left open past the
# half hour is never handed to somebody else's view.
_ALIASES = {}


def _salt():
    """The HMAC key, generated once and kept on the volume."""
    if _SALT:
        return _SALT[0]
    value = b""
    try:
        ANALYTICS_DIR.mkdir(parents=True, exist_ok=True)
        if SALT_PATH.exists():
            with open(str(SALT_PATH), "rb") as f:
                value = f.read().strip()
        if not value:
            value = binascii.hexlify(os.urandom(32))
            with open(str(SALT_PATH), "wb") as f:
                f.write(value + b"\n")
    except OSError as exc:
        # An unwritable volume must never stop the server. A per-boot key
        # still counts today's visitors; it just cannot survive a restart.
        print("VISIT SALT UNAVAILABLE (%s): using a per-boot key" % exc)
        if not value:
            value = binascii.hexlify(os.urandom(32))
    _SALT.append(value)
    return value


def _visitor(ip, user_agent, day):
    mac = hmac.new(_salt(), ("%s|%s|%s" % (day, ip, user_agent)).encode("utf-8"),
                   hashlib.sha256)
    return mac.hexdigest()[:VISITOR_CHARS]


def _stable_visitor(vid):
    """The id of a reader who accepted the cookie, hashed the same way and the
    same width as a daily visitor, so every count downstream is blind to which
    of the two it is holding. Hashed rather than stored raw for one reason: the
    log is then useless to anyone who also has the reader's cookie."""
    mac = hmac.new(_salt(), ("vid|%s" % vid).encode("utf-8"), hashlib.sha256)
    return mac.hexdigest()[:VISITOR_CHARS]


def today():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")


def new_visitor_id():
    return binascii.hexlify(os.urandom(VID_CHARS // 2)).decode("ascii")


def _cookies(headers):
    """Cookie header -> dict. Tolerant on purpose: a malformed cookie from
    somewhere else on the domain must not cost us the counting."""
    jar = {}
    raw = _header(headers, b"cookie")
    for part in raw.split(";"):
        name, sep, value = part.partition("=")
        if sep:
            jar[name.strip()] = value.strip()
    return jar


def _is_ours(ip, headers):
    """Our own machines and the team's signed-in browsers: never counted."""
    return ask_log.is_ours(ip) or _cookies(headers).get(TEAM_COOKIE) == "1"


def _signed_in(headers):
    """Does this browser hold an open Plover account session? Signing in takes
    a link opened from the account's own inbox, which no scraper does, so a
    signed-in visit is a person even from a cloud network or VPN (many
    readers in mainland China reach us through Hong Kong cloud servers).
    Only the yes or no is used; the account is never written to the log."""
    raw = _cookies(headers).get(SESSION_COOKIE)
    if not raw:
        return False
    try:
        from . import accounts
        return accounts.session_is_live(raw)
    except Exception:
        return False


def _member_domain(headers):
    """The email domain of a signed-in reader ("sabacapital.com"), or None.
    The part after the @ only: it says which firm, never which person."""
    raw = _cookies(headers).get(SESSION_COOKIE)
    if not raw:
        return None
    try:
        from . import accounts
        return accounts.session_domain(raw)
    except Exception:
        return None


def _rejoin(visitor, path, country, network, day, claim=True):
    """The visitor whose page view a page's own report (still here, closed
    after N seconds) belongs to. Usually the sender; but when the sender has
    opened no page in the last half hour, the most recent view of the same
    page, from the same country, that no report has claimed yet — the same
    network preferred. Nothing matching: the sender, as before.

    A view from a data centre is never given another network's report: a
    phone moves between home and mobile networks, not into a server farm.
    (2026-11-10: a reader's ping on a Canadian carrier was filed with a
    scraper's 85-page sweep from OVH, which then showed as that reader.)

    `claim` is False for the keep-alive. The page sends one the moment it
    opens, from the address it opened on, and that ping used to mark the view
    as claimed; a phone whose address changed before its five-second report
    then had that report turned away, and the reader vanished from Latest
    Visits (7 readers 5-18 Nov 2026; one on AviationAI from Google, 18 Nov).
    Only a page report claims a view now."""
    now = time.time()
    with _LOCK:
        held = _ALIASES.get(visitor)
        if held and held[1] == day:
            return held[0]
        own, found = False, None
        for entry in reversed(_VIEWS):
            if now - entry[0] > REJOIN_SECONDS:
                break
            if entry[1] == visitor:
                own = True
                if entry[2] == path and claim:
                    entry[5] = True
            elif (not own and entry[2] == path and not entry[5] and country
                  and entry[3] == country
                  and (entry[4] == network or not is_hosting(entry[4]))):
                if found is None or (entry[4] == network and found[4] != network):
                    found = entry
        if own or found is None:
            if own:
                _ALIASES[visitor] = (visitor, day)
            return visitor
        found[5] = True
        _ALIASES[visitor] = (found[1], day)
        while len(_ALIASES) > ALIASES_MAX:
            _ALIASES.pop(next(iter(_ALIASES)))
        return found[1]


def rejoin_state():
    """Memory for rejoined_visitor over one run through the log, in time order."""
    return {"views": collections.deque(), "seen": set(), "alias": {}}


def rejoined_visitor(state, event, at_epoch):
    """The visitor a logged line belongs to, with a report that _rejoin missed
    put back with its page view. Lines logged before 2026-11-18 lost it
    (see `claim` in _rejoin), so the repair is made when the log is read, for
    every figure on the Traffic page, past days included.

    _rejoin's rules, made stricter because the claiming ping was not logged: a
    report from a visitor who opened no page that day joins the latest view of
    the same page, from the same country, in the half hour before, whose own
    visitor never reported on that page and that no other report took. A data
    centre's view only takes a report from that same network."""
    visitor = event.get("visitor")
    visitor = state["alias"].get(visitor, visitor)
    kind = event.get("kind")
    path = event.get("path")
    if kind == "page":
        if not event.get("bot") and (event.get("status") or 0) < 400:
            views = state["views"]
            while views and at_epoch - views[0][0] > REJOIN_SECONDS:
                views.popleft()
            views.append([at_epoch, visitor, path, event.get("country"),
                          event.get("network"), False])
            state["seen"].add(visitor)
        return visitor
    if kind != "dwell" or event.get("rejoined"):
        return visitor
    if visitor in state["seen"]:
        for entry in state["views"]:
            if entry[1] == visitor and entry[2] == path:
                entry[5] = True  # its own view reported: nobody else's report takes it
        return visitor
    country, network = event.get("country"), event.get("network")
    found = None
    for entry in reversed(state["views"]):
        if at_epoch - entry[0] > REJOIN_SECONDS:
            break
        if (entry[2] == path and not entry[5] and country and entry[3] == country
                and (entry[4] == network or not is_hosting(entry[4]))):
            if found is None or (entry[4] == network and found[4] != network):
                found = entry
    if found is None:
        return visitor
    found[5] = True
    state["alias"][event.get("visitor")] = found[1]
    return found[1]


def consent_value(vid, since):
    """What is stored in the visitor cookie: the id, and the day it was
    issued. Carrying the day in the cookie is what makes "reader we already
    knew" answerable without keeping a register of everyone ever seen."""
    return "%s.%s" % (vid, since)


def parse_visitor_cookie(value):
    """(durable visitor id, day it was issued), or (None, None) if the cookie
    does not parse. Anything unreadable is treated as no cookie at all — the
    daily identity still counts that reader, so a mangled value loses the
    detail, never the visit."""
    vid, _, since = (value or "").partition(".")
    if not vid or not vid.isalnum() or len(vid) > 64:
        return None, None
    if len(since) != 10 or since[4] != "-" or since[7] != "-":
        since = None
    return vid, since


def _consented(jar):
    """The reader's durable id, but only where they have said yes to it."""
    if jar.get(CONSENT_COOKIE) != "granted":
        return None, None
    return parse_visitor_cookie(jar.get(VISITOR_COOKIE))


def _touch_live(visitor, path, country, network, scripted=False, member=False,
                drawn=False, page_read=False):
    """Note that this visitor is here, now. Bounded: a flood evicts the
    stalest entries rather than growing without limit.

    A path of None means "still here, on whatever you last had open" — a page
    fetching its own chart data must keep its reader alive without the live
    table claiming somebody is sitting on an API endpoint. `scripted` is set
    by the page's own keep-alive, the proof a browser is showing it;
    `member` says the browser is signed in to a Plover account.
    """
    with _LOCK:
        now = time.time()
        held = _LIVE.get(visitor) or {}
        reads = held.get("reads")
        crawled = held.get("crawled", False)
        if page_read and not crawled:
            if reads is None:
                reads = collections.deque(maxlen=CRAWL_PAGES)
            reads.append(now)
            crawled = _rapid_crawl(reads)
        _LIVE[visitor] = {"at": now, "path": path or held.get("path"),
                          "country": country, "network": network,
                          "scripted": scripted or held.get("scripted", False),
                          "member": member or held.get("member", False),
                          "drawn": drawn or held.get("drawn", False),
                          "opened": (page_read and bool(path)) or held.get("opened", False),
                          "reads": reads, "crawled": crawled}
        if len(_LIVE) > LIVE_MAX:
            for key in sorted(_LIVE, key=lambda k: _LIVE[k]["at"])[:len(_LIVE) - LIVE_MAX]:
                _LIVE.pop(key, None)


def live():
    """Readers active in the last LIVE_SECONDS, and what they have open.

    Counted from memory, so this is the one figure on the traffic page that
    owes nothing to the log — and the one that cannot be asked about the past.
    Uses the same browser evidence and crawl check as the day's totals.
    """
    cutoff = time.time() - LIVE_SECONDS
    with _LOCK:
        rows = [(v, dict(d)) for v, d in _LIVE.items()
                if d["at"] >= cutoff and (d.get("member") or not d.get("crawled"))
                and _is_reader(d.get("scripted") or (d.get("drawn") and d.get("opened")),
                               d.get("network"), d.get("member"))]
        for key in [v for v, d in _LIVE.items() if d["at"] < cutoff - LIVE_SECONDS]:
            _LIVE.pop(key, None)  # swept here, so no timer has to exist
    pages, countries = {}, {}
    for _, d in rows:
        if d.get("path"):
            pages[d["path"]] = pages.get(d["path"], 0) + 1
        if d.get("country"):
            countries[d["country"]] = countries.get(d["country"], 0) + 1

    def top(source):
        out = [{"key": k, "visitors": n} for k, n in source.items()]
        out.sort(key=lambda r: (-r["visitors"], r["key"]))
        return out[:15]

    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    return {
        "at": now.isoformat(timespec="seconds") + "Z",
        "window_seconds": LIVE_SECONDS,
        "visitors": len(rows),
        "pages": top(pages),
        "countries": top(countries),
    }


def record_dwell(scope, path, seconds, view=None, early=False):
    """One page, closed, after this many seconds visible. Reported by the page
    itself at the moment it goes away — the server cannot see reading, only
    requests, and a reader on one page for ten minutes makes none.

    The report is also the evidence that a script ran in a real browser,
    which is one of the three tests behind the People figure in summary().
    An `early` report is sent five seconds into a view, because the closing
    one is often lost: it is that evidence, but not a reading time."""
    try:
        seconds = int(float(seconds))
    except (TypeError, ValueError):
        return
    if seconds <= 0:
        return
    seconds = min(seconds, MAX_DWELL_SECONDS)
    headers = [(k.lower(), v) for k, v in scope.get("headers") or ()]
    user_agent = _header(headers, b"user-agent")
    if _is_bot(user_agent):
        return
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    ip = _client_ip(scope, _header(headers, b"x-forwarded-for"))
    if _is_ours(ip, headers):
        return
    geoip.prepare()
    country, network = geoip.lookup(ip)
    day = now.strftime("%Y-%m-%d")
    path = (path or "/")[:MAX_PATH_CHARS]
    sender = identify(ip, user_agent, headers, day)[0]
    visitor = _rejoin(sender, path, country, network, day)
    event = {
        "at": now.isoformat(timespec="seconds") + "Z",
        "visitor": visitor,
        "kind": "dwell",
        "path": path,
        "seconds": seconds,
        "bot": False,
        "country": country,
        "network": network,
    }
    if early:
        event["early"] = True
    if visitor != sender:
        # Sent from another address than the page view it is filed under.
        event["rejoined"] = True
    # Which page view this belongs to. A page reports again every time it is
    # hidden, so one reading can arrive three times; the id is what lets the
    # longest report win instead of all three being counted as separate reads.
    if view:
        event["view"] = str(view)[:16]
    _record(event)
    with _LOCK:
        if visitor in _LIVE:
            _LIVE[visitor]["scripted"] = True


def heartbeat(scope, path):
    """A page saying it is still open. Touches the live registry and writes
    nothing: a keep-alive every minute would otherwise be the largest thing in
    the log and would tell us nothing the dwell record does not."""
    headers = [(k.lower(), v) for k, v in scope.get("headers") or ()]
    user_agent = _header(headers, b"user-agent")
    if _is_bot(user_agent):
        return
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    ip = _client_ip(scope, _header(headers, b"x-forwarded-for"))
    if _is_ours(ip, headers):
        return
    geoip.prepare()
    country, network = geoip.lookup(ip)
    day = now.strftime("%Y-%m-%d")
    path = (path or "/")[:MAX_PATH_CHARS]
    visitor = _rejoin(identify(ip, user_agent, headers, day)[0], path, country, network, day,
                      claim=False)
    _touch_live(visitor, path, country, network, scripted=True, member=_signed_in(headers))


def identify(ip, user_agent, headers, day):
    """(visitor id, the day their cookie was issued or None, consent state).

    One place decides which of the two identities a request carries, so the
    counter, the keep-alive and the dwell record can never disagree about who
    somebody is.
    """
    jar = _cookies(headers)
    vid, since = _consented(jar)
    if vid:
        return _stable_visitor(vid), since, "granted"
    choice = jar.get(CONSENT_COOKIE)
    return (_visitor(ip, user_agent, day), None,
            "denied" if choice == "denied" else None)


def _header(headers, name):
    for key, value in headers:
        if key == name:
            return value.decode("latin-1")
    return ""


def _client_ip(scope, forwarded):
    """The reader's address, which behind Railway's proxy is the first hop of
    X-Forwarded-For. Used only as HMAC input, never stored or trusted."""
    if forwarded:
        return forwarded.split(",")[0].strip()
    client = scope.get("client")
    return client[0] if client else "unknown"


def page_subject(query_string):
    """("c", "7203") or ("dataset", "wages-jp") when the address names what
    was opened, else None.

    `c` and `code` are a Japanese security code. `t` is a US ticker.
    `dataset` is which dataset a shared page was opened on. The first
    company code present wins, then the dataset. Anything that is not a
    short code is ignored."""
    if isinstance(query_string, bytes):
        query_string = query_string.decode("latin-1")
    try:
        params = urllib.parse.parse_qs(query_string or "", keep_blank_values=False)
    except ValueError:
        return None
    for name in _PAGE_KEYS:
        for value in params.get(name) or ():
            code = value.strip().upper()
            if _PAGE_CODE.match(code):
                return name, code
    for value in params.get("dataset") or ():
        slug = value.strip().lower()
        if _DATASET_CODE.match(slug):
            return "dataset", slug
    return None


def source_tag(query_string):
    """The tag on a shared link (?ref=yt), lower-cased, or None. Anything that
    does not look like a short tag is ignored rather than stored: the address
    bar is text anyone can type."""
    if isinstance(query_string, bytes):
        query_string = query_string.decode("latin-1")
    try:
        params = urllib.parse.parse_qs(query_string or "", keep_blank_values=False)
    except ValueError:
        return None
    for name in SOURCE_PARAMS:
        for value in params.get(name) or ():
            tag = value.strip().lower()
            if _SOURCE_TAG.match(tag):
                return tag
    return None


def _note_source(visitor, tag, day):
    with _LOCK:
        _SOURCES.pop(visitor, None)       # re-inserted last, so the oldest go first
        _SOURCES[visitor] = (tag, day)
        while len(_SOURCES) > SOURCES_MAX:
            _SOURCES.pop(next(iter(_SOURCES)))


def source_of(scope):
    """The tag that brought the reader making this request, if they arrived
    through a tagged link today or yesterday. Asked by the sign-in link request,
    so a new account can be credited to the post or ad that brought it."""
    headers = [(k.lower(), v) for k, v in scope.get("headers") or ()]
    day = today()
    ip = _client_ip(scope, _header(headers, b"x-forwarded-for"))
    visitor, _, _ = identify(ip, _header(headers, b"user-agent"), headers, day)
    yesterday = (datetime.date.fromisoformat(day) - datetime.timedelta(days=1)).isoformat()
    with _LOCK:
        held = _SOURCES.get(visitor)
    if held and held[1] in (day, yesterday):
        return held[0]
    # The daily identity changes at midnight UTC: look under yesterday's too.
    if visitor == _visitor(ip, _header(headers, b"user-agent"), day):
        with _LOCK:
            held = _SOURCES.get(_visitor(ip, _header(headers, b"user-agent"), yesterday))
        if held and held[1] == yesterday:
            return held[0]
    return None


def _referrer_host(referer, host):
    """(sending site, came from our own pages).

    Only the sending host is kept: enough to tell Substack from a search
    engine, without recording the page someone came from. The port is stripped
    from both sides before comparing, or every click inside a host:port
    deployment reads as an external referral.

    The second value is what separates the two ways a request can carry no
    site: one of our own pages fetching its chart data, and somebody arriving
    with no referring link at all. Recording only the first made those
    identical, so direct arrivals were invisible and in-page fetches were
    counted as API use.
    """
    if not referer:
        return None, False
    rest = referer.split("://", 1)[-1]
    sender = rest.split("/", 1)[0].split("@")[-1].split(":")[0].lower()
    if not sender:
        return None, False
    if sender == (host or "").split(":")[0].lower():
        return None, True
    return sender[:MAX_PATH_CHARS], False


def _is_bot(user_agent):
    if not user_agent.strip():
        return True
    agent = user_agent.lower()
    for marker in BOT_MARKERS:
        if marker in agent:
            return True
    return False


def ai_agent(user_agent):
    """(label, purpose) for an AI product's fetcher, or (None, None).

    Checked in AI_AGENTS order, which puts the specific names first: a
    user-initiated fetch and a training crawler from the same vendor share a
    prefix, and the wrong one matching would report a reader's question as a
    scrape.
    """
    agent = (user_agent or "").lower()
    if not agent:
        return None, None
    for marker, label, purpose in AI_AGENTS:
        if marker in agent:
            return label, purpose
    return None, None


def is_ai_referrer(host):
    """Did this arrival come from an assistant's answer?"""
    if not host:
        return False
    name = host.lower()
    for domain in AI_REFERRER_HOSTS:
        if name == domain or name.endswith("." + domain):
            return True
    return False


def is_hosting(network):
    """True when the network operator is a cloud, host or CDN — somewhere a
    machine lives, not a reader. None (address not placed) is not hosting, but
    it is not a person either: a reader needs a placed network."""
    if not network:
        return False
    if network == geoip.RELAY_NETWORK:
        # Apple's iCloud Private Relay: Safari readers whose addresses are
        # Cloudflare's, Akamai's or Fastly's, told apart by Apple's own list.
        return False
    name = network.lower()
    for marker in HOSTING_MARKERS:
        if marker in name:
            return True
    return False


def _is_reader(browser, network, member=False):
    """The test for a real reader, used by every figure on the Traffic page:
    there is browser evidence from a placed network that is not a data
    centre. Each part is evidence a
    scraper does not usually produce; none of it is proof. Deliberately strict
    — the figure is meant to be believed, not to be large.

    A browser signed in to a Plover account (`member`) passes on any network:
    the account was opened from its own inbox, stronger evidence than any of
    the three, and the readers it lets in are the ones the network test
    wrongly took for machines — people on a VPN or a cloud proxy."""
    if member:
        return True
    return bool(browser and network and not is_hosting(network)
                and not is_google_machine(network))


def _page_read(event):
    """A completed page request. Markdown counts towards the crawl rate."""
    return (event.get("kind") == "page" and event.get("status") in (200, 304)
            and not (event.get("path") or "").lower().endswith(ASSET_SUFFIXES))


def _html_read(event):
    """Actual HTML navigations eligible for credit from browser assets."""
    path = (event.get("path") or "/").lower()
    return (_page_read(event) and (path == "/" or path.endswith(".html")
            or path == "/research" or (path.startswith(("/p/", "/research/"))
                                       and not path.endswith(".md"))))


def _rapid_crawl(times):
    """Ten page reads within ten seconds, regardless of log write order."""
    ordered = sorted(times)
    return any(ordered[i] - ordered[i - CRAWL_PAGES + 1] <= CRAWL_SECONDS
               for i in range(CRAWL_PAGES - 1, len(ordered)))


def _kind(path):
    """What was asked for. None means "do not count at all"."""
    if path.startswith("/admin") or path.startswith("/desk") or path.startswith("/clip"):
        return None  # the console, the research desk and Send to Plover are not traffic
    if path.startswith("/healthz"):
        return None  # the proxy asks every second; that is not a reader
    if path == DRAWN_PATH:
        return "asset"
    if path.startswith(PING_PATH) or path.startswith(CONSENT_PATH):
        # The page telling us it is open, and the reader answering the banner.
        # Both are handled where they land; counting them here would turn one
        # reader on one page into a steady stream of API calls.
        return None
    if path.startswith("/api/v1") or path.startswith("/api/openapi"):
        return "api"
    if path.startswith("/mcp"):
        return "mcp"
    lowered = path.lower()
    for suffix in ASSET_SUFFIXES:
        if lowered.endswith(suffix):
            return "asset"
    return "page"


def _month_path(when):
    return ANALYTICS_DIR / ("visits-%s.jsonl" % when.strftime("%Y-%m"))


def _flush_locked():
    """Write the buffer out, grouped by the month each event belongs to.
    Never raises: an unwritable log must not take the site down."""
    if not _BUFFER:
        return
    batch, _BUFFER[:] = list(_BUFFER), []
    _LAST_FLUSH[0] = time.monotonic()
    by_month = {}
    for event in batch:
        by_month.setdefault(event["at"][:7], []).append(event)
    try:
        ANALYTICS_DIR.mkdir(parents=True, exist_ok=True)
        for month, events in by_month.items():
            path = ANALYTICS_DIR / ("visits-%s.jsonl" % month)
            with open(str(path), "a", encoding="utf-8") as f:
                for event in events:
                    f.write(json.dumps(event, ensure_ascii=False) + "\n")
    except OSError as exc:
        print("VISIT LOG WRITE FAILED (%s): %d event(s) dropped" % (exc, len(batch)))


def flush():
    with _LOCK:
        _flush_locked()


def _record(event):
    with _LOCK:
        _BUFFER.append(event)
        due = (len(_BUFFER) >= FLUSH_EVERY
               or time.monotonic() - _LAST_FLUSH[0] >= FLUSH_SECONDS)
        if due:
            _flush_locked()


def _confirm_browser(visitor, day):
    """True the first time today that this visitor fetches an asset."""
    with _LOCK:
        if _BROWSER_DAY[0] != day:
            _BROWSER_DAY[0] = day
            _BROWSER_SEEN.clear()
        if visitor in _BROWSER_SEEN:
            return False
        if len(_BROWSER_SEEN) >= MAX_BROWSER_SEEN:
            return False  # bounded; a busier day simply confirms fewer
        _BROWSER_SEEN.add(visitor)
        return True


def observe(scope, status, seconds=None):
    """Note one finished request. Called from the middleware's finally block,
    so every exit path is counted and none can raise into the response. A
    question to the box is also written, without the visitor, to the ask log
    (app/ask_log.py); `seconds` is how long the answer took."""
    if scope.get("obs_synthetic"):
        return  # the cache warm-up driving the app at boot, not a reader
    method = scope.get("method")
    if method not in ("GET", "POST"):
        return
    path = (scope.get("path") or "/")[:MAX_PATH_CHARS]
    kind = _kind(path)
    if kind is None:
        return
    if kind == "page" and method == "POST":
        return  # a form post is not a page read
    if kind == "asset" and method != "GET":
        return

    headers = [(k.lower(), v) for k, v in scope.get("headers") or ()]
    user_agent = _header(headers, b"user-agent")
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    day = now.strftime("%Y-%m-%d")
    ip = _client_ip(scope, _header(headers, b"x-forwarded-for"))
    if _is_ours(ip, headers):
        # Left out of every count; the ask log alone notes our questions, as "us".
        if path in ask_log.PATHS and not _is_bot(user_agent):
            ask_log.record(scope, status, seconds, now, ours=True)
        return
    # Derived here, while the address is still in hand, and stored in place of
    # it — the address itself goes no further than this function.
    geoip.prepare()
    country, network = geoip.lookup(ip)
    visitor, since, choice = identify(ip, user_agent, headers, day)

    if kind == "asset":
        if status not in (200, 304):
            return
        bot = _is_bot(user_agent)
        first = _confirm_browser(visitor, day)
        if not bot and (path == DRAWN_PATH or first):
            _touch_live(visitor, None, country, network, drawn=True)
        if not first:
            return
        _record({
            "at": now.isoformat(timespec="seconds") + "Z",
            "visitor": visitor,
            "kind": "browser",
            "country": country,
            "network": network,
            "bot": bot,
        })
        return

    sender, internal = _referrer_host(_header(headers, b"referer"),
                                      _header(headers, b"host"))
    bot = _is_bot(user_agent)
    member = not bot and _signed_in(headers)
    label, purpose = ai_agent(user_agent)
    event = {
        "at": now.isoformat(timespec="seconds") + "Z",
        "visitor": visitor,
        "path": path,
        "kind": kind,
        "status": status,
        "ref": sender,
        "internal": internal,
        "country": country,
        "network": network,
        "bot": bot,
    }
    # Which AI product asked for this, and why. Recorded on the event rather
    # than worked out when reading, so a vendor renaming its crawler next year
    # does not silently rewrite what last year's traffic was.
    if label:
        event["agent"] = label
        event["agent_purpose"] = purpose
    if kind == "page" and not bot:
        tag = source_tag(scope.get("query_string"))
        if tag:
            event["src"] = tag
            _note_source(visitor, tag, day)
        subject = page_subject(scope.get("query_string"))
        if subject:
            event["subject_key"], event["subject"] = subject
    elif kind == "api":
        # Copy Code tags its addresses (&ref=code); Stata, R and pandas then
        # fetch them, usually looking like scripts, so the tag is kept either way.
        tag = source_tag(scope.get("query_string"))
        if tag:
            event["src"] = tag
    # Only recorded when the reader has answered the banner: the absence of
    # these two is what "has not chosen yet" looks like in the log.
    if choice:
        event["consent"] = choice
    if since:
        event["since"] = since
    if member:
        event["member"] = True
        domain = _member_domain(headers)
        if domain:
            event["member_domain"] = domain[:MAX_PATH_CHARS]
    _record(event)
    if kind == "page" and not bot:
        with _LOCK:
            _VIEWS.append([time.time(), visitor, path, country, network, False])
    if not bot:
        _touch_live(visitor, path if _html_read(event) else None, country, network,
                    member=member, page_read=_page_read(event))
        if path in ask_log.PATHS:
            # A reader's question is sent by our own page, from a network that
            # is not a data centre; anything else is a machine asking.
            ask_log.record(scope, status, seconds, now,
                           machine=not internal or not _is_reader(True, network, member))


class VisitCounter(object):
    """ASGI middleware. Install it OUTSIDE the response cache: a cache hit
    never reaches the routers, and a reader served from memory is still a
    reader."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        seen = {"status": 0}
        began = time.monotonic()

        async def watched(message):
            if message["type"] == "http.response.start":
                seen["status"] = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, watched)
        finally:
            try:
                observe(scope, seen["status"], time.monotonic() - began)
            except Exception as exc:  # noqa: BLE001 — counting is never fatal
                print("VISIT COUNT FAILED (%s)" % exc)


# --- reading back ------------------------------------------------------------

def _log_files():
    if not ANALYTICS_DIR.exists():
        return []
    return sorted(ANALYTICS_DIR.glob("visits-*.jsonl"))


def counting_since():
    """The day counting actually began, read from the oldest log file.

    Distinct from the first event inside a window, which for any window
    starting after that day is just the window's own start — reporting that as
    "counting since" would claim the counter is younger than it is.
    """
    files = _log_files()
    if not files:
        return None
    try:
        with open(str(files[0]), encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    return json.loads(line)["at"][:10]
                except (ValueError, KeyError, TypeError):
                    continue
    except OSError:
        return None
    return None


def _months_in_window(start, end):
    months, cursor = set(), start
    while cursor <= end:
        months.add(cursor.strftime("%Y-%m"))
        cursor += datetime.timedelta(days=1)
    months.add(end.strftime("%Y-%m"))
    return months


_DAY_BASE = {}


def _epoch(at):
    """"2026-09-16T08:30:00Z" -> seconds. Written out rather than handed to
    strptime because this runs once per line and a half-million lines of
    strptime is seconds of wall clock on the admin page."""
    day = at[:10]
    base = _DAY_BASE.get(day)
    if base is None:
        stamp = datetime.datetime(int(day[:4]), int(day[5:7]), int(day[8:10]),
                                  tzinfo=datetime.timezone.utc)
        base = _DAY_BASE[day] = int(stamp.timestamp())
    return base + int(at[11:13]) * 3600 + int(at[14:16]) * 60 + int(at[17:19])


def visitor_of(event):
    return event.get("visitor") or ""


def _median(values):
    if not values:
        return None
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2.0


def _sessions(activity):
    """One visitor's timestamps -> the sessions they sat in.

    A session ends when nothing is asked for for half an hour. Its length is
    the span of what it contains, so a session of one page is zero seconds
    long and is counted separately rather than averaged in as a very short
    read — that is the bounce, and it is a different fact.
    """
    lengths, pages, single = [], [], 0
    for stamps in activity.values():
        stamps.sort()
        run = [stamps[0]]
        for stamp in stamps[1:]:
            if stamp - run[-1] > SESSION_GAP_SECONDS:
                lengths.append(run[-1] - run[0])
                pages.append(len(run))
                single += 1 if len(run) == 1 else 0
                run = [stamp]
            else:
                run.append(stamp)
        lengths.append(run[-1] - run[0])
        pages.append(len(run))
        single += 1 if len(run) == 1 else 0
    return lengths, pages, single


# Where publications live. The old versions of an article are the same article.
PUBLICATION_PATHS = ("/research", "/p/")
_VERSION_SUFFIX = re.compile(r"/v\d+$")


# --- daily totals kept between loads -----------------------------------------
#
# The admin Traffic page used to re-read every line of the window on each load
# (about 390,000 lines, 7 s on the server in October 2026). The log is
# append-only and each line belongs to one UTC day, so the totals for a day are
# folded once and kept here; a load reads only the lines written since the
# last one, then adds up the days in its window. Everything a day holds can be
# added to another day's: counts sum, visitor sets join, timestamps append.
# Held in memory only: a restart reads the files again from the start.

_DAY_KEEP = 400            # days of totals held; the window is at most 365
_FOLD_LOCK = Lock()
_FILES = {}                # str(path) -> {"offset", "tail", "lines", "unreadable"}
_DAYS = {}                 # "YYYY-MM-DD" -> that day's totals (_new_day)


def _reader_totals():
    """What a day adds to the Traffic page. Real readers only (_is_reader)."""
    return {
        "visitors": set(), "engaged": set(), "pageviews": 0,
        "pages": {}, "refs": {}, "sources": {}, "countries": {}, "networks": {},
        "direct": {"views": 0, "visitors": set()}, "direct_networks": {}, "direct_pages": {},
        "ask_hits": [], "ai_referred": {"views": 0, "visitors": set()},
        "dwell_views": {}, "activity": {},
        "stable_since": {}, "stable": set(),
        "consent": {"granted": 0, "denied": 0, "unanswered": 0},
        # Page reads by signed-in readers, by their email domain (_count_org).
        "domains": {},
    }


def _count_org(source, key, event, at):
    """One page read into an organisation's row: which pages, from where, when."""
    row = source.setdefault(key, {"views": 0, "visitors": set(), "pages": {},
                                  "countries": {}, "last": None})
    row["views"] += 1
    row["visitors"].add(event.get("visitor"))
    path = event.get("path") or "/"
    row["pages"][path] = row["pages"].get(path, 0) + 1
    if event.get("country"):
        row["countries"][event["country"]] = row["countries"].get(event["country"], 0) + 1
    if row["last"] is None or at > row["last"]:
        row["last"] = at


def _join_org(into, row):
    into["views"] += row["views"]
    into["visitors"] |= row["visitors"]
    for name in ("pages", "countries"):
        for key, n in row[name].items():
            into[name][key] = into[name].get(key, 0) + n
    if row["last"] and (into["last"] is None or row["last"] > into["last"]):
        into["last"] = row["last"]


def _new_day():
    d = _reader_totals()
    d.update({
        # Left out of every figure, and counted only so the page can say how
        # much was left out: robot requests, and visits that failed the test.
        "bots": 0, "left_out": 0,
        # Of those left out: signed-out visitors whose page did report in from
        # a real browser, but from a cloud network. Some are people on a VPN,
        # some are scrapers driving a browser; shown apart, never counted in.
        "cloud_browsers": 0,
        # Browser evidence can follow a page request, so the day's events
        # wait here until it is settled.
        # probe: visitor -> [script reported, network, signed in].
        "raw": {}, "probe": {}, "drawn": set(), "browser_only": set(),
        "dirty": False, "settled": None,
        "first": None, "last": None,
        # Reports put back with their page views as the day is read
        # (rejoined_visitor); let go once the day is settled.
        "rejoin": rejoin_state(),
        # Publication pages for the Writer Desk (_fold_publication). Kept apart
        # from the reader totals, which _settle rebuilds and these do not join.
        "pub_views": [], "pub_drawn": set(), "pub_dwell": {},
        # Data fetched by a command from a chart's Copy Code (&ref=code), by
        # network. Counted before the robot test: Stata and R are scripts.
        "code_runs": {},
        # Page reads from networks that name an organisation (visit_orgs).
        # Kept apart like the publication pages: a bank's network often stops
        # the page's own report, so these do not wait for the reader test;
        # the summary says how many of their visitors also passed it.
        "orgs": {},
    })
    return d


def _count(source, key, visitor):
    row = source.setdefault(key, {"views": 0, "visitors": set()})
    row["views"] += 1
    if visitor:
        row["visitors"].add(visitor)


def is_google_machine(network):
    """A request from Google's own network: its page renderers and link
    checkers send a browser's user agent and a Google search as the referrer,
    so they read as readers arriving from Google. In October 2026 they were 83
    of the 189 such "visitors", nearly all placed in Canada. Matched on the
    operator, which a user agent cannot fake; Google Fiber's subscribers are
    "Google Fiber", not "Google LLC"."""
    return (network or "").strip().lower().startswith("google llc")


def _fold(d, event, at):
    """Add one log line to its day `d`. A robot is only counted; anything else
    waits with its visitor until the day is settled (_settle)."""
    if d["first"] is None or at < d["first"]:
        d["first"] = at
    if d["last"] is None or at > d["last"]:
        d["last"] = at
    if (event.get("kind") == "api" and event.get("src") == CODE_TAG
            and not is_google_machine(event.get("network"))):
        _count(d["code_runs"], event.get("network") or "", event.get("visitor"))
    # Decided when the log is read, not stamped when it was written, so the
    # weeks logged before the rule existed are cleaned up too.
    if event.get("bot") or is_google_machine(event.get("network")):
        d["bots"] += 1
        return
    visitor = event.get("visitor")
    if not visitor:
        return  # nothing to test, so never shown as a reader
    if d.get("rejoin") is not None:
        joined = rejoined_visitor(d["rejoin"], event, _epoch(at))
        if joined != visitor:
            event = dict(event, visitor=joined, rejoined=True)
            visitor = joined
    _fold_publication(d, event, at)
    if (event.get("kind") == "page" and (event.get("status") or 0) < 400
            and visit_orgs.kind(event.get("network")) in (visit_orgs.ORGANISATION, visit_orgs.SECURITY)
            and not (event.get("path") or "").lower().endswith(ASSET_SUFFIXES + (".md",))):
        # The .md copies of pages are read by scripts and assistants, not people.
        _count_org(d["orgs"], event["network"], event, at)
    probe = d["probe"].setdefault(visitor, [False, None, False])
    if event.get("kind") == "dwell":
        probe[0] = True
    if event.get("kind") == "browser":
        d["drawn"].add(visitor)
    if event.get("network"):
        probe[1] = event["network"]
    if event.get("member"):
        probe[2] = True
    if d["settled"] is not None:
        # A line for a day already settled: it can only add to a known reader.
        if visitor in d["settled"]:
            _fold_reader(d, event, at, visitor in d["browser_only"])
        return
    d["raw"].setdefault(visitor, []).append((event, at))
    d["dirty"] = True


def _fold_publication(d, event, at):
    """Add a read of a publication page to its day, for the Writer Desk.

    Not the Traffic page's test. That one needs the page's own script to have
    reported in, and these pages did not load the script before November 2026,
    so a reader who opened one article and left would never pass it. Here a
    view is a page served on a placed network that is not a data centre, to a
    visitor whose browser drew a page that day: it fetched the styles or the
    pixel, its script called us, or it is signed in. Scrapers that say they
    are Chrome fetch the HTML alone (24 of the 30 "readers" of one article in
    November 2026). The same test for every month: the asset note is logged
    since counting began. Robots are already gone (_fold)."""
    kind = event.get("kind")
    if (kind in ("browser", "dwell") or event.get("member")
            or (kind == "api" and event.get("internal"))):
        d["pub_drawn"].add(event.get("visitor"))
    path = event.get("path") or ""
    if not path.startswith(PUBLICATION_PATHS):
        return
    if kind == "dwell":
        seconds = event.get("seconds")
        # A data centre's report is a link scanner's as often as a reader's
        # (LinkedIn's runs on Microsoft's cloud); reports carry a network
        # since November 2026, and older ones are kept as before.
        if is_hosting(event.get("network")):
            return
        if isinstance(seconds, (int, float)) and seconds > 0 and not event.get("early"):
            key = event.get("view") or ("%s|%s" % (visitor_of(event), at))
            held = d["pub_dwell"].get(key)
            if not held or seconds > held[1]:
                d["pub_dwell"][key] = (path, seconds)
        return
    # A redirect is not a read: the page it leads to is counted when it loads.
    if kind != "page" or event.get("status") not in (200, 304):
        return
    network = event.get("network")
    if not network or is_hosting(network):
        return
    # Counted when read (publication_stats): the proof usually lands after the view.
    sender = event.get("ref") or ("site" if event.get("internal") else "direct")
    d["pub_views"].append((event["visitor"], path, sender, event.get("country")))


def _settle(d, final):
    """Rebuild the day's totals from the visitors who pass the reader test.
    A `final` day takes no more lines, so its waiting events are let go and
    only its list of readers is kept."""
    if d["settled"] is not None or not (d["dirty"] or final):
        return
    readers, browser_only = set(), set()
    for visitor, (scripted, network, member) in d["probe"].items():
        drawn = visitor in d["drawn"]
        if not _is_reader(scripted or drawn, network, member):
            continue
        events = d["raw"].get(visitor, ())
        if not member and _rapid_crawl(_epoch(at) for event, at in events if _page_read(event)):
            continue
        if not scripted and not member:
            if not any(_html_read(event) for event, _ in events):
                continue
            browser_only.add(visitor)
        readers.add(visitor)
    d["browser_only"] = browser_only
    d.update(_reader_totals())
    for visitor in readers:
        for event, at in d["raw"].get(visitor, ()):
            _fold_reader(d, event, at, visitor in browser_only)
    d["left_out"] = len(d["probe"]) - len(readers)
    d["cloud_browsers"] = sum(1 for v, (scripted, network, _) in d["probe"].items()
                              if v not in readers and (scripted or v in d["drawn"])
                              and is_hosting(network))
    d["dirty"] = False
    if final:
        d["settled"], d["raw"], d["rejoin"] = readers, {}, None


def _fold_reader(d, event, at, browser_only=False):
    """Add one of a reader's log lines to its day's totals `d`."""
    kind = event.get("kind")
    if browser_only and kind == "page" and not _html_read(event):
        return
    visitor = event.get("visitor")
    if event.get("path") in ask_log.PATHS:
        d["ask_hits"].append((at, visitor))
    # Not traffic, just the note that this visitor rendered a page.
    if kind == "browser":
        return
    # Nor is a closing page report traffic: the page view it belongs to was
    # counted when the page was asked for.
    if kind == "dwell":
        seconds = event.get("seconds")
        if isinstance(seconds, (int, float)) and seconds > 0 and not event.get("early"):
            if seconds >= ENGAGED_SECONDS:
                d["engaged"].add(visitor)
            key = event.get("view") or ("%s|%s" % (visitor_of(event), at))
            held = d["dwell_views"].get(key)
            if not held or seconds > held[1]:
                d["dwell_views"][key] = (event.get("path") or "/", seconds)
        return
    d["visitors"].add(visitor)
    if event.get("member"):
        d["engaged"].add(visitor)
    # Older records predate the in-page flag and cannot be told apart; they
    # are left out of the direct count rather than guessed at.
    knows_origin = "internal" in event
    in_page = bool(event.get("internal"))

    # A reader is somebody moving around the site: pages they asked for, and
    # the chart data their own page fetched, which is the only proof a tab is
    # still being used.
    if kind == "page" or (kind == "api" and in_page):
        d["activity"].setdefault(visitor, []).append(_epoch(at))
    if event.get("since"):
        d["stable_since"].setdefault(visitor, event["since"])
        d["stable"].add(visitor)

    # Everything below is about page reads: a referrer answers "how did
    # someone get here", and in-page chart fetches would otherwise drown it.
    # A file a page loads (the map's .json was logged as a page until
    # 2026-10-28) is not a page anybody reads.
    if kind != "page" or (event.get("status") or 0) >= 400:
        return
    if (event.get("path") or "").lower().endswith(ASSET_SUFFIXES):
        return
    d["pageviews"] += 1
    choice = event.get("consent") or "unanswered"
    if choice in d["consent"]:
        d["consent"][choice] += 1
    _count(d["pages"], event.get("path") or "/", visitor)
    sender = event.get("ref")
    if event.get("src"):
        _count(d["sources"], event["src"], visitor)
    if sender:
        _count(d["refs"], sender, visitor)
        if is_ai_referrer(sender):
            d["ai_referred"]["views"] += 1
            d["ai_referred"]["visitors"].add(visitor)
    elif knows_origin and not in_page:
        # No referring link: typed, bookmarked, or opened from a mail or
        # messaging app, which strip the header.
        d["direct"]["views"] += 1
        d["direct"]["visitors"].add(visitor)
        for source, key in ((d["direct_networks"], event.get("network")),
                            (d["direct_pages"], event.get("path"))):
            if key:
                _count(source, key, visitor)
    for source, key in ((d["countries"], event.get("country")),
                        (d["networks"], event.get("network"))):
        if key:
            _count(source, key, visitor)
    if event.get("member_domain"):
        _count_org(d["domains"], event["member_domain"], event, at)


def _reset_folds():
    _FILES.clear()
    _DAYS.clear()


def _read_new(paths, budget):
    """Fold the lines written to `paths` since the last read, newest file
    first, at most `budget` lines in all. Returns True when a file still has
    lines left unread. A file that shrank or changed under an earlier read
    sends everything back to the start, never a partly wrong total."""
    left = False
    for path in sorted(paths, reverse=True):
        key = str(path)
        state = _FILES.get(key)
        try:
            with open(key, "rb") as f:
                if state:
                    f.seek(0, 2)
                    size = f.tell()
                    tail = state["tail"]
                    ok = size >= state["offset"]
                    if ok and tail:
                        f.seek(state["offset"] - len(tail))
                        ok = f.read(len(tail)) == tail
                    if not ok:
                        _reset_folds()
                        return _read_new(paths, budget)
                else:
                    state = _FILES[key] = {"offset": 0, "tail": b"", "lines": 0, "unreadable": 0}
                f.seek(state["offset"])
                while True:
                    if budget <= 0:
                        left = left or bool(f.read(1))
                        break
                    raw = f.readline()
                    if not raw:
                        break
                    if not raw.endswith(b"\n"):
                        break               # a line still being written: the next read takes it
                    state["offset"] += len(raw)
                    state["tail"] = raw[-64:]
                    line = raw.strip()
                    if not line:
                        continue
                    state["lines"] += 1
                    budget -= 1
                    try:
                        event = json.loads(line)
                        at = event["at"]
                        day = at[:10]
                    except (ValueError, KeyError, TypeError):
                        state["unreadable"] += 1
                        continue
                    d = _DAYS.get(day)
                    if d is None:
                        d = _DAYS[day] = _new_day()
                    _fold(d, event, at)
        except OSError:
            continue
    return left


def _join(into, row):
    into["views"] += row["views"]
    into["visitors"] |= row["visitors"]


def _window_totals(start, today, wanted):
    """The window's totals, added up from the days in it."""
    with _FOLD_LOCK:
        paths = [p for p in _log_files()
                 if p.name[len("visits-"):-len(".jsonl")] in wanted]
        truncated = _read_new(paths, MAX_LINES)
        oldest = (today - datetime.timedelta(days=_DAY_KEEP)).isoformat()
        for day in [k for k in _DAYS if k < oldest]:
            del _DAYS[day]
        # A day before yesterday takes no more lines once its file has been
        # read to the end; today and yesterday are rebuilt as lines arrive.
        open_from = (today - datetime.timedelta(days=1)).isoformat()
        for day, d in _DAYS.items():
            _settle(d, not truncated and day[:7] in wanted and day < open_from)
        w = _new_day()
        w["daily"] = {}
        w["stable_days"] = {}
        cursor = start
        while cursor <= today:
            day = cursor.isoformat()
            cursor += datetime.timedelta(days=1)
            d = _DAYS.get(day)
            if d is None:
                continue
            # Never more than the readers: a report whose page view was never
            # logged says somebody stayed, but not on what.
            engaged = d["engaged"] & d["visitors"]
            w["daily"][day] = {"visitors": set(d["visitors"]), "engaged": engaged,
                               "pageviews": d["pageviews"]}
            for k in ("pageviews", "bots", "left_out", "cloud_browsers"):
                w[k] += d[k]
            w["visitors"] |= d["visitors"]
            w["engaged"] |= engaged
            for k in ("pages", "refs", "sources", "countries", "networks", "direct_networks", "direct_pages"):
                for key, row in d[k].items():
                    _join(w[k].setdefault(key, {"views": 0, "visitors": set()}), row)
            for key, row in d["code_runs"].items():
                _join(w["code_runs"].setdefault(key, {"views": 0, "visitors": set()}), row)
            for k in ("orgs", "domains"):
                for key, row in d[k].items():
                    _join_org(w[k].setdefault(key, {"views": 0, "visitors": set(), "pages": {},
                                                    "countries": {}, "last": None}), row)
            _join(w["direct"], d["direct"])
            _join(w["ai_referred"], d["ai_referred"])
            w["ask_hits"].extend(d["ask_hits"])
            for key, held in d["dwell_views"].items():
                have = w["dwell_views"].get(key)
                if not have or held[1] > have[1]:
                    w["dwell_views"][key] = held
            for v, stamps in d["activity"].items():
                w["activity"].setdefault(v, []).extend(stamps)
            for v, since in d["stable_since"].items():
                w["stable_since"].setdefault(v, since)
            for v in d["stable"]:
                w["stable_days"].setdefault(v, set()).add(day)
            for k in w["consent"]:
                w["consent"][k] += d["consent"][k]
            if d["first"] and (w["first"] is None or d["first"] < w["first"]):
                w["first"] = d["first"]
            if d["last"] and (w["last"] is None or d["last"] > w["last"]):
                w["last"] = d["last"]
        w["lines_read"] = sum(_FILES[str(p)]["lines"] for p in paths if str(p) in _FILES)
        w["unreadable"] = sum(_FILES[str(p)]["unreadable"] for p in paths if str(p) in _FILES)
        w["truncated"] = truncated
        return w


def summary(days=30, top=15):
    """Real readers over the last `days` UTC days, for the admin Traffic page.

    Visitors qualify through a reading report, a successful HTML load with
    browser assets, or a signed-in account. The totals exclude identified
    robots and rapid unsigned crawls.
    """
    flush()  # so the page shows the requests that just arrived
    days = max(1, min(int(days), 365))
    today = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None).date()
    start = today - datetime.timedelta(days=days - 1)
    wanted = _months_in_window(start, today)

    w = _window_totals(start, today, wanted)
    daily = w["daily"]
    ask_hits = w["ask_hits"]  # (at, visitor) for each question to the box (the questions themselves are in ask_log)
    stable_since, stable_days = w["stable_since"], w["stable_days"]
    first_event, last_event = w["first"], w["last"]

    # A day before counting began is UNKNOWN, not zero: padding the window
    # back to its requested length with zeros would draw weeks of invented
    # quiet. A day after it with no readers is a true zero.
    began = counting_since() or (first_event[:10] if first_event else None)
    series = []
    cursor = start
    while cursor <= today:
        key = cursor.isoformat()
        bucket = daily.get(key)
        if began is None or key < began:
            series.append({"date": key, "visitors": None, "engaged": None, "pageviews": None})
        else:
            series.append({
                "date": key,
                "visitors": len(bucket["visitors"]) if bucket else 0,
                "engaged": len(bucket["engaged"]) if bucket else 0,
                "pageviews": bucket["pageviews"] if bucket else 0,
            })
        cursor += datetime.timedelta(days=1)

    dwell, page_dwell = [], {}
    for page_path, seconds in w["dwell_views"].values():
        dwell.append(seconds)
        page_dwell.setdefault(page_path, []).append(seconds)

    session_lengths, session_pages, single_page = _sessions(w["activity"])
    # New here means "accepted the cookie inside this window"; returning means
    # the cookie predates it. Read off the day each cookie was issued, which
    # the cookie itself carries — no register of past readers is kept.
    returning = sum(1 for since in stable_since.values() if since < start.isoformat())
    repeat = sum(1 for seen in stable_days.values() if len(seen) > 1)
    days_seen = [len(seen) for seen in stable_days.values()]

    def ranked(source, dwell_by=None):
        rows = [{"key": k, "views": v["views"], "visitors": len(v["visitors"])}
                for k, v in source.items()]
        if dwell_by is not None:
            for row in rows:
                seen = dwell_by.get(row["key"]) or []
                row["dwell_median"] = _median(seen)
                row["dwell_samples"] = len(seen)
        rows.sort(key=lambda r: (-r["views"], r["key"]))
        return rows[:max(1, min(int(top), 100))]

    # Tagged links: how many arrived through each, and how many of those went
    # on to ask the box something. Sign-ups are added by the admin route, from
    # the accounts store this module does not read.
    askers = set(v for _, v in ask_hits)
    source_rows = []
    for key, v in w["sources"].items():
        source_rows.append({"key": key, "views": v["views"], "visitors": len(v["visitors"]),
                            "asked": len(v["visitors"] & askers)})
    source_rows.sort(key=lambda r: (-r["visitors"], r["key"]))

    # Copy Code commands run in Stata, R or Python: requests, the distinct
    # machines that sent them, and the networks, named where they belong to
    # an organisation such as a university.
    code_users = set()
    code_networks = []
    for key, v in w["code_runs"].items():
        code_users |= v["visitors"]
        code_networks.append({"key": key or "Unknown network", "runs": v["views"],
                              "users": len(v["visitors"]),
                              "organisation": bool(key) and visit_orgs.kind(key) == visit_orgs.ORGANISATION})
    code_networks.sort(key=lambda r: (-r["runs"], r["key"]))

    referrer_rows = ranked(w["refs"])
    for row in referrer_rows:
        row["ai"] = is_ai_referrer(row["key"])

    direct = w["direct"]
    files = _log_files()
    return {
        # The front page's question box: searches and questions from its own
        # log, which holds no visitor; readers per day from this one.
        "ask": ask_log.summary(days, start, today, ask_hits),
        "window_days": days,
        "from": start.isoformat(),
        "to": today.isoformat(),
        "counting_since": began,
        "pageviews": sum(d["pageviews"] or 0 for d in series),
        "visitors": len(w["visitors"]),
        # Of those, the ones who stayed on a page or were signed in.
        "engaged": len(w["engaged"]),
        "engaged_seconds": ENGAGED_SECONDS,
        # What every figure here leaves out, so a small number can be read.
        "left_out": {"visits": w["left_out"], "robot_requests": w["bots"],
                     "cloud_browsers": w["cloud_browsers"]},
        "daily": series,
        "top_pages": ranked(w["pages"], page_dwell),
        "top_referrers": referrer_rows,
        "sources": source_rows[:100],
        "code_runs": {"runs": sum(r["runs"] for r in code_networks), "users": len(code_users),
                      "networks": code_networks[:50]},
        # Arrivals carrying no referring link, and the only things known about
        # them. Without this the referrer table silently omits most arrivals
        # and an empty table reads as broken detection.
        "direct": {"views": direct["views"], "visitors": len(direct["visitors"])},
        "direct_networks": ranked(w["direct_networks"]),
        "direct_pages": ranked(w["direct_pages"]),
        # How long a page stayed open, and how long a visit lasted. The first
        # is reported by the page, the second read off the request log; both
        # are medians, because one tab left open for a day would carry an
        # average on its own.
        "dwell": {
            "samples": len(dwell),
            "median_seconds": _median(dwell),
        },
        "sessions": {
            "samples": len(session_lengths),
            "median_seconds": _median([n for n in session_lengths if n > 0]),
            "measurable": len([n for n in session_lengths if n > 0]),
            "single_page": single_page,
            "pages_median": _median(session_pages),
        },
        # Readers carrying a cookie, which is the only population that can be
        # followed from one day to the next.
        "people": {
            "known": len(stable_since),
            "returning": returning,
            "new": len(stable_since) - returning,
            "repeat": repeat,
            "days_median": _median(days_seen),
        },
        # What share of page reads came from a reader who had answered the
        # banner at all. Without it the cookie figures read as the whole
        # readership rather than the part of it that said yes.
        "consent": w["consent"],
        # Readers who followed a citation here out of an AI assistant's answer.
        "ai_referrals": {"views": w["ai_referred"]["views"],
                         "visitors": len(w["ai_referred"]["visitors"])},
        "top_countries": ranked(w["countries"]),
        "top_networks": ranked(w["networks"]),
        # Who the readers were, as far as the network or a signed-in reader's
        # email domain says: see app/visit_orgs.py for how a name is sorted.
        "organisations": _org_rows(w["orgs"], readers=w["visitors"]),
        "member_domains": _org_rows(w["domains"]),
        "geoip": geoip.status(),
        "first_event": first_event,
        "last_event": last_event,
        "log_files": len(files),
        "log_bytes": sum(p.stat().st_size for p in files if p.exists()),
        "lines_read": w["lines_read"],
        "unreadable_lines": w["unreadable"],
        "truncated": w["truncated"],
    }


def _org_rows(source, readers=None, top=200):
    """An organisation's (or email domain's) row for the Traffic page. With
    `readers`, the rows are networks, and `confirmed` is how many of their
    visitors also passed the reader test."""
    rows = []
    for key, row in source.items():
        pages = sorted(row["pages"].items(), key=lambda kv: (-kv[1], kv[0]))
        countries = sorted(row["countries"].items(), key=lambda kv: (-kv[1], kv[0]))
        out = {"key": key, "views": row["views"], "visitors": len(row["visitors"]),
               "last": row["last"], "countries": [c for c, _ in countries[:3]],
               "pages": [{"path": p, "views": n} for p, n in pages[:10]]}
        if readers is not None:
            out["name"] = visit_orgs.label(key)
            out["kind"] = visit_orgs.kind(key)
            out["confirmed"] = len(row["visitors"] & readers)
        rows.append(out)
    rows.sort(key=lambda r: (r["last"] or ""), reverse=True)
    return rows[:top]


def publication_stats(pages, days=30, top=15):
    """Views of a publication's pages over the last `days` UTC days, for the
    Writer Desk's Statistics tab. `pages` maps a page's address to the row it
    counts towards, so the caller decides what this person may see."""
    flush()
    days = max(1, min(int(days), 365))
    today = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None).date()
    start = today - datetime.timedelta(days=days - 1)
    wanted = _months_in_window(start, today)
    truncated = _window_totals(start, today, wanted)["truncated"]
    began = counting_since()

    rows, seen, seconds = {}, set(), {}
    refs, countries, dwell = {}, {}, {}
    series = []
    cursor = start
    with _FOLD_LOCK:
        while cursor <= today:
            key = cursor.isoformat()
            cursor += datetime.timedelta(days=1)
            d = _DAYS.get(key) or {}
            views = 0
            drawn = d.get("pub_drawn") or set()
            for visitor, path, sender, country in d.get("pub_views") or ():
                target = pages.get(_VERSION_SUFFIX.sub("", path.rstrip("/")))
                if target is None or visitor not in drawn:
                    continue
                held = rows.setdefault(target, {"views": 0, "visitors": set()})
                held["views"] += 1
                held["visitors"].add(visitor)
                seen.add(visitor)
                views += 1
                refs[sender] = refs.get(sender, 0) + 1
                if country:
                    countries[country] = countries.get(country, 0) + 1
            for view, held in (d.get("pub_dwell") or {}).items():
                if view not in dwell or held[1] > dwell[view][1]:
                    dwell[view] = held
            # A day before counting began is unknown, not zero.
            series.append({"date": key, "views": None if began is None or key < began else views})
    for path, secs in dwell.values():
        target = pages.get(_VERSION_SUFFIX.sub("", path.rstrip("/")))
        if target is not None:
            seconds.setdefault(target, []).append(secs)

    def ranked(source):
        out = [{"key": k, "views": n} for k, n in source.items()]
        out.sort(key=lambda r: (-r["views"], r["key"]))
        return out[:top]

    every = [s for held in seconds.values() for s in held]
    return {
        "from": start.isoformat(),
        "to": today.isoformat(),
        "counting_since": began,
        "truncated": truncated,
        "views": sum(r["views"] for r in rows.values()),
        "readers": len(seen),
        "reading_median": _median(every),
        "reading_samples": len(every),
        # A page can report reading time with no counted view: its view was on
        # a day outside the window, or on a network the view test leaves out.
        "rows": dict((k, {"views": rows[k]["views"] if k in rows else 0,
                          "readers": len(rows[k]["visitors"]) if k in rows else 0,
                          "reading_median": _median(seconds.get(k) or []),
                          "reading_samples": len(seconds.get(k) or [])})
                     for k in set(rows) | set(seconds)),
        "daily": series,
        "referrers": ranked(refs),
        "countries": ranked(countries),
    }
