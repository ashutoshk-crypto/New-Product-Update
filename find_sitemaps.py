#!/usr/bin/env python3
"""List every sitemap (and child sitemap) found for each site in sites.json."""
import json, re, sys
from urllib.parse import urljoin
import warnings; warnings.filterwarnings("ignore")
from concurrent.futures import ThreadPoolExecutor
import watcher

COMMON = ["/sitemap.xml", "/sitemap_index.xml", "/sitemap-index.xml", "/sitemap.xml.gz", "/sitemaps/sitemap.xml", "/wp-sitemap.xml"]

def children(url, depth=0, seen=None):
    seen = seen if seen is not None else set()
    if url in seen or depth > 2: return []
    seen.add(url)
    r = watcher.get(url)
    if r is None or r.status_code != 200: return []
    data = r.content
    if data[:2] == b"\x1f\x8b":
        import gzip
        try: data = gzip.decompress(data)
        except OSError: return []
    text = data.decode("utf-8", "ignore")
    if "<sitemapindex" in text:
        out = [(url, "index")]
        for loc in re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", text):
            out += children(loc, depth + 1, seen)
        return out
    if "<urlset" in text:
        return [(url, f"{len(re.findall(r'<loc>', text))} urls")]
    return []

def scan(site):
    base, found = site["url"], []
    cands = []
    r = watcher.get(urljoin(base, "/robots.txt"))
    if r is not None and r.status_code == 200:
        cands += re.findall(r"(?im)^\s*sitemap:\s*(\S+)", r.text)
    cands += [urljoin(base, p) for p in COMMON]
    seen = set()
    for c in dict.fromkeys(cands):
        found += children(c, seen=seen)
    return site["name"], found

sites = json.load(open("sites.json"))
with ThreadPoolExecutor(5) as ex:
    results = list(ex.map(scan, sites))
for name, found in results:
    print(f"\n## {name}  ({len(found)} sitemap file(s))" if found else f"\n## {name}  NONE FOUND")
    for u, info in found:
        print(f"  {u}  [{info}]")
