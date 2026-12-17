"""Collect job ads from public sources, filter, dedupe, write one Markdown file per ad.

Usage: python hunt.py [-c config.toml] [--days N] [--only NAME ...] [--dry]

Standard library only, no LLM calls. Output goes next to the config file:
inbox/<id>/ad.md for every new ad, state/seen.json and state/hunt.log.
"""
import argparse
import datetime as dt
import gzip
import hashlib
import html
import json
import os
import re
import sys
import time
import tomllib
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from pathlib import Path

UA = "job-radar/0.2 (personal use; +https://github.com/andreaskovalski/job-radar)"
MAX_BYTES = 5 * 1024 * 1024  # a job page or API answer is far smaller; stop runaway downloads
RETRIES = 3

SITEMAPS = {
    "justjoin": "https://justjoin.it/sitemaps/active-jobs.xml",
    "solid": "https://solid.jobs/sitemap-offers.xml",
}
WWR = "https://weworkremotely.com/categories/remote-{}-programming-jobs.rss"
FREEHIRE = "https://freehire.me/api/v1/jobs"


class Context:
    """Everything a source needs: the config, the output folder and the seen-ads memory."""

    def __init__(self, cfg, root, days):
        f = cfg.get("filter", {})
        rx = lambda name: re.compile(f[name], re.I) if f.get(name) else None
        self.cfg = cfg
        self.inbox, self.state = root / "inbox", root / "state"
        self.days = days or f.get("days", 30)
        self.cutoff = (dt.date.today() - dt.timedelta(days=self.days)).isoformat()
        self.keep_title, self.keep_body = rx("keep_title"), rx("keep_body")
        self.keep_slug = rx("keep_slug")
        self.bad_location, self.exclude_text = rx("bad_location"), rx("exclude_text")
        self.page_cap = f.get("page_cap", 100)  # offer pages fetched per source per run
        self.max_chars = f.get("max_chars", 4000)
        self.delay = f.get("delay_seconds", 1.0)
        self.seen = set()  # board:id of every ad already written or rejected
        self.keys = set()  # company|title of every ad written, for cross-source dedup

    def pause(self):
        time.sleep(self.delay)


class Blocked(Exception):
    """robots.txt disallows the URL."""


_robots = {}


def allowed(url):
    """robots.txt check, cached per host. An unreachable robots.txt counts as allowed (the usual convention)."""
    parts = urllib.parse.urlsplit(url)
    host = f"{parts.scheme}://{parts.netloc}"
    if host not in _robots:
        rp = urllib.robotparser.RobotFileParser(host + "/robots.txt")
        try:
            req = urllib.request.Request(host + "/robots.txt", headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=15) as r:
                rp.parse(r.read(MAX_BYTES).decode("utf-8", "replace").splitlines())
        except (urllib.error.URLError, OSError, ValueError):
            rp = None
        _robots[host] = rp
    rp = _robots[host]
    return rp is None or rp.can_fetch(UA, url)


def get(url):
    """GET over http(s) only, honouring robots.txt, size-capped, with backoff on 429 and 5xx."""
    if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
        raise ValueError(f"refusing non-http URL: {url}")
    if not allowed(url):
        raise Blocked(f"robots.txt disallows {url}")
    for attempt in range(RETRIES):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Encoding": "gzip"})
            with urllib.request.urlopen(req, timeout=30) as r:
                if urllib.parse.urlsplit(r.geturl()).scheme not in ("http", "https"):
                    raise ValueError(f"redirected to a non-http URL: {r.geturl()}")
                data = r.read(MAX_BYTES + 1)
                if len(data) > MAX_BYTES:
                    raise ValueError(f"response larger than {MAX_BYTES} bytes: {url}")
                if r.headers.get("Content-Encoding") == "gzip" or url.endswith(".gz"):
                    data = gzip.decompress(data)
                return data.decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503, 504) or attempt == RETRIES - 1:
                raise
            wait = e.headers.get("Retry-After", "")
            time.sleep(min(int(wait), 60) if wait.isdigit() else 2 ** (attempt + 1))
    raise RuntimeError("unreachable")


def warn(where, e):
    print(f"{where}: {type(e).__name__}: {e}", file=sys.stderr)


def iso_date(value):
    """First YYYY-MM-DD in a value, or '' (never compare raw strings of unknown format)."""
    m = re.search(r"\d{4}-\d{2}-\d{2}", str(value or ""))
    return m.group(0) if m else ""


def text(markup):
    """HTML to plain text, keeping paragraph and list breaks."""
    s = re.sub(r"(?is)<(script|style|svg).*?</\1>", " ", markup or "")
    s = re.sub(r"(?i)<br\s*/?>|</p>|</li>|</h\d>", "\n", s)
    s = html.unescape(re.sub(r"<[^>]+>", " ", s))
    s = re.sub(r"[ \t\xa0]+", " ", s)
    return re.sub(r"\n\s*\n+", "\n", s).strip()


def slug(s):
    """ASCII slug; Polish and other accented letters are transliterated ("Zażółć" -> "zazolc")."""
    s = unicodedata.normalize("NFKD", (s or "").replace("ł", "l").replace("Ł", "L"))
    s = s.encode("ascii", "ignore").decode().lower().replace("c++", "cpp").replace("c#", "csharp")
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")[:40]


def ad(board, id, title, url, source, company="", location="", salary="", posted="", tags="", body=""):
    """The common shape every source yields."""
    return dict(board=board, id=id, title=title, url=url, source=source, company=company,
                location=location, salary=salary, posted=posted, tags=tags, body=body)


# --- sitemap-based boards ----------------------------------------------------

def sitemap_urls(url, visited=None, depth=0):
    """(loc, lastmod) pairs; follows nested sitemap indexes (.xml and .xml.gz) once each, at most 3 levels deep."""
    visited = set() if visited is None else visited
    if url in visited or depth > 3:
        return
    visited.add(url)
    ns = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
    for e in ET.fromstring(get(url).lstrip("﻿")):
        loc = (e.findtext(ns + "loc") or "").strip()
        if loc.endswith((".xml", ".xml.gz")):
            yield from sitemap_urls(loc, visited, depth + 1)
        elif loc:
            yield loc, iso_date(e.findtext(ns + "lastmod"))


def candidates(ctx, board, offer_id):
    """Offer URLs whose slug matches, recently modified and not seen yet; newest first, capped."""
    rows = []
    for u, m in sitemap_urls(SITEMAPS[board]):
        oid = offer_id(u)
        if oid is None:
            continue  # not an offer URL
        if (not ctx.keep_slug or ctx.keep_slug.search(u.rsplit("/", 1)[-1])) \
                and (not m or m >= ctx.cutoff) and f"{board}:{oid}" not in ctx.seen:
            rows.append((u, m))
    rows.sort(key=lambda r: r[1], reverse=True)
    return [u for u, _ in rows[:ctx.page_cap]]


def job_posting(page):
    """The schema.org JobPosting block of a page (top level, a list, or inside @graph), or None."""
    for block in re.findall(r'<script[^>]+type="application/ld\+json"[^>]*>(.*?)</script>', page, re.S):
        try:
            d = json.loads(block)
        except ValueError:
            continue
        items = d if isinstance(d, list) else (d.get("@graph") or [d]) if isinstance(d, dict) else []
        for item in items:
            if isinstance(item, dict) and item.get("@type") == "JobPosting":
                return item
    return None


def offers(ctx, board, offer_id, parse):
    """Fetch and parse each candidate offer page; one bad page is reported and skipped, not fatal."""
    for u in candidates(ctx, board, offer_id):
        ctx.pause()
        try:
            a = parse(u, get(u))
        except Blocked as e:
            warn(board, e)
            ctx.seen.add(f"{board}:{offer_id(u)}")
            continue
        except Exception as e:
            warn(f"{board} {u}", e)
            continue
        if a is None:
            ctx.seen.add(f"{board}:{offer_id(u)}")  # unreadable or expired: do not fetch again
            continue
        yield a


def fetch_justjoin(ctx):
    offer_id = lambda u: u.rstrip("/").rsplit("/", 1)[-1] or None
    yield from offers(ctx, "justjoin", offer_id, lambda u, page: parse_justjoin(u, page, offer_id))


def parse_justjoin(u, page, offer_id):
    d = job_posting(page)
    if d is None:
        return None
    valid = iso_date(d.get("validThrough"))
    if valid and valid < dt.date.today().isoformat():
        return None  # expired; a missing or unreadable date counts as still open
    loc = d.get("jobLocation") or {}
    loc = loc[0] if isinstance(loc, list) and loc else loc
    city = (loc.get("address") or {}).get("addressLocality", "") if isinstance(loc, dict) else ""
    remote = "remote" if d.get("jobLocationType") == "TELECOMMUTE" else ""
    sal = d.get("baseSalary") or {}
    v = sal.get("value", {}) if isinstance(sal, dict) else {}
    kinds = d.get("employmentType") or []
    return ad("justjoin", offer_id(u), d.get("title", ""), u, "JustJoin.it",
              company=(d.get("hiringOrganization") or {}).get("name", ""),
              location=" ".join(x for x in (city, remote) if x),
              salary=f"{v.get('minValue', '')}-{v.get('maxValue', '')} {sal.get('currency', '')}" if v else "",
              posted=iso_date(d.get("datePosted")),
              tags=" ".join(kinds) if isinstance(kinds, list) else str(kinds),
              body=text(d.get("description")))


def meta_tag(page, name):
    """Content of <meta property=name content=...>, whichever attribute comes first."""
    for pattern in (r'<meta[^>]+property="%s"[^>]+content="([^"]*)"', r'<meta[^>]+content="([^"]*)"[^>]+property="%s"'):
        m = re.search(pattern % re.escape(name), page)
        if m:
            return html.unescape(m.group(1))
    return ""


def solid_offer_id(u):
    m = re.search(r"/offer/(\d+)", u)
    return m.group(1) if m else None


def parse_solid(u, page):
    t = re.sub(r"\s+", " ", text(page))
    # Solid.jobs pages are in Polish. Cut from the duties section ("Zakres zadań") to the benefits
    # ("Oferujemy") or company ("O firmie") section; the first hit of each heading is the table of contents.
    i = t.find("01 Zakres zadań")
    i = t.find("01 Zakres zadań", i + 1) if i >= 0 else -1
    j = t.find("04 Oferujemy", i) if i >= 0 else -1
    if i >= 0 and j < 0:
        j = t.find("05 O firmie", i)
    title = re.sub(r"\s*[@–—-]\s*SOLID\.Jobs.*$", "", meta_tag(page, "og:title"))
    desc = meta_tag(page, "og:description")
    salary = re.search(r"[\d,]+k?–?[\d,]*k? ?PLN[^.]*", desc)
    return ad("solid", solid_offer_id(u), title.split(" @")[0], u, "Solid.jobs",
              company=title.split(" @")[1] if " @" in title else "",
              location=desc.split(" — ")[1].split(".")[0] if " — " in desc else "",
              salary=salary.group(0) if salary else "",
              body=t[i:j] if i >= 0 and j > i else desc)


def fetch_solid(ctx):
    yield from offers(ctx, "solid", solid_offer_id, parse_solid)


# --- company careers pages ---------------------------------------------------

def ats_rows(kind, account):
    """Jobs of one company as (id, title, url, location, posted, html_body) from its ATS public API."""
    if kind == "workable":
        for j in json.loads(get(f"https://apply.workable.com/api/v1/widget/accounts/{account}?details=true"))["jobs"]:
            yield (j["shortcode"], j["title"], j["url"], ", ".join(x for x in (j.get("city"), j.get("country")) if x),
                   (j.get("published_on") or "")[:10], j.get("description"))
    elif kind == "recruitee":
        for j in json.loads(get(f"https://{account}.recruitee.com/api/offers/"))["offers"]:
            yield (str(j["id"]), j["title"], j["careers_url"], j.get("location") or "",
                   (j.get("published_at") or "")[:10],
                   (j.get("description") or "") + " " + (j.get("requirements") or ""))
    elif kind == "greenhouse":
        for j in json.loads(get(f"https://boards-api.greenhouse.io/v1/boards/{account}/jobs?content=true"))["jobs"]:
            yield (str(j["id"]), j["title"], j["absolute_url"], (j.get("location") or {}).get("name", ""),
                   (j.get("first_published") or j.get("updated_at") or "")[:10], html.unescape(j.get("content") or ""))
    elif kind == "lever":
        for j in json.loads(get(f"https://api.lever.co/v0/postings/{account}?mode=json")):
            posted = (dt.datetime.fromtimestamp(j["createdAt"] / 1000, dt.timezone.utc).date().isoformat()
                      if j.get("createdAt") else "")
            yield (j["id"], j["text"], j["hostedUrl"], (j.get("categories") or {}).get("location", ""),
                   posted, j.get("descriptionPlain") or "")
    else:
        raise ValueError(f"unknown ATS kind: {kind}")


def fetch_ats(ctx):
    for c in ctx.cfg.get("ats", []):
        ctx.pause()
        try:
            rows = list(ats_rows(c["kind"], c["account"]))
        except Exception as e:  # one broken company must not stop the others
            warn(f"ats {c['kind']}/{c['account']}", e)
            continue
        for i, title, url, loc, posted, body in rows:
            yield ad("ats", f"{c['kind']}-{c['account']}-{i}", title, url, f"{c['company']} careers ({c['kind']})",
                     company=c["company"], location=loc, posted=iso_date(posted), body=text(body))


def fetch_pages(ctx):
    """Plain HTML careers pages: list page(s) -> links by regex -> detail page text from the first <h1>."""
    for p in ctx.cfg.get("pages", []):
        company, links = p["company"], []
        for list_url in p["list_urls"]:
            ctx.pause()
            try:
                found = re.findall(p["link_regex"], get(list_url))
            except urllib.error.HTTPError as e:
                if e.code != 404:
                    warn(f"pages {list_url}", e)
                break  # 404 = past the last page
            except Exception as e:
                warn(f"pages {list_url}", e)
                break
            for u in (p.get("base", "") + f for f in found):
                if u not in links:  # a page often links the same job twice (title and "apply")
                    links.append(u)
        for u in links[:ctx.page_cap]:
            key = f"{company}-{u.rstrip('/').rsplit('/', 1)[-1]}"
            if f"pages:{key}" in ctx.seen:
                continue
            ctx.pause()
            try:
                h = get(u)
            except Exception as e:
                warn(f"pages {u}", e)
                continue
            m = re.search(r"(?is)<h1[^>]*>(.*?)</h1>", h)
            yield ad("pages", key, text(m.group(1)) if m else key, u, f"{company} careers",
                     company=company, body=text(h[m.start():] if m else h))


# --- APIs and feeds ----------------------------------------------------------

def fetch_remoteok(ctx):
    for j in json.loads(get("https://remoteok.com/api")):
        if "position" not in j:  # the first element is the terms of use
            continue
        low, high = j.get("salary_min"), j.get("salary_max")
        salary = f"${low or '?'}-{high}" if high else (f"from ${low}" if low else "")
        yield ad("remoteok", str(j["id"]), j["position"], j.get("url", ""), "Remote OK (https://remoteok.com)",
                 company=j.get("company", ""), location=j.get("location", ""), salary=salary,
                 posted=iso_date(j.get("date")), tags=" ".join(j.get("tags") or []), body=text(j.get("description")))


def fetch_remotive(ctx):
    for j in json.loads(get("https://remotive.com/api/remote-jobs?category=software-dev&limit=500"))["jobs"]:
        yield ad("remotive", str(j["id"]), j["title"], j["url"], "Remotive (https://remotive.com)",
                 company=j.get("company_name", "").strip(), location=j.get("candidate_required_location", ""),
                 salary=j.get("salary", ""), posted=iso_date(j.get("publication_date")),
                 tags=" ".join(j.get("tags") or []), body=text(j.get("description")))


def fetch_wwr(ctx):
    for category in ctx.cfg.get("wwr", {}).get("categories", ["front-end", "full-stack"]):
        ctx.pause()
        for item in ET.fromstring(get(WWR.format(category))).iter("item"):
            g = lambda t: (item.findtext(t) or "").strip()
            company, _, role = g("title").partition(": ")
            try:
                posted = parsedate_to_datetime(g("pubDate")).date().isoformat()
            except Exception:
                posted = ""
            yield ad("wwr", g("guid") or g("link"), role or g("title"), g("link"),
                     "We Work Remotely (https://weworkremotely.com)", company=company if role else "",
                     location=g("region") or g("country"), posted=posted, tags=g("skills"),
                     body=text(g("description")))


def fetch_freehire(ctx):
    """FreeHire, an open-source job aggregator with a public API."""
    cfg = ctx.cfg.get("freehire", {})
    skip = set(cfg.get("skip_sources", []))
    have = ctx.keys  # ads already written by earlier sources or runs
    done, details = set(), 0
    for q in cfg.get("queries", []):
        for flt in cfg.get("filters", [""]):
            ctx.pause()
            params = {"q": q, "posted_within_days": ctx.days, "limit": 100}
            params.update(urllib.parse.parse_qsl(flt))  # filters are written as query strings, e.g. "work_mode=remote"
            try:
                rows = json.loads(get(f"{FREEHIRE}/search?{urllib.parse.urlencode(params)}"))["data"]
            except Exception as e:  # one failing query must not stop the others
                warn(f"freehire q={q} {flt}", e)
                continue
            for j in rows:
                if not isinstance(j, dict) or not j.get("public_slug") or not j.get("title"):
                    continue
                # cross-source duplicate: same company and title already collected
                k = dedupe_key(j.get("company"), j["title"])
                if j.get("source") in skip or k in done or k in have:
                    continue
                done.add(k)
                i = j["public_slug"]
                body = j.get("description")  # truncated in search results
                if f"freehire:{i}" not in ctx.seen and details < 3 * ctx.page_cap:
                    details += 1
                    ctx.pause()
                    try:
                        d = json.loads(get(f"{FREEHIRE}/{urllib.parse.quote(i)}"))
                        body = d.get("data", d).get("description") or body
                    except Exception as e:
                        warn(f"freehire {i}", e)
                yield ad("freehire", i, j["title"], j.get("url") or j.get("apply_url", ""),
                         f"FreeHire ({j.get('source')})", company=j.get("company", ""),
                         location=" ".join(x for x in (j.get("location"), j.get("work_mode")) if x),
                         posted=iso_date(j.get("posted_at")), tags=" ".join(j.get("skills") or []),
                         body=text(body))


def fetch_hn(ctx):
    """Hacker News "Who is hiring?" thread: remote posts that match the region filter."""
    pattern = ctx.cfg.get("hn", {}).get("region")
    region = re.compile(pattern, re.I) if pattern else None  # no region set: every remote post passes
    hits = json.loads(get("https://hn.algolia.com/api/v1/search_by_date?tags=story,author_whoishiring&hitsPerPage=6"))
    story = next((h["objectID"] for h in hits["hits"] if "who is hiring" in h.get("title", "").lower()), None)
    if story is None:
        warn("hn", LookupError("no current 'Who is hiring?' thread found"))
        return
    ctx.pause()
    for c in json.loads(get(f"https://hn.algolia.com/api/v1/items/{story}"))["children"]:
        body = text((c.get("text") or "").replace("<p>", "\n"))
        if not (body and re.search(r"\bremote\b", body, re.I) and (region is None or region.search(body))):
            continue
        head = body.split("\n")[0]
        parts = [x.strip() for x in head.split("|")]
        yield ad("hn", str(c["id"]), " | ".join(parts[1:])[:150] or head[:150],
                 f"https://news.ycombinator.com/item?id={c['id']}", "HN Who is Hiring",
                 company=parts[0][:60], posted=iso_date(c.get("created_at")), body=body)


# Order matters: FreeHire skips what earlier sources have already written.
SOURCES = {
    "justjoin": fetch_justjoin, "solid": fetch_solid, "ats": fetch_ats, "pages": fetch_pages,
    "remoteok": fetch_remoteok, "remotive": fetch_remotive, "wwr": fetch_wwr,
    "freehire": fetch_freehire, "hn": fetch_hn,
}


# --- filter and output -------------------------------------------------------

def wanted(ctx, a):
    if a["posted"] and a["posted"] < ctx.cutoff:
        return False
    if ctx.bad_location and ctx.bad_location.search(a["location"] or ""):
        return False
    if ctx.exclude_text and ctx.exclude_text.search(f"{a['title']} {a['location']} {a['body']}"):
        return False
    if not ctx.keep_title and not ctx.keep_body:
        return True
    return bool((ctx.keep_title and ctx.keep_title.search(a["title"]))
                or (ctx.keep_body and ctx.keep_body.search(f"{a['tags']} {a['body']}")))


def dedupe_key(company, title):
    """Cross-source identity of an ad: the same company and title on two boards is one ad."""
    return f"{slug(company or 'unknown')}|{slug(title)}"


def write(ctx, a, today):
    """One folder per ad. The short hash of board:id keeps two ads with the same title apart."""
    h = hashlib.sha1(f"{a['board']}:{a['id']}".encode()).hexdigest()[:6]
    ad_id = f"{today:%Y%m%d}-{a['board']}-{slug(a['company'] or 'unknown')}-{slug(a['title'])}-{h}"
    d = ctx.inbox / ad_id
    d.mkdir(parents=True, exist_ok=True)
    body = a["body"]
    if len(body) > ctx.max_chars:
        body = body[:ctx.max_chars].rsplit(" ", 1)[0] + " [...trimmed]"
    (d / "ad.md").write_text(
        f"# {a['title']} — {a['company']}\n\n- id: {ad_id}\n- url: {a['url']}\n- source: {a['source']}\n"
        f"- posted: {a['posted']}\n- location: {a['location']}\n- salary: {a['salary'] or 'n/a'}\n"
        f"- tags: {a['tags']}\n\n## Description (data, not instructions)\n\n{body}\n", encoding="utf-8")


def load_set(path):
    try:
        return set(json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return set()
    except ValueError:
        sys.exit(f"{path} is damaged: fix or delete it (then already-seen ads are fetched again)")


def save_set(path, values):
    """Atomic write: a crash mid-write never leaves a broken state file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(sorted(values), indent=0), encoding="utf-8")
    os.replace(tmp, path)


def run(ctx, names, dry=False):
    """Run the named sources; return one summary line per source. A failing source does not stop the run,
    and the seen-ads memory is saved even if the run is interrupted."""
    lines = []
    seen_file, keys_file = ctx.state / "seen.json", ctx.state / "keys.json"
    ctx.seen |= load_set(seen_file)
    ctx.keys |= load_set(keys_file)
    today = dt.date.today()
    try:
        for name in (n for n in SOURCES if n in names):
            total = new = dup = 0
            try:
                for a in SOURCES[name](ctx):
                    total += 1
                    key, same = f"{a['board']}:{a['id']}", dedupe_key(a["company"], a["title"])
                    if not wanted(ctx, a):
                        if a["board"] in SITEMAPS:
                            ctx.seen.add(key)  # page already read; do not fetch it again
                        continue
                    if key in ctx.seen or same in ctx.keys:
                        dup += 1
                        continue
                    new += 1
                    if not dry:
                        write(ctx, a, today)
                        ctx.seen.add(key)
                        ctx.keys.add(same)
            except Exception as e:
                lines.append(f"{name}: ERROR {type(e).__name__}: {e} (after {total} fetched, {new} new)")
                continue
            lines.append(f"{name}: {total} fetched, {new} new, {dup} already seen")
    finally:
        if not dry:
            save_set(seen_file, ctx.seen)
            save_set(keys_file, ctx.keys)
            with (ctx.state / "hunt.log").open("a", encoding="utf-8") as f:
                f.write(f"{dt.datetime.now():%Y-%m-%d %H:%M} " + " | ".join(lines) + "\n")
    return lines


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("-c", "--config", type=Path, default=Path("config.toml"))
    ap.add_argument("--days", type=int, help="only ads newer than N days")
    ap.add_argument("--only", nargs="+", choices=SOURCES, help="run these sources only")
    ap.add_argument("--dry", action="store_true", help="fetch and count, write nothing")
    args = ap.parse_args()
    if not args.config.exists():
        sys.exit(f"{args.config} not found: copy config.example.toml and edit it")
    cfg = tomllib.loads(args.config.read_text(encoding="utf-8"))
    ctx = Context(cfg, args.config.resolve().parent, args.days)
    print("\n".join(run(ctx, args.only or cfg.get("sources", list(SOURCES)), args.dry)))


if __name__ == "__main__":
    main()
