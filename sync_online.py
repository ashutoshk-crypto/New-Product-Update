#!/usr/bin/env python3
"""Push a slim copy of watcher.db to Neon so the Vercel dashboard has data.

Pushed: pages detected as new + pages dated in the last few days (from sites whose
sitemap dates are trustworthy), per-site totals, per-category counts.
NOT pushed: the millions of baseline rows.

Usage: python3 sync_online.py          (reads DATABASE_URL from env or .env.local)
"""
import os
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone

import psycopg

HERE = os.path.dirname(os.path.abspath(__file__))
UNRELIABLE_RATIO = 0.25
RECENT_DAYS = 7


def database_url():
    url = os.environ.get("DATABASE_URL")
    if url:
        return url
    env = os.path.join(HERE, ".env.local")
    if os.path.exists(env):
        for line in open(env):
            if line.startswith("DATABASE_URL="):
                return line.split("=", 1)[1].strip().strip('"')
    sys.exit("DATABASE_URL not found (run `vercel env pull .env.local --yes`).")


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
"""


def sync(db_path=os.path.join(HERE, "watcher.db")):
    local = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    today = date.today()
    like = today.isoformat() + "%"

    stats = []
    for site, total, t in local.execute("SELECT site, count(*), sum(went_live LIKE ?) FROM pages GROUP BY site", (like,)):
        t = t or 0
        stats.append((site, total, t, bool(total and t / total > UNRELIABLE_RATIO)))
    unreliable = {s for s, _, _, bad in stats if bad}
    synced = datetime.now(timezone.utc).isoformat(timespec="seconds")

    cats = local.execute("SELECT site, category, count(*) FROM pages GROUP BY site, category").fetchall()

    recent = [(today - timedelta(days=i)).isoformat() + "%" for i in range(RECENT_DAYS)]
    cond = "baseline=0 OR (" + " OR ".join(["went_live LIKE ?"] * len(recent)) + ")"
    rows = [r for r in local.execute(
        f"SELECT url, site, title, first_seen, went_live, went_live_source, baseline, category FROM pages WHERE {cond}",
        recent) if r[1] not in unreliable or r[6] == 0]

    with psycopg.connect(database_url()) as pg:
        pg.execute(SCHEMA)
        with pg.cursor() as cur:
            cur.execute("TRUNCATE pages, site_stats, category_counts")
            cur.executemany("INSERT INTO pages VALUES (%s,%s,%s,%s,%s,%s,%s,%s)", rows)
            cur.executemany("INSERT INTO site_stats VALUES (%s,%s,%s,%s,%s)", [(*s, synced) for s in stats])
            cur.executemany("INSERT INTO category_counts VALUES (%s,%s,%s)", [(s, c or "", n) for s, c, n in cats])
    print(f"Synced to Neon: {len(rows)} pages, {len(stats)} sites, {len(cats)} category counts.")


if __name__ == "__main__":
    sync()
