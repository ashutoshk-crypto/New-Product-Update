#!/usr/bin/env python3
"""Local dashboard for watcher.db.  Usage: python3 server.py [port]  ->  http://localhost:8000"""
import html
import os
import sqlite3
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import date, timedelta
from urllib.parse import urlparse, parse_qs, urlencode, unquote

UNRELIABLE_RATIO = 0.25

DB =os.path.join(os.path.dirname(os.path.abspath(__file__)), "watcher.db")
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
LIMIT = 200


def _load_segments():
    """site name -> 'crypto' | 'stocks', from the "segment" field in sites.json."""
    try:
        import json
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "sites.json")) as f:
            return {s["name"]: s.get("segment") for s in json.load(f)}
    except (OSError, ValueError, KeyError):
        return {}


SEGMENT = _load_segments()


def _load_excludes():
    """site name -> list of excluded (auto-generated) page categories, from sites.json."""
    try:
        import json
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "sites.json")) as f:
            return {x["name"]: x.get("exclude_categories", []) for x in json.load(f)}
    except (OSError, ValueError, KeyError):
        return {}


EXCLUDES = _load_excludes()
SEGMENTS = [("crypto", "Crypto"), ("stocks", "Stocks")]


def nice_title(url):
    """Readable title from the URL slug, for pages we have no <title> for yet."""
    import re
    parts = [unquote(p) for p in urlparse(url).path.split("/") if p]
    while len(parts) > 1 and re.fullmatch(r"(article|amp|index)?[-_]?\d*", parts[-1]):
        parts.pop()
    if not parts:
        return urlparse(url).netloc
    t = re.sub(r"[-_]+", " ", parts[-1]).strip()
    return (t[:1].upper() + t[1:]) if t else url


def hue(s):
    """Stable color hue per site name."""
    return sum(ord(ch) for ch in s) * 37 % 360


# Online (Vercel): DATABASE_URL points at Neon, which holds a slim copy pushed by sync_online.py.
# Local: no DATABASE_URL in the environment, so the full watcher.db is read directly.
PG_URL = os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL")
ONLINE = bool(PG_URL) and not os.environ.get("USE_LOCAL_DB")


def query(sql, args=()):
    if ONLINE:
        import psycopg
        with psycopg.connect(PG_URL, connect_timeout=10) as con:
            return con.execute(sql.replace("?", "%s"), list(args)).fetchall()
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def render(qs):
    site = qs.get("site", [""])[0]
    cat = qs.get("cat", [""])[0]
    q = qs.get("q", [""])[0]
    show = qs.get("show", [""])[0] or ("all" if qs.get("new", ["1"])[0] == "0" else "7d")
    show = show if show in ("7d", "all") else "7d"
    new_only = show == "7d"
    order = "old" if qs.get("order", [""])[0] == "old" else "new"
    try:
        pg = max(1, int(qs.get("p", ["1"])[0]))
    except ValueError:
        pg = 1
    today = date.today().isoformat()
    like = today + "%"
    # Sites whose sitemap stamps most pages with today's date are not a real "went live today" signal.
    reliable, unreliable = [], []
    if ONLINE:
        for s, bad in query("SELECT site, unreliable FROM site_stats"):
            (unreliable if bad else reliable).append(s)
    else:
        for s, n, t in query("SELECT site, count(*), sum(went_live LIKE ?) FROM pages GROUP BY site", (like,)):
            (unreliable if n and (t or 0) / n > UNRELIABLE_RATIO else reliable).append(s)
    # only sites currently listed in sites.json (data for removed sites stays in the DB but is hidden)
    all_sites = [s for s in reliable + unreliable if not SEGMENT or s in SEGMENT]
    reliable = [s for s in reliable if s in all_sites]
    unreliable = [s for s in unreliable if s in all_sites]
    seg = qs.get("seg", [""])[0]
    seg_sites = list(all_sites)
    if seg in dict(SEGMENTS):
        seg_sites = [s for s in all_sites if SEGMENT.get(s) == seg]
        reliable = [s for s in reliable if s in seg_sites]
        unreliable = [s for s in unreliable if s in seg_sites]
        if site and site not in seg_sites:
            site = ""
    seg_ph = (",".join("?" * len(seg_sites)) or "''") if seg_sites is not None else ""
    seg_args = list(seg_sites or [])
    seg_cond = f" AND site IN ({seg_ph})" if seg_sites is not None else ""
    ph = ",".join("?" * len(reliable)) or "''"
    # "New" = detected by the watcher in the last 7 days, or dated in the last 7 days (trustworthy sitemaps only)
    days = [(date.today() - timedelta(days=i)).isoformat() for i in range(7)]
    rx = "(" + " OR ".join(["went_live LIKE ?"] * 7) + ")"
    new_cond = f"((baseline=0 AND first_seen >= ?{seg_cond}) OR ({rx} AND site IN ({ph})))"
    new_args = [days[-1], *seg_args, *[d + "%" for d in days], *reliable]

    where, args = [], []
    if site:
        where.append("site=?"); args.append(site)
    if q:
        where.append("(title LIKE ? OR url LIKE ?)"); args += [f"%{q}%"] * 2
    if cat:
        where.append("category=?"); args.append(cat)
    if new_only:
        where.append(new_cond); args += new_args
    elif seg_sites is not None:
        where.append(f"site IN ({seg_ph})"); args += seg_args
    w =("WHERE " + " AND ".join(where)) if where else ""
    matched = query(f"SELECT count(*) FROM pages {w}", args)[0][0]
    pages_n = max(1, -(-matched // LIMIT))
    pg = min(pg, pages_n)
    rows = query(f"SELECT site,title,url,went_live,went_live_source,first_seen FROM pages {w} "
                 f"ORDER BY (went_live IS NULL), went_live {'ASC' if order == 'old' else 'DESC'}, first_seen {'ASC' if order == 'old' else 'DESC'} LIMIT {LIMIT} OFFSET {(pg - 1) * LIMIT}", args)
    sites = sorted(all_sites if seg_sites is None else seg_sites)
    sw0 = f" WHERE site IN ({seg_ph})" if seg_sites is not None else ""
    if ONLINE:
        total = int(query(f"SELECT coalesce(sum(total),0) FROM site_stats{sw0}", seg_args)[0][0])
    else:
        total = query(f"SELECT count(*) FROM pages{sw0}", seg_args)[0][0]
    new = query(f"SELECT count(*) FROM pages WHERE {new_cond}", new_args)[0][0]
    live_today = query(f"SELECT count(*) FROM pages WHERE went_live LIKE ? AND site IN ({ph})", [like, *reliable])[0][0]
    base_qs = urlencode({"seg": seg, "site": site, "cat": cat, "q": q, "show": show, "order": order})
    seg_opts = "".join(f'<option value="{k}"{" selected" if k == seg else ""}>{lbl}</option>' for k, lbl in SEGMENTS)
    seg_html = f'<a href="/"{"" if seg else " class=on"}>All</a>' + "".join(
        f'<a href="/?seg={k}"{" class=on" if k == seg else ""}>{lbl} <small>{sum(1 for v in SEGMENT.values() if v == k)} sites</small></a>'
        for k, lbl in SEGMENTS)
    # category dropdown: categories of the selected site (or all sites), most pages first
    if site:
        cw, ca = "WHERE site=?", [site]
    elif seg_sites is not None:
        cw, ca = f"WHERE site IN ({seg_ph})", seg_args
    else:
        cw, ca = "", []
    if ONLINE:
        cats = query(f"SELECT category, sum(n) c FROM category_counts {cw} GROUP BY category ORDER BY c DESC LIMIT 300", ca)
        cats = [(c, int(n)) for c, n in cats]
    else:
        cats = query(f"SELECT category, count(*) c FROM pages {cw} GROUP BY category ORDER BY c DESC LIMIT 300", ca)
    if cat and cat not in [c for c, _ in cats]:
        cats.append((cat, 0))
    # category-wise summary of what is new (respects the site filter)
    sw, sa = (" AND site=?", [site]) if site else ("", [])
    summ = query(f"SELECT site, category, count(*) c, max(went_live) FROM pages WHERE {new_cond}{sw} "
                 f"GROUP BY site, category ORDER BY c DESC LIMIT 40", new_args + sa)
    mx = max([r[2] for r in summ] or [1])
    # newest first (or oldest first, following the Sort option); ties broken by count
    summ = sorted(summ, key=lambda r: (r[3] or "", r[2]), reverse=(order == "new"))
    summ_html = "".join(
        f'<a class="sum{" on" if (s == site and c == cat) else ""}" style="--w:{max(6, n * 100 // mx)}%;--h:{hue(s)}" '
        f'href="/?{urlencode({"seg": seg, "site": s, "cat": c or "", "show": "7d"})}"><i class=dot></i>'
        f'<span class=lbl>{html.escape((c or "(none)") if site else f"{s} / {c}")}'
        f'<small>latest {html.escape((lw or "—")[:10])}</small></span><b>{n:,}</b></a>'
        for s, c, n, lw in summ) or "<span class=muted>Nothing new yet.</span>"
    cat_opts ="".join(f'<option value="{html.escape(c or "")}"{" selected" if c == cat else ""}>{html.escape(c or "")} ({n:,})</option>'
                       for c, n in cats)
    ex_rows = "".join(f"<li><b>{html.escape(n)}</b>: {html.escape(', '.join(EXCLUDES[n]))}</li>"
                      for n in sites if EXCLUDES.get(n))
    notice = ("<div class=notice><div><b>Auto-generated pages are not tracked.</b> We skip pages that exist once per "
              "coin, stock, trading pair or fund (prices, converters, per-stock pages and similar), so \"new\" means real "
              "new content, not bulk-generated URLs.</div>"
              f"<details><summary>See what is excluded for each site</summary><ul>{ex_rows}</ul></details></div>") if ex_rows else ""
    nav = ""
    if pages_n > 1:
        prev = f'<a href="/?{base_qs}&p={pg - 1}">&larr; Prev</a>' if pg > 1 else ""
        nxt = f'<a href="/?{base_qs}&p={pg + 1}">Next &rarr;</a>' if pg < pages_n else ""
        nav = f"<footer>{prev} &nbsp; Page {pg} of {pages_n} &nbsp; {nxt}</footer>"
    online_note = ("<footer>Online view: the last 7 days of pages plus everything detected since tracking began. "
                   "Older existing pages are tracked only as hashes, so they are not listed here.</footer>") if ONLINE else ""
    note = (f"<footer>Not counted as 'live today' (their sitemaps date nearly every page as today, so it isn't a launch signal): "
            f"{', '.join(unreliable)}. New URLs on these sites are still caught.</footer>") if unreliable else ""
    e = html.escape
    opts = "".join(f'<option{" selected" if s == site else ""}>{e(s)}</option>' for s in sites)
    body = "".join(
        f"<tr><td><span class=chip style='--h:{hue(r[0])}'>{e(r[0])}</span></td>"
        f"<td><a class=title href='{e(r[2])}' target=_blank>{e(r[1] or nice_title(r[2]))}</a>"
        f"<div class=url>{e(unquote(r[2]))}</div></td>"
        f"<td>{e((r[3] or '—')[:10])}{'<div><span class=badge>LIVE TODAY</span></div>' if (r[3] or '').startswith(today) else ''}"
        f"<div class=src>{e(r[4] or '')}</div></td>"
        f"<td class=muted>{e(r[5][:16].replace('T', ' '))}</td></tr>"
        for r in rows) or "<tr><td colspan=4 class=empty>No pages match these filters.</td></tr>"
    return f"""<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>Launch Watcher</title>
<style>
:root{{--bg:#f3f4fb;--card:#fff;--text:#141a2e;--muted:#6a7290;--line:#e5e8f3;--accent:#5b5bf0;--accent2:#a06bff;--soft:#eeeeff;--green:#0f9d58;--greensoft:#dff5e9;--shadow:0 1px 2px rgba(20,26,60,.05),0 10px 28px -14px rgba(20,26,60,.22);--chipbg:94%;--chipfg:32%;--bar:.20}}
@media(prefers-color-scheme:dark){{:root{{--bg:#0a0d15;--card:#141925;--text:#eef0f9;--muted:#929ab5;--line:#242b3e;--accent:#8b8bff;--accent2:#b78cff;--soft:#222551;--green:#3ddc84;--greensoft:#12301f;--shadow:0 1px 2px rgba(0,0,0,.4),0 12px 30px -14px rgba(0,0,0,.7);--chipbg:22%;--chipfg:78%;--bar:.30}}}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--text);font:14px/1.5 Inter,system-ui,-apple-system,sans-serif;-webkit-font-smoothing:antialiased}}
.wrap{{max-width:1500px;margin:0 auto;padding:28px 24px 56px}}
header.hero{{position:relative;overflow:hidden;display:flex;align-items:center;gap:18px;flex-wrap:wrap;margin-bottom:26px;padding:30px 34px;border-radius:22px;color:#fff;background:linear-gradient(120deg,#4338ca 0%,#7c3aed 55%,#db2777 100%);box-shadow:0 18px 40px -18px rgba(124,58,237,.7)}}
header.hero::after{{content:"";position:absolute;right:-60px;top:-80px;width:280px;height:280px;border-radius:50%;background:radial-gradient(circle,rgba(255,255,255,.22),transparent 70%)}}
.logo{{width:56px;height:56px;border-radius:16px;background:rgba(255,255,255,.18);backdrop-filter:blur(6px);display:grid;place-items:center;font-size:28px;border:1px solid rgba(255,255,255,.3)}}
h1{{font-size:32px;line-height:1.1;margin:0;letter-spacing:-.8px;font-weight:800}}
.sub{{color:var(--muted);font-size:13px}}
.hero .sub{{color:rgba(255,255,255,.85);font-size:14px;margin-top:4px}}
.live{{position:relative;z-index:1;margin-left:auto;display:flex;align-items:center;gap:9px;background:rgba(255,255,255,.18);border:1px solid rgba(255,255,255,.3);padding:9px 16px;border-radius:999px;font-weight:600;font-size:13px}}
.live i{{width:9px;height:9px;border-radius:50%;background:#4ade80;box-shadow:0 0 0 0 rgba(74,222,128,.7);animation:pulse 1.8s infinite}}
@keyframes pulse{{70%{{box-shadow:0 0 0 9px rgba(74,222,128,0)}}100%{{box-shadow:0 0 0 0 rgba(74,222,128,0)}}}}
.stats{{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:16px;margin-bottom:20px}}
.stat{{position:relative;overflow:hidden;background:var(--card);border:1px solid var(--line);border-radius:18px;padding:18px 20px 16px;box-shadow:var(--shadow)}}
.stat::before{{content:"";position:absolute;left:0;right:0;top:0;height:4px;background:var(--c)}}
.notice{{background:var(--soft);border:1px solid color-mix(in srgb,var(--accent) 35%,var(--line));border-radius:14px;padding:12px 16px;margin-bottom:16px;font-size:13px;line-height:1.5}}
.notice summary{{cursor:pointer;color:var(--accent);font-weight:700;margin-top:6px}}
.notice ul{{margin:8px 0 2px;padding-left:18px;color:var(--muted)}}.notice li{{margin:3px 0}}.notice li b{{color:var(--text)}}
.seg{{display:flex;flex-wrap:wrap;gap:10px;margin-bottom:16px}}
.seg a{{display:inline-flex;align-items:baseline;gap:8px;padding:9px 20px;border-radius:999px;border:1px solid var(--line);background:var(--card);color:var(--text);text-decoration:none;font-weight:700;box-shadow:var(--shadow);transition:.15s}}
.seg a small{{color:var(--muted);font-weight:500;font-size:11px}}
.seg a:hover{{border-color:var(--accent)}}
.seg a.on{{background:linear-gradient(135deg,var(--accent),var(--accent2));color:#fff;border-color:transparent}}
.seg a.on small{{color:rgba(255,255,255,.8)}}
.stat:nth-child(1){{--c:#6366f1}}.stat:nth-child(2){{--c:#a855f7}}.stat:nth-child(3){{--c:#10b981}}.stat:nth-child(4){{--c:#f59e0b}}
.stat b{{display:block;font-size:34px;line-height:1.1;letter-spacing:-1px;font-weight:800}}
.stat span{{color:var(--muted);font-size:11.5px;font-weight:600;text-transform:uppercase;letter-spacing:.08em}}
.stat:nth-child(1) span::before{{content:"📄  "}}.stat:nth-child(2) span::before{{content:"✨  "}}.stat:nth-child(3) span::before{{content:"🟢  "}}.stat:nth-child(4) span::before{{content:"🌐  "}}
form{{display:flex;flex-wrap:wrap;align-items:flex-end;gap:12px;background:var(--card);border:1px solid var(--line);border-radius:18px;padding:16px;margin-bottom:20px;box-shadow:var(--shadow)}}
label.f{{display:flex;flex-direction:column;gap:5px;flex:0 0 auto;min-width:150px}}
label.f.grow{{flex:1 1 200px}}label.f.grow2{{flex:2 1 240px}}
label.f>span{{font-size:11px;font-weight:700;letter-spacing:.07em;text-transform:uppercase;color:var(--muted)}}
input,select{{width:100%;height:44px;background:var(--bg);color:var(--text);border:1px solid var(--line);border-radius:12px;padding:0 14px;font:inherit;font-size:14px;outline:none;transition:.15s}}
select{{appearance:none;-webkit-appearance:none;padding-right:38px;cursor:pointer;background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='8' fill='none' stroke='%238d94a8' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M1 1.5l5 5 5-5'/%3E%3C/svg%3E");background-repeat:no-repeat;background-position:right 14px center}}
input:focus,select:focus{{border-color:var(--accent);box-shadow:0 0 0 4px color-mix(in srgb,var(--accent) 22%,transparent)}}
button{{height:44px;background:linear-gradient(135deg,#5b5bf0,#7c3aed);color:#fff;border:0;border-radius:12px;padding:0 30px;font:inherit;font-size:14px;font-weight:700;cursor:pointer;box-shadow:0 8px 18px -8px #5b5bf0;transition:.15s}}
button:hover{{transform:translateY(-1px)}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:18px;box-shadow:var(--shadow);overflow-x:auto}}
table{{width:100%;border-collapse:collapse;table-layout:fixed}}
th{{text-align:left;font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.09em;color:var(--muted);padding:14px 18px;background:var(--bg);border-bottom:1px solid var(--line)}}
td{{padding:16px 18px;border-bottom:1px solid var(--line);vertical-align:top;transition:background .12s}}
tr:last-child td{{border-bottom:0}}
tbody tr:hover td{{background:var(--soft)}}
tbody tr:hover td:first-child{{box-shadow:inset 4px 0 0 var(--accent)}}
.chip{{display:inline-block;background:hsl(var(--h) 85% var(--chipbg));color:hsl(var(--h) 60% var(--chipfg));padding:4px 11px;border-radius:999px;font-size:12px;font-weight:700;white-space:nowrap}}
a.title{{color:var(--text);font-weight:700;font-size:15px;line-height:1.35;text-decoration:none;overflow-wrap:anywhere;word-break:break-all}}
a.title:hover{{color:var(--accent)}}
th:nth-child(1){{width:150px}}th:nth-child(3){{width:140px}}th:nth-child(4){{width:175px}}
th{{white-space:nowrap}}td:nth-child(4){{white-space:nowrap}}
td:nth-child(2){{overflow-wrap:anywhere}}
td:nth-child(3){{white-space:nowrap;font-weight:600}}
.url{{color:var(--muted);font-size:12px;word-break:break-all;max-width:620px;margin-top:2px}}
.src{{color:var(--muted);font-size:11px;font-weight:400}}
.badge{{display:inline-block;margin-top:4px;background:var(--greensoft);color:var(--green);font-size:10px;font-weight:800;letter-spacing:.07em;padding:2px 9px;border-radius:999px}}
.muted{{color:var(--muted);white-space:nowrap}}
.layout{{display:grid;grid-template-columns:360px minmax(0,1fr);gap:22px;align-items:start}}
aside{{position:sticky;top:16px;max-height:calc(100vh - 32px);overflow-y:auto;border-radius:18px;scrollbar-width:thin}}
@media(max-width:900px){{.layout{{grid-template-columns:1fr}}aside{{position:static;max-height:none}}}}
@media(max-width:700px){{
.wrap{{padding:14px 12px 40px}}
header.hero{{padding:20px 18px;border-radius:18px;gap:12px;margin-bottom:16px}}
h1{{font-size:24px}}.logo{{width:44px;height:44px;font-size:22px}}
.live{{margin-left:0;font-size:12px;padding:7px 12px}}
.stats{{grid-template-columns:1fr 1fr;gap:10px}}.stat{{padding:14px 14px 12px}}.stat b{{font-size:26px}}
.seg a{{padding:8px 14px}}
form{{padding:12px;gap:10px}}label.f,label.f.grow,label.f.grow2{{flex:1 1 100%;min-width:0}}button{{width:100%}}
.card{{overflow-x:visible}}
table,tbody{{display:block}}thead{{display:none}}
tr{{display:grid;grid-template-columns:1fr 1fr;gap:2px 12px;padding:14px;border-bottom:1px solid var(--line)}}
tr:last-child{{border-bottom:0}}
td{{display:block;padding:0;border:0;min-width:0}}
td:nth-child(1){{grid-column:1/3;margin-bottom:6px}}
td:nth-child(2){{grid-column:1/3;margin-bottom:8px}}
td:nth-child(3),td:nth-child(4){{white-space:normal;font-size:12.5px}}
td:nth-child(3)::before{{content:"Went live";display:block;font-size:10px;font-weight:700;letter-spacing:.07em;text-transform:uppercase;color:var(--muted)}}
td:nth-child(4)::before{{content:"First seen";display:block;font-size:10px;font-weight:700;letter-spacing:.07em;text-transform:uppercase;color:var(--muted)}}
td.empty{{grid-column:1/3;padding:30px 0}}
tbody tr:hover td:first-child{{box-shadow:none}}
.url{{max-width:none}}
}}
aside .card{{padding:18px!important}}
aside .card>.sub{{font-size:15px;color:var(--text)}}
.sums{{display:flex;flex-direction:column;gap:7px}}
a.sum{{position:relative;overflow:hidden;display:flex;align-items:center;gap:11px;padding:10px 13px 14px;border:1px solid var(--line);border-radius:12px;color:var(--text);text-decoration:none;
 transition:.15s}}
a.sum::after{{content:"";position:absolute;left:0;bottom:0;height:4px;width:var(--w);background:hsl(var(--h) 75% 55%);border-radius:0 4px 4px 0}}
a.sum .dot{{flex:none;width:10px;height:10px;border-radius:50%;background:hsl(var(--h) 75% 55%)}}
a.sum .lbl{{flex:1;min-width:0;font-weight:700;font-size:13px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
a.sum .lbl small{{display:block;font-weight:400;font-size:11px;color:var(--muted)}}
a.sum b{{font-size:16px;letter-spacing:-.3px}}
a.sum:hover{{transform:translateX(3px);border-color:hsl(var(--h) 70% 55%)}}
a.sum.on{{border-color:var(--accent);box-shadow:0 0 0 3px color-mix(in srgb,var(--accent) 25%,transparent)}}
.empty{{text-align:center;color:var(--muted);padding:48px}}
footer{{color:var(--muted);font-size:12.5px;margin-top:16px;text-align:center}}
footer a{{display:inline-block;padding:6px 14px;border:1px solid var(--line);border-radius:10px;color:var(--accent);text-decoration:none;font-weight:700;background:var(--card)}}
</style></head><body><div class=wrap>
<header class=hero><div class=logo>🚀</div><div><h1>Launch Watcher</h1><div class=sub>New pages across {len(sites)} competitor sites, with go-live dates</div></div><div class=live><i></i>Watching {len(sites)} sites &middot; {today}</div></header>
<div class=layout><aside><div class=card style="padding:14px 16px"><div class=sub style="margin-bottom:10px;font-weight:600">What's new (last 7 days), by category{f' · {e(site)}' if site else ''} <span class=muted style="font-weight:400">(click to filter)</span></div><div class=sums>{summ_html}</div></div></aside><main>
<div class=seg>{seg_html}</div>
<div class=stats>
<div class=stat><b>{total:,}</b><span>Pages tracked</span></div>
<div class=stat><b>{new or 0:,}</b><span>New &middot; last 7 days</span></div>
<div class=stat><b>{live_today:,}</b><span>Live today ({today})</span></div>
<div class=stat><b>{len(sites)}</b><span>Sites watched</span></div>
</div>
{notice}
<form>
<label class=f><span>Domain</span><select name=seg onchange="this.form.site.value='';this.form.cat.value='';this.form.submit()"><option value=''>All domains</option>{seg_opts}</select></label>
<label class=f><span>Site</span><select name=site onchange="this.form.cat.value='';this.form.submit()"><option value=''>All sites</option>{opts}</select></label>
<label class="f grow"><span>Category</span><select name=cat onchange="this.form.submit()"><option value=''>All categories</option>{cat_opts}</select></label>
<label class="f grow2"><span>Search</span><input name=q placeholder="Search title or URL…" value="{e(q)}"></label>
<label class=f><span>Show</span><select name=show onchange="this.form.submit()"><option value=7d{' selected' if show == '7d' else ''}>New &middot; last 7 days</option><option value=all{' selected' if show == 'all' else ''}>{'Everything stored' if ONLINE else 'All pages'}</option></select></label>
<label class=f><span>Sort</span><select name=order onchange="this.form.submit()"><option value=new{' selected' if order == 'new' else ''}>Newest first</option><option value=old{' selected' if order == 'old' else ''}>Oldest first</option></select></label>
<button>Filter</button></form>
<div class=card><table><thead><tr><th>Site<th>Page<th>Went live<th>First seen (UTC)</tr></thead><tbody>{body}</tbody></table></div>
<footer><b>{matched:,}</b> matching pages &middot; {LIMIT} per page, newest first</footer>{nav}{note}{online_note}
</main></div></div></body></html>"""


def safe_render(qs):
    """render(), but show a friendly page if watcher.db is missing (e.g. on Vercel)."""
    try:
        return render(qs).encode()
    except Exception as err:  # sqlite3.Error / psycopg.Error / missing driver
        msg = html.escape(str(err))
        return (f"<!doctype html><meta charset=utf-8><title>Launch Watcher</title>"
                f"<body style='font:16px system-ui;max-width:640px;margin:15vh auto;padding:0 20px'>"
                f"<h2>Launch Watcher</h2><p>No data available here: the dashboard reads <code>watcher.db</code>, "
                f"which is generated by <code>watcher.py</code> on your own machine and is not part of the repository.</p>"
                f"<p>Run it locally: <code>python3 watcher.py run &amp;&amp; python3 server.py</code></p>"
                f"<p style='color:#888;font-size:13px'>{msg}</p></body>").encode()


class handler(BaseHTTPRequestHandler):  # name required by Vercel's Python runtime
    def do_GET(self):
        u = urlparse(self.path)
        if u.path != "/":
            self.send_error(404); return
        out = safe_render(parse_qs(u.query))
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    print(f"Serving on http://localhost:{PORT}")
    ThreadingHTTPServer(("127.0.0.1", PORT), handler).serve_forever()
