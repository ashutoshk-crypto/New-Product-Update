#!/usr/bin/env python3
"""One-time: load the URL hashes from the old local watcher.db into Neon's `seen` table,
so the cloud watcher knows which pages already existed.   Usage: python3 import_baseline.py"""
import sqlite3
import psycopg
import watcher

local = sqlite3.connect(f"file:{watcher.HERE}/watcher.db?mode=ro", uri=True)
with watcher.connect() as pg, pg.cursor() as cur:
    cur.execute("TRUNCATE seen")
    n = 0
    with cur.copy("COPY seen (h) FROM STDIN") as cp:
        for (url,) in local.execute("SELECT url FROM pages"):
            cp.write_row((watcher.url_hash(url),))
            n += 1
            if n % 500000 == 0:
                print(f"  {n} rows...", flush=True)
    pg.commit()
    print(f"Imported {n} URL hashes; seen now has {pg.execute('SELECT count(*) FROM seen').fetchone()[0]} rows.")
