#!/usr/bin/env python3
"""Launch watcher: detect new pages on websites and record when they went live.

Usage:
    python3 watcher.py run [--config sites.json]   (needs DATABASE_URL: Neon Postgres)
    python3 watcher.py history [--limit 50] [--site NAME]

How "went live" is decided (best evidence first):
    1. Publish date inside the page (article:published_time, JSON-LD datePublished, <time>)
    2. Sitemap <lastmod>
    3. HTTP Last-Modified header
    4. The moment this tool first saw the page (detected_at)
"""
import argparse
from email.utils import parsedate_to_datetime
import gzip
import json
import os
import re
import hashlib
import subprocess
import sys
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urljoin, urlparse, urldefrag, parse_qsl, urlencode, unquote
import xml.etree.ElementTree as ET

import psycopg
import requests
from bs4 import BeautifulSoup

UA = "LaunchWatcher/1.0 (+personal monitoring script)"
TIMEOUT = 20
UNRELIABLE_RATIO = 0.25  # site is "unreliable" if >25% of its sitemap dates are today
RECENT_DAYS = 7
RECENT_MAX = 20000  # more than this many recently-dated pages per site = bulk refresh, not launches
TRACKING = {"utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "gclid", "fbclid"}
HERE = os.path.dirname(os.path.abspath(__file__))

session = requests.Session()
session.headers["User-Agent"] = UA


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get(url, retries=3):
    """GET with retries: timeouts, 429 and 5xx are retried with a growing pause (big sites rate-limit sitemap crawls)."""
    for i in range(retries):
        last = i == retries - 1
        try:
            r = session.get(url, timeout=TIMEOUT)
        except requests.RequestException as e:
            if last:
                print(f"  ! fetch failed {url}: {e}", file=sys.stderr)
                return None
            time.sleep(2 * (i + 1))
            continue
        if r.status_code in (429, 500, 502, 503, 504) and not last:
            time.sleep((10 if r.status_code == 429 else 2) * (i + 1))
            continue
        return r


def normalize(url):
    url, _ = urldefrag(url.strip())
    p = urlparse(url)
    q = [(k, v) for k, v in parse_qsl(p.query) if k.lower() not in TRACKING]
    return p._replace(query=urlencode(q), netloc=p.netloc.lower()).geturl()


# ---------- discovery ----------

def parse_sitemap(url, depth=0, seen=None):
    """Return {url: lastmod_or_None}, following sitemap indexes."""
    seen = seen if seen is not None else set()
    if url in seen or depth > 3:
        return {}
    seen.add(url)
    r = get(url)
    if r is None or r.status_code != 200:
        if r is not None:
            print(f"  ! sitemap HTTP {r.status_code}: {url}", file=sys.stderr)
        return {}
    data = r.content
    if data[:2] == b"\x1f\x8b":
        try:
            data = gzip.decompress(data)
        except OSError:
            return {}
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return {}
    out = {}
    kind = root.tag.split("}")[-1]
    for node in root:
        loc = lastmod = None
        for child in node:
            tag = child.tag.split("}")[-1]
            if tag == "loc":
                loc = (child.text or "").strip()
            elif tag == "lastmod":
                lastmod = (child.text or "").strip()
        if not loc:
            continue
        if kind == "sitemapindex":
            out.update(parse_sitemap(loc, depth + 1, seen))
        else:
            out[normalize(loc)] = lastmod
    return out


def sitemap_urls_for(base):
    candidates = []
    r = get(urljoin(base, "/robots.txt"))
    if r is not None and r.status_code == 200:
        candidates += re.findall(r"(?im)^\s*sitemap:\s*(\S+)", r.text)
    candidates.append(urljoin(base, "/sitemap.xml"))
    return list(dict.fromkeys(candidates))


def crawl(base, max_pages, depth):
    """Fallback discovery: BFS over same-domain links."""
    host = urlparse(base).netloc
    start = normalize(base)
    queue, seen, found = deque([(start, 0)]), {start}, {}
    while queue and len(found) < max_pages:
        url, d = queue.popleft()
        r = get(url)
        if r is None or r.status_code != 200 or "html" not in r.headers.get("content-type", ""):
            continue
        found[url] = None
        if d >= depth:
            continue
        for a in BeautifulSoup(r.text, "html.parser").find_all("a", href=True):
            link = normalize(urljoin(url, a["href"]))
            lp = urlparse(link)
            if lp.scheme in ("http", "https") and lp.netloc == host and link not in seen:
                seen.add(link)
                queue.append((link, d + 1))
    return found


def discover(site):
    base = site["url"]
    urls = {}
    for sm in ([site["sitemap"]] if site.get("sitemap") else sitemap_urls_for(base)):
        urls.update(parse_sitemap(sm))
    if not urls and site.get("crawl_fallback", True):
        print("  no sitemap found, crawling instead")
        urls = crawl(base, site.get("max_pages", 200), site.get("crawl_depth", 2))
    inc = [re.compile(p) for p in site.get("include", [])]
    exc = [re.compile(p) for p in site.get("exclude", [])]
    exc_cat = set(site.get("exclude_categories", []))  # auto-generated page types (per-asset, per-pair, ...) we don't track
    def keep(u):
        path = urlparse(u).path or "/"
        return ((not inc or any(p.search(path) for p in inc)) and not any(p.search(path) for p in exc)
                and category_of(u) not in exc_cat)
    return {u: lm for u, lm in urls.items() if keep(u)}


# ---------- page metadata ----------

def page_meta(url):
    r = get(url, retries=1)  # no retries: one slow page must not stall the whole run
    meta = {"title": None, "published": None, "http_last_modified": None}
    if r is None or r.status_code != 200:
        return meta
    meta["http_last_modified"] = r.headers.get("Last-Modified")
    soup = BeautifulSoup(r.text, "html.parser")
    og = soup.find("meta", property="og:title")
    meta["title"] = (og["content"] if og and og.get("content") else (soup.title.string if soup.title else None))
    meta["title"] = meta["title"].strip() if meta["title"] else None

    for sel in [{"property": "article:published_time"}, {"property": "og:published_time"},
                {"itemprop": "datePublished"}, {"name": "date"}, {"name": "publish-date"}]:
        tag = soup.find("meta", attrs=sel)
        if tag and tag.get("content"):
            meta["published"] = tag["content"]
            return meta
    for s in soup.find_all("script", type="application/ld+json"):
        m = re.search(r'"datePublished"\s*:\s*"([^"]+)"', s.string or "")
        if m:
            meta["published"] = m.group(1)
            return meta
    t = soup.find("time", attrs={"datetime": True})
    if t:
        meta["published"] = t["datetime"]
    return meta


def went_live(meta, sitemap_lastmod, detected_at):
    if meta.get("published"):
        return meta["published"], "page publish date"
    if sitemap_lastmod:
        return sitemap_lastmod, "sitemap lastmod"
    if meta.get("http_last_modified"):
        try:
            iso = parsedate_to_datetime(meta["http_last_modified"]).astimezone(timezone.utc).isoformat(timespec="seconds")
        except (TypeError, ValueError):
            iso = meta["http_last_modified"]
        return iso, "HTTP Last-Modified"
    return detected_at, "first detected by watcher"


# ---------- storage ----------

LOCALE = re.compile(r"^[a-z]{2}(-[a-z]{2})?$")


def category_of(url):
    """Category = first URL path segment (skipping a leading locale like /en-gb/)."""
    seg = [unquote(s).lower() for s in urlparse(url).path.split("/") if s]
    if len(seg) > 1 and LOCALE.match(seg[0]):
        seg = seg[1:]
    return seg[0][:40] if seg else "(home)"


SCHEMA = """
CREATE TABLE IF NOT EXISTS pages (
    url TEXT PRIMARY KEY, site TEXT NOT NULL, title TEXT, first_seen TEXT NOT NULL,
    went_live TEXT, went_live_source TEXT, baseline INTEGER NOT NULL, category TEXT);
CREATE INDEX IF NOT EXISTS pages_site_cat ON pages (site, category);
CREATE TABLE IF NOT EXISTS site_stats (
    site TEXT PRIMARY KEY, total BIGINT NOT NULL, today_count BIGINT NOT NULL,
    unreliable BOOLEAN NOT NULL, synced_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS category_counts (
    site TEXT NOT NULL, category TEXT NOT NULL, n BIGINT NOT NULL, PRIMARY KEY (site, category));
CREATE TABLE IF NOT EXISTS seen (h BIGINT PRIMARY KEY);
"""


def url_hash(url):
    """64-bit hash of a URL. The 'seen' table stores only these, which keeps millions of URLs small."""
    return int.from_bytes(hashlib.blake2b(url.encode(), digest_size=8).digest(), "big", signed=True)


def database_url():
    url = os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL")
    if url:
        return url
    env = os.path.join(HERE, ".env.local")
    if os.path.exists(env):
        for line in open(env):
            if line.startswith("DATABASE_URL="):
                return line.split("=", 1)[1].strip().strip('"')
    sys.exit("DATABASE_URL not set (locally: `vercel env pull .env.local --yes`).")


def connect():
    pg = psycopg.connect(database_url(), keepalives=1, keepalives_idle=30)
    # Only run the DDL when tables are missing: CREATE INDEX IF NOT EXISTS still takes a table lock,
    # which would make every new connection wait behind any run that has an open write transaction.
    have = pg.execute("SELECT count(*) FROM pg_tables WHERE schemaname='public' AND tablename "
                      "IN ('pages','site_stats','category_counts','seen')").fetchone()[0]
    if have < 4:
        pg.execute(SCHEMA)
    pg.commit()
    return pg


def known_hashes(pg, hashes):
    """Subset of `hashes` already in the seen table (queried in batches)."""
    known, hashes = set(), list(hashes)
    with pg.cursor() as cur:
        for i in range(0, len(hashes), 50000):
            cur.execute("SELECT h FROM seen WHERE h = ANY(%s)", (hashes[i:i + 50000],))
            known.update(r[0] for r in cur.fetchall())
    return known


# ---------- reporting ----------

def notify(new_pages):
    if not new_pages:
        return
    with open(os.path.join(HERE, "launches.jsonl"), "a") as f:
        for p in new_pages:
            f.write(json.dumps(p) + "\n")
    if sys.platform == "darwin":
        first = new_pages[0]
        msg = f"{len(new_pages)} new page(s). e.g. {first['title'] or first['url']}".replace('"', "'")
        try:
            subprocess.run(["osascript", "-e", f'display notification "{msg}" with title "Launch Watcher"'], timeout=10)
        except (OSError, subprocess.SubprocessError):
            pass
    hook = os.environ.get("SLACK_WEBHOOK_URL")
    if hook:
        lines = [f"*{len(new_pages)} new page(s) detected*"]
        for p in new_pages[:25]:
            lines.append(f"• <{p['url']}|{p['title'] or p['url']}> — {p['site']} — live {p['went_live']} ({p['went_live_source']})")
        try:
            requests.post(hook, json={"text": "\n".join(lines)}, timeout=TIMEOUT)
        except requests.RequestException as e:
            print(f"Slack notify failed: {e}", file=sys.stderr)


def print_pages(pages):
    for p in pages:
        print(f"\n  NEW  {p['title'] or '(no title)'}")
        print(f"       {p['url']}")
        print(f"       live: {p['went_live']}  [{p['went_live_source']}]")
        print(f"       detected: {p['detected_at']}")


# ---------- commands ----------

META_LIMIT = 500  # fetch <title>/publish date for at most this many new pages per site per run


def process_site(site, found, all_new):
    name = site["name"]
    today = date.today()
    detected = now_iso()
    # 1) read state (short DB session)
    with connect() as pg:
        row = pg.execute("SELECT total FROM site_stats WHERE site=%s", (name,)).fetchone()
        baseline = row is None
        prev_total = row[0] if row else 0
        by_hash = {url_hash(u): u for u in found}
        known = known_hashes(pg, by_hash)
    new_urls = [u for h, u in by_hash.items() if h not in known]
    print(f"  {len(new_urls):,} not seen before; fetching details for up to {META_LIMIT}", flush=True)
    # 2) fetch page metadata with NO database connection open (Neon drops idle connections)
    empty = {"title": None, "published": None, "http_last_modified": None}
    metas = {}
    if not baseline and new_urls:
        newest_first = sorted(new_urls, key=lambda u: found[u] or "", reverse=True)[:META_LIMIT]
        with ThreadPoolExecutor(max_workers=6) as ex:
            metas = dict(zip(newest_first, ex.map(page_meta, newest_first)))
    # 3) write everything in one short transaction
    new, cat_inc, page_rows = [], {}, []
    for url in new_urls:
        lastmod, cat = found[url], category_of(url)
        cat_inc[cat] = cat_inc.get(cat, 0) + 1
        if baseline:
            continue
        meta = metas.get(url, empty)
        live, src = went_live(meta, lastmod, detected)
        page_rows.append((url, name, meta["title"], detected, live, src, cat))
        new.append({"site": name, "url": url, "title": meta["title"], "went_live": live,
                    "went_live_source": src, "detected_at": detected})
    # per-site stats + the rolling 7-day window of pages whose sitemap date is recent
    recent_days = tuple((today - timedelta(days=i)).isoformat() for i in range(RECENT_DAYS))
    today_n = sum(1 for lm in found.values() if lm and lm.startswith(recent_days))  # pages dated in the last 7 days
    # A sitemap that re-dates a large share of its pages (or tens of thousands per week) is bulk-refreshing
    # auto-generated pages, not publishing launches, so its dates are not trusted.
    unreliable = bool(found) and (today_n / len(found) > UNRELIABLE_RATIO or today_n > RECENT_MAX)
    recent = [] if unreliable else [(u, lm) for u, lm in found.items() if lm and lm.startswith(recent_days)]
    with connect() as pg, pg.cursor() as cur:
        if page_rows:
            cur.executemany("INSERT INTO pages VALUES (%s,%s,%s,%s,%s,%s,0,%s) ON CONFLICT (url) DO NOTHING", page_rows)
        if new_urls:
            with cur.copy("COPY seen (h) FROM STDIN") as cp:
                for u in new_urls:
                    cp.write_row((url_hash(u),))
        if cat_inc:
            cur.executemany("INSERT INTO category_counts VALUES (%s,%s,%s) ON CONFLICT (site, category) "
                            "DO UPDATE SET n = category_counts.n + EXCLUDED.n",
                            [(name, c, n) for c, n in cat_inc.items()])
        cur.execute("INSERT INTO site_stats VALUES (%s,%s,%s,%s,%s) ON CONFLICT (site) DO UPDATE SET "
                    "total=EXCLUDED.total, today_count=EXCLUDED.today_count, unreliable=EXCLUDED.unreliable, "
                    "synced_at=EXCLUDED.synced_at", (name, prev_total + len(new_urls), today_n, unreliable, detected))
        if recent:  # one batched call (pipelined), not one network round trip per row
            cur.executemany("INSERT INTO pages VALUES (%s,%s,NULL,%s,%s,'sitemap lastmod',1,%s) ON CONFLICT (url) DO NOTHING",
                            [(u, name, detected, lm, category_of(u)) for u, lm in recent])
        cur.execute("DELETE FROM pages WHERE site=%s AND baseline=1 AND url <> ALL(%s)", (name, [u for u, _ in recent]))
        pg.commit()
    if baseline:
        print(f"  first run: recorded {len(found)} existing pages as baseline (not reported)")
    else:
        print(f"  {len(found)} pages checked, {len(new)} new")
        print_pages(new)
    all_new += new


def cmd_run(args):
    with open(args.config) as f:
        sites = json.load(f)
    all_new, failed = [], []
    for site in sites:
        print(f"\n== {site['name']} ({site['url']})", flush=True)
        try:
            found = discover(site)  # network only
            print(f"  discovered {len(found):,} pages", flush=True)
            if not found:
                print("  nothing discovered (site blocked, empty, or every page is in an excluded category) - skipping")
                continue
            process_site(site, found, all_new)
        except Exception as err:  # one site failing must not lose the others' results
            print(f"  !! {site['name']} failed: {err!r} - continuing with the next site")
            failed.append(site["name"])
    notify(all_new)
    print(f"\nDone. {len(all_new)} new page(s) across {len(sites)} site(s).")
    if failed:
        print("FAILED sites:", ", ".join(failed))
        sys.exit(1)  # makes the GitHub Actions run show red


def cmd_history(args):
    q = "SELECT site,title,url,went_live,went_live_source,first_seen FROM pages WHERE baseline=0"
    params = []
    if args.site:
        q += " AND site=%s"
        params.append(args.site)
    q += " ORDER BY first_seen DESC LIMIT %s"
    params.append(args.limit)
    with connect() as pg:
        rows = pg.execute(q, params).fetchall()
    if not rows:
        print("No new pages recorded yet.")
    for site, title, url, live, src, seen in rows:
        print(f"{seen}  [{site}] {title or '(no title)'}\n    {url}\n    live: {live} ({src})")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, fn in (("run", cmd_run), ("history", cmd_history)):
        p = sub.add_parser(name)
        if name == "run":
            p.add_argument("--config", default=os.path.join(HERE, "sites.json"))
        else:
            p.add_argument("--limit", type=int, default=50)
            p.add_argument("--site")
        p.set_defaults(fn=fn)
    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
