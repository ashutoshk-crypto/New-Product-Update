#!/usr/bin/env python3
"""Launch watcher: detect new pages on websites and record when they went live.

Usage:
    python3 watcher.py run [--config sites.json] [--db watcher.db]
    python3 watcher.py history [--limit 50] [--site NAME]

How "went live" is decided (best evidence first):
    1. Publish date inside the page (article:published_time, JSON-LD datePublished, <time>)
    2. Sitemap <lastmod>
    3. HTTP Last-Modified header
    4. The moment this tool first saw the page (detected_at)
"""
import argparse
import gzip
import json
import os
import re
import sqlite3
import subprocess
import sys
from collections import deque
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse, urldefrag, parse_qsl, urlencode, unquote
import xml.etree.ElementTree as ET

import requests
from bs4 import BeautifulSoup

UA = "LaunchWatcher/1.0 (+personal monitoring script)"
TIMEOUT = 20
TRACKING = {"utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "gclid", "fbclid"}
HERE = os.path.dirname(os.path.abspath(__file__))

session = requests.Session()
session.headers["User-Agent"] = UA


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get(url):
    try:
        return session.get(url, timeout=TIMEOUT)
    except requests.RequestException as e:
        print(f"  ! fetch failed {url}: {e}", file=sys.stderr)
        return None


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
    def keep(u):
        path = urlparse(u).path or "/"
        return (not inc or any(p.search(path) for p in inc)) and not any(p.search(path) for p in exc)
    return {u: lm for u, lm in urls.items() if keep(u)}


# ---------- page metadata ----------

def page_meta(url):
    r = get(url)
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
        return meta["http_last_modified"], "HTTP Last-Modified"
    return detected_at, "first detected by watcher"


# ---------- storage ----------

LOCALE = re.compile(r"^[a-z]{2}(-[a-z]{2})?$")


def category_of(url):
    """Category = first URL path segment (skipping a leading locale like /en-gb/)."""
    seg = [unquote(s).lower() for s in urlparse(url).path.split("/") if s]
    if len(seg) > 1 and LOCALE.match(seg[0]):
        seg = seg[1:]
    return seg[0][:40] if seg else "(home)"


def open_db(path):
    db = sqlite3.connect(path)
    db.execute("""CREATE TABLE IF NOT EXISTS pages (
        url TEXT PRIMARY KEY, site TEXT NOT NULL, title TEXT,
        first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
        sitemap_lastmod TEXT, went_live TEXT, went_live_source TEXT,
        baseline INTEGER NOT NULL DEFAULT 0, category TEXT)""")
    if "category" not in [r[1] for r in db.execute("PRAGMA table_info(pages)")]:
        db.execute("ALTER TABLE pages ADD COLUMN category TEXT")
    db.create_function("category_of", 1, category_of)
    db.execute("UPDATE pages SET category=category_of(url) WHERE category IS NULL")
    db.execute("CREATE INDEX IF NOT EXISTS idx_site_cat ON pages(site, category)")
    db.commit()
    return db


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

def cmd_run(args):
    with open(args.config) as f:
        sites = json.load(f)
    db = open_db(args.db)
    all_new = []
    for site in sites:
        name = site["name"]
        print(f"\n== {name} ({site['url']})")
        found = discover(site)
        if not found:
            print("  nothing discovered (site blocked, empty, or filters too strict) - skipping")
            continue
        known = {r[0] for r in db.execute("SELECT url FROM pages WHERE site=?", (name,))}
        baseline = not known
        detected = now_iso()
        new = []
        for url, lastmod in found.items():
            if url in known:
                db.execute("UPDATE pages SET last_seen=? WHERE url=?", (detected, url))
                continue
            if baseline:
                db.execute("INSERT INTO pages (url,site,title,first_seen,last_seen,sitemap_lastmod,went_live,went_live_source,baseline,category) "
                           "VALUES (?,?,?,?,?,?,?,?,1,?)",
                           (url, name, None, detected, detected, lastmod, lastmod, "sitemap lastmod" if lastmod else None, category_of(url)))
                continue
            meta = page_meta(url)
            live, src = went_live(meta, lastmod, detected)
            db.execute("INSERT INTO pages (url,site,title,first_seen,last_seen,sitemap_lastmod,went_live,went_live_source,baseline,category) "
                       "VALUES (?,?,?,?,?,?,?,?,0,?)",
                       (url, name, meta["title"], detected, detected, lastmod, live, src, category_of(url)))
            new.append({"site": name, "url": url, "title": meta["title"], "went_live": live,
                        "went_live_source": src, "detected_at": detected})
        db.commit()
        if baseline:
            print(f"  first run: recorded {len(found)} existing pages as baseline (not reported)")
        else:
            print(f"  {len(found)} pages checked, {len(new)} new")
            print_pages(new)
        all_new += new
    notify(all_new)
    try:  # push a slim copy to Neon for the online dashboard (skipped if not configured)
        import sync_online
        sync_online.sync(args.db)
    except (Exception, SystemExit) as err:
        print(f"Online sync skipped: {err}")
    print(f"\nDone. {len(all_new)} new page(s) across {len(sites)} site(s).")


def cmd_history(args):
    q = "SELECT site,title,url,went_live,went_live_source,first_seen FROM pages WHERE baseline=0"
    params = []
    if args.site:
        q += " AND site=?"
        params.append(args.site)
    q += " ORDER BY first_seen DESC LIMIT ?"
    params.append(args.limit)
    rows = open_db(args.db).execute(q, params).fetchall()
    if not rows:
        print("No new pages recorded yet.")
    for site, title, url, live, src, seen in rows:
        print(f"{seen}  [{site}] {title or '(no title)'}\n    {url}\n    live: {live} ({src})")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, fn in (("run", cmd_run), ("history", cmd_history)):
        p = sub.add_parser(name)
        p.add_argument("--db", default=os.path.join(HERE, "watcher.db"))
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
