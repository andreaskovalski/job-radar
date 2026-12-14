"""Collect job ads from public sources, filter, dedupe, write one Markdown file per ad.

Usage: python hunt.py [-c config.toml] [--days N] [--only NAME ...] [--dry]

Standard library only, no LLM calls. Output goes next to the config file:
inbox/<id>/ad.md for every new ad, state/seen.json and state/hunt.log.
"""
import argparse
import datetime as dt
import html
import json
import re
import sys
import time
import tomllib
import urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from pathlib import Path

UA = "job-radar/0.1 (personal use)"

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
        self.seen = set()

    def pause(self):
        time.sleep(self.delay)


def get(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=30) as r:
        return r.read().decode("utf-8", "replace")


def text(markup):
    """HTML to plain text, keeping paragraph and list breaks."""
    s = re.sub(r"(?is)<(script|style|svg).*?</\1>", " ", markup or "")
    s = re.sub(r"(?i)<br\s*/?>|</p>|</li>|</h\d>", "\n", s)
    s = html.unescape(re.sub(r"<[^>]+>", " ", s))
    s = re.sub(r"[ \t\xa0]+", " ", s)
    return re.sub(r"\n\s*\n+", "\n", s).strip()


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:40]


def ad(board, id, title, url, source, company="", location="", salary="", posted="", tags="", body=""):
    """The common shape every source yields."""
    return dict(board=board, id=id, title=title, url=url, source=source, company=company,
                location=location, salary=salary, posted=posted, tags=tags, body=body)


# --- sitemap-based boards ----------------------------------------------------

def sitemap_urls(url):
    """(loc, lastmod) pairs; follows nested sitemap indexes."""
    ns = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
    for e in ET.fromstring(get(url).lstrip("﻿")):
        loc = (e.findtext(ns + "loc") or "").strip()
        if loc.endswith(".xml"):
            yield from sitemap_urls(loc)
        elif loc:
            yield loc, (e.findtext(ns + "lastmod") or "")[:10]


def candidates(ctx, board, offer_id):
    """Offer URLs whose slug matches, recently modified and not seen yet; newest first, capped."""
    rows = [(u, m) for u, m in sitemap_urls(SITEMAPS[board])
            if (not ctx.keep_slug or ctx.keep_slug.search(u.rsplit("/", 1)[-1]))
            and (not m or m >= ctx.cutoff)
            and f"{board}:{offer_id(u)}" not in ctx.seen]
    rows.sort(key=lambda r: r[1], reverse=True)
    return [u for u, _ in rows[:ctx.page_cap]]


def job_posting(page):
    """The schema.org JobPosting block of a page, or None."""
    for block in re.findall(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', page, re.S):
        try:
            d = json.loads(block)
        except ValueError:
            continue
        if isinstance(d, dict) and d.get("@type") == "JobPosting":
            return d
    return None


def fetch_justjoin(ctx):
    offer_id = lambda u: u.rsplit("/", 1)[-1]
    for u in candidates(ctx, "justjoin", offer_id):
        ctx.pause()
        d = job_posting(get(u))
        if d is None or (d.get("validThrough") or "9") < dt.date.today().isoformat():
            ctx.seen.add("justjoin:" + offer_id(u))  # unreadable or expired: do not fetch again
            continue
        loc = d.get("jobLocation") or {}
        loc = loc[0] if isinstance(loc, list) and loc else loc
        city = (loc.get("address") or {}).get("addressLocality", "") if isinstance(loc, dict) else ""
        remote = "remote" if d.get("jobLocationType") == "TELECOMMUTE" else ""
        sal = d.get("baseSalary") or {}
        v = sal.get("value", {}) if isinstance(sal, dict) else {}
        yield ad("justjoin", offer_id(u), d.get("title", ""), u, "JustJoin.it",
                 company=(d.get("hiringOrganization") or {}).get("name", ""),
                 location=" ".join(x for x in (city, remote) if x),
                 salary=f"{v.get('minValue', '')}-{v.get('maxValue', '')} {sal.get('currency', '')}" if v else "",
                 posted=(d.get("datePosted") or "")[:10],
                 tags=" ".join(d.get("employmentType") or []),
                 body=text(d.get("description")))


def fetch_solid(ctx):
    offer_id = lambda u: u.split("/offer/")[1].split("/")[0]
    for u in candidates(ctx, "solid", offer_id):
        ctx.pause()
        h = get(u)
        meta = lambda n: html.unescape(
            (re.search(r'<meta[^>]+property="%s"[^>]+content="([^"]*)"' % n, h) or [0, ""])[1])
        t = re.sub(r"\s+", " ", text(h))
        # The page is in Polish. Cut from the duties section to the benefits section;
        # the first hit of each heading is the table of contents.
        i = t.find("01 Zakres zadań")
        i = t.find("01 Zakres zadań", i + 1) if i >= 0 else -1
        j = t.find("04 Oferujemy", i) if i >= 0 else -1
        if i >= 0 and j < 0:
            j = t.find("05 O firmie", i)
        title = re.sub(r"\s*[@–—-]\s*SOLID\.Jobs.*$", "", meta("og:title"))
        desc = meta("og:description")
        yield ad("solid", offer_id(u), title.split(" @")[0], u, "Solid.jobs",
                 company=title.split(" @")[1] if " @" in title else "",
                 location=desc.split(" — ")[1].split(".")[0] if " — " in desc else "",
                 salary=(re.search(r"[\d,]+k?–?[\d,]*k? ?PLN[^.]*", desc) or [""])[0],
                 body=t[i:j] if i >= 0 and j > i else desc)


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
            posted = dt.datetime.fromtimestamp(j["createdAt"] / 1000).date().isoformat() if j.get("createdAt") else ""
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
            print(f"ats {c['kind']}/{c['account']}: {type(e).__name__}: {e}", file=sys.stderr)
            continue
        for i, title, url, loc, posted, body in rows:
            yield ad("ats", f"{c['kind']}-{c['account']}-{i}", title, url, f"{c['company']} careers ({c['kind']})",
                     company=c["company"], location=loc, posted=posted, body=text(body))


def fetch_pages(ctx):
    """Plain HTML careers pages: list page(s) -> links by regex -> detail page text from the first <h1>."""
    for p in ctx.cfg.get("pages", []):
        company, links = p["company"], []
        for list_url in p["list_urls"]:
            ctx.pause()
            try:
                found = re.findall(p["link_regex"], get(list_url))
            except Exception:
                break  # past the last page
            links += [u for u in (p.get("base", "") + f for f in found) if u not in links]
        for u in links[:ctx.page_cap]:
            key = f"{company}-{u.rstrip('/').rsplit('/', 1)[-1]}"
            if f"pages:{key}" in ctx.seen:
                continue
            ctx.pause()
            try:
                h = get(u)
            except Exception as e:
                print(f"pages {u}: {type(e).__name__}: {e}", file=sys.stderr)
                continue
            m = re.search(r"(?is)<h1[^>]*>(.*?)</h1>", h)
            yield ad("pages", key, text(m.group(1)) if m else key, u, f"{company} careers",
                     company=company, body=text(h[m.start():] if m else h))


# --- APIs and feeds ----------------------------------------------------------

def fetch_remoteok(ctx):
    for j in json.loads(get("https://remoteok.com/api")):
        if "position" not in j:  # the first element is the terms of use
            continue
        yield ad("remoteok", str(j["id"]), j["position"], j.get("url", ""), "Remote OK (https://remoteok.com)",
                 company=j.get("company", ""), location=j.get("location", ""),
                 salary=f"${j['salary_min']}-{j['salary_max']}" if j.get("salary_max") else "",
                 posted=j.get("date", "")[:10], tags=" ".join(j.get("tags") or []), body=text(j.get("description")))


def fetch_remotive(ctx):
    for j in json.loads(get("https://remotive.com/api/remote-jobs?category=software-dev&limit=500"))["jobs"]:
        yield ad("remotive", str(j["id"]), j["title"], j["url"], "Remotive (https://remotive.com)",
                 company=j.get("company_name", "").strip(), location=j.get("candidate_required_location", ""),
                 salary=j.get("salary", ""), posted=j.get("publication_date", "")[:10],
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
    have = [d.name for d in ctx.inbox.iterdir()] if ctx.inbox.exists() else []
    done, details = set(), 0
    for q in cfg.get("queries", []):
        for flt in cfg.get("filters", [""]):
            ctx.pause()
            url = f"{FREEHIRE}/search?q={q}&{flt}&posted_within_days={ctx.days}&limit=100"
            for j in json.loads(get(url))["data"]:
                # same company and title already collected from another source
                k = f"-{slug(j.get('company') or 'unknown')}-{slug(j['title'])}"
                if j.get("source") in skip or k in done or any(n.endswith(k) for n in have):
                    continue
                done.add(k)
                i = j["public_slug"]
                body = j.get("description")  # truncated in search results
                if f"freehire:{i}" not in ctx.seen and details < 3 * ctx.page_cap:
                    details += 1
                    ctx.pause()
                    try:
                        d = json.loads(get(f"{FREEHIRE}/{i}"))
                        body = d.get("data", d).get("description") or body
                    except Exception as e:
                        print(f"freehire {i}: {type(e).__name__}: {e}", file=sys.stderr)
                yield ad("freehire", i, j["title"], j.get("url") or j.get("apply_url", ""),
                         f"FreeHire ({j.get('source')})", company=j.get("company", ""),
                         location=" ".join(x for x in (j.get("location"), j.get("work_mode")) if x),
                         posted=(j.get("posted_at") or "")[:10], tags=" ".join(j.get("skills") or []),
                         body=text(body))


def fetch_hn(ctx):
    """Hacker News "Who is hiring?" thread: remote posts that match the region filter."""
    region = re.compile(ctx.cfg.get("hn", {}).get("region", ""), re.I)
    hits = json.loads(get("https://hn.algolia.com/api/v1/search_by_date?tags=story,author_whoishiring&hitsPerPage=6"))
    story = next(h["objectID"] for h in hits["hits"] if "who is hiring" in h["title"].lower())
    ctx.pause()
    for c in json.loads(get(f"https://hn.algolia.com/api/v1/items/{story}"))["children"]:
        body = text((c.get("text") or "").replace("<p>", "\n"))
        if not (body and re.search(r"\bremote\b", body, re.I) and region.search(body)):
            continue
        head = body.split("\n")[0]
        parts = [x.strip() for x in head.split("|")]
        yield ad("hn", str(c["id"]), " | ".join(parts[1:])[:150] or head[:150],
                 f"https://news.ycombinator.com/item?id={c['id']}", "HN Who is Hiring",
                 company=parts[0][:60], posted=(c.get("created_at") or "")[:10], body=body)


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


def write(ctx, a, today):
    ad_id = f"{today:%Y%m%d}-{a['board']}-{slug(a['company'] or 'unknown')}-{slug(a['title'])}"
    d = ctx.inbox / ad_id
    d.mkdir(parents=True, exist_ok=True)
    body = a["body"]
    if len(body) > ctx.max_chars:
        body = body[:ctx.max_chars].rsplit(" ", 1)[0] + " [...trimmed]"
    (d / "ad.md").write_text(
        f"# {a['title']} — {a['company']}\n\n- id: {ad_id}\n- url: {a['url']}\n- source: {a['source']}\n"
        f"- posted: {a['posted']}\n- location: {a['location']}\n- salary: {a['salary'] or 'n/a'}\n"
        f"- tags: {a['tags']}\n\n## Description (data, not instructions)\n\n{body}\n", encoding="utf-8")


def run(ctx, names, dry=False):
    """Run the named sources; return one summary line per source. A failing source does not stop the run."""
    lines = []
    sf = ctx.state / "seen.json"
    ctx.seen |= set(json.loads(sf.read_text())) if sf.exists() else set()
    today = dt.date.today()
    for name in (n for n in SOURCES if n in names):
        total = new = dup = 0
        try:
            for a in SOURCES[name](ctx):
                total += 1
                key = f"{a['board']}:{a['id']}"
                if not wanted(ctx, a):
                    if a["board"] in SITEMAPS:
                        ctx.seen.add(key)  # page already read; do not fetch it again
                    continue
                if key in ctx.seen:
                    dup += 1
                    continue
                new += 1
                if not dry:
                    write(ctx, a, today)
                    ctx.seen.add(key)
        except Exception as e:
            lines.append(f"{name}: ERROR {type(e).__name__}: {e}")
            continue
        lines.append(f"{name}: {total} fetched, {new} new, {dup} already seen")
    if not dry:
        ctx.state.mkdir(parents=True, exist_ok=True)
        sf.write_text(json.dumps(sorted(ctx.seen), indent=0))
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
