#!/usr/bin/env python3
"""Local dashboard for watcher.db.  Usage: python3 server.py [port]  ->  http://localhost:8000"""
import html
import os
import sqlite3
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import date
from urllib.parse import urlparse, parse_qs, urlencode, unquote

UNRELIABLE_RATIO = 0.25

DB =os.path.join(os.path.dirname(os.path.abspath(__file__)), "watcher.db")
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
LIMIT = 200


def query(sql, args=()):
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def render(qs):
    site = qs.get("site", [""])[0]
    cat = qs.get("cat", [""])[0]
    q = qs.get("q", [""])[0]
    new_only = qs.get("new", ["1"])[0] == "1"
    try:
        pg = max(1, int(qs.get("p", ["1"])[0]))
    except ValueError:
        pg = 1
    today = date.today().isoformat()
    like = today + "%"
    # Sites whose sitemap stamps most pages with today's date are not a real "went live today" signal.
    reliable, unreliable = [], []
    for s, n, t in query("SELECT site, count(*), sum(went_live LIKE ?) FROM pages GROUP BY site", (like,)):
        (unreliable if n and (t or 0) / n > UNRELIABLE_RATIO else reliable).append(s)
    ph = ",".join("?" * len(reliable)) or "''"
    new_cond = f"(baseline=0 OR (went_live LIKE ? AND site IN ({ph})))"
    new_args = [like, *reliable]

    where, args = [], []
    if site:
        where.append("site=?"); args.append(site)
    if q:
        where.append("(title LIKE ? OR url LIKE ?)"); args += [f"%{q}%"] * 2
    if cat:
        where.append("category=?"); args.append(cat)
    if new_only:
        where.append(new_cond); args += new_args
    w =("WHERE " + " AND ".join(where)) if where else ""
    matched = query(f"SELECT count(*) FROM pages {w}", args)[0][0]
    pages_n = max(1, -(-matched // LIMIT))
    pg = min(pg, pages_n)
    rows = query(f"SELECT site,title,url,went_live,went_live_source,first_seen FROM pages {w} "
                 f"ORDER BY COALESCE(went_live, first_seen) DESC LIMIT {LIMIT} OFFSET {(pg - 1) * LIMIT}", args)
    sites = [r[0] for r in query("SELECT DISTINCT site FROM pages ORDER BY 1")]
    total = query("SELECT count(*) FROM pages")[0][0]
    new = query(f"SELECT count(*) FROM pages WHERE {new_cond}", new_args)[0][0]
    live_today = query(f"SELECT count(*) FROM pages WHERE went_live LIKE ? AND site IN ({ph})", [like, *reliable])[0][0]
    base_qs = urlencode({"site": site, "cat": cat, "q": q, "new": "1" if new_only else "0"})
    # category dropdown: categories of the selected site (or all sites), most pages first
    cw, ca = ("WHERE site=?", [site]) if site else ("", [])
    cats = query(f"SELECT category, count(*) c FROM pages {cw} GROUP BY category ORDER BY c DESC LIMIT 300", ca)
    if cat and cat not in [c for c, _ in cats]:
        cats.append((cat, 0))
    # category-wise summary of what is new (respects the site filter)
    sw, sa = (" AND site=?", [site]) if site else ("", [])
    summ = query(f"SELECT site, category, count(*) c, max(went_live) FROM pages WHERE {new_cond}{sw} "
                 f"GROUP BY site, category ORDER BY c DESC LIMIT 40", new_args + sa)
    summ_html = "".join(
        f'<a class="sum{" on" if (s == site and c == cat) else ""}" href="/?{urlencode({"site": s, "cat": c or "", "new": 1})}">'
        f'<b>{n:,}</b> {html.escape((c or "(none)") if site else f"{s} / {c}")}'
        f'<small>latest {html.escape((lw or "—")[:10])}</small></a>'
        for s, c, n, lw in summ) or "<span class=muted>Nothing new yet.</span>"
    cat_opts ="".join(f'<option value="{html.escape(c or "")}"{" selected" if c == cat else ""}>{html.escape(c or "")} ({n:,})</option>'
                       for c, n in cats)
    nav = ""
    if pages_n > 1:
        prev = f'<a href="/?{base_qs}&p={pg - 1}">&larr; Prev</a>' if pg > 1 else ""
        nxt = f'<a href="/?{base_qs}&p={pg + 1}">Next &rarr;</a>' if pg < pages_n else ""
        nav = f"<footer>{prev} &nbsp; Page {pg} of {pages_n} &nbsp; {nxt}</footer>"
    note = (f"<footer>Not counted as 'live today' (their sitemaps date nearly every page as today, so it isn't a launch signal): "
            f"{', '.join(unreliable)}. New URLs on these sites are still caught.</footer>") if unreliable else ""
    e = html.escape
    opts = "".join(f'<option{" selected" if s == site else ""}>{e(s)}</option>' for s in sites)
    body = "".join(
        f"<tr><td><span class=chip>{e(r[0])}</span></td>"
        f"<td><a class=title href='{e(r[2])}' target=_blank>{e(r[1] or unquote(r[2]))}</a>"
        f"<div class=url>{e(unquote(r[2]))}</div></td>"
        f"<td>{e((r[3] or '—')[:10])}<div class=src>{e(r[4] or '')}</div></td>"
        f"<td class=muted>{e(r[5][:16].replace('T', ' '))}</td></tr>"
        for r in rows) or "<tr><td colspan=4 class=empty>No pages match these filters.</td></tr>"
    return f"""<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>Launch Watcher</title>
<style>
:root{{--bg:#f6f7fb;--card:#fff;--text:#1b1f2a;--muted:#7a8194;--line:#e8eaf1;--accent:#5b5bf0;--accent-soft:#ececff}}
@media(prefers-color-scheme:dark){{:root{{--bg:#0e1118;--card:#171b25;--text:#e8eaf2;--muted:#8d94a8;--line:#262c3a;--accent:#8b8bff;--accent-soft:#25264a}}}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--text);font:14px/1.5 Inter,system-ui,-apple-system,sans-serif}}
.wrap{{max-width:1500px;margin:0 auto;padding:32px 20px 48px}}
header{{display:flex;align-items:center;gap:12px;margin-bottom:24px}}
.logo{{width:38px;height:38px;border-radius:10px;background:linear-gradient(135deg,#5b5bf0,#a06bff);display:grid;place-items:center;color:#fff;font-size:20px}}
h1{{font-size:22px;margin:0}}
.sub{{color:var(--muted);font-size:13px}}
.stats{{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:14px;margin-bottom:20px}}
.stat{{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:16px 18px}}
.stat b{{display:block;font-size:26px;letter-spacing:-.5px}}
.stat span{{color:var(--muted);font-size:12px;text-transform:uppercase;letter-spacing:.06em}}
form{{display:flex;flex-wrap:wrap;gap:10px;background:var(--card);border:1px solid var(--line);border-radius:14px;padding:12px;margin-bottom:20px}}
input,select{{background:var(--bg);color:var(--text);border:1px solid var(--line);border-radius:10px;padding:9px 12px;font:inherit;outline:none}}
input{{flex:1;min-width:200px}}
input:focus,select:focus{{border-color:var(--accent)}}
button{{background:var(--accent);color:#fff;border:0;border-radius:10px;padding:9px 20px;font:inherit;font-weight:600;cursor:pointer}}
button:hover{{opacity:.9}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:14px;overflow:hidden}}
table{{width:100%;border-collapse:collapse}}
th{{text-align:left;font-size:11px;text-transform:uppercase;letter-spacing:.07em;color:var(--muted);padding:12px 16px;background:var(--bg);border-bottom:1px solid var(--line)}}
td{{padding:14px 16px;border-bottom:1px solid var(--line);vertical-align:top}}
tr:last-child td{{border-bottom:0}}
tbody tr:hover{{background:var(--accent-soft)}}
.chip{{display:inline-block;background:var(--accent-soft);color:var(--accent);padding:3px 10px;border-radius:999px;font-size:12px;font-weight:600;white-space:nowrap}}
a.title{{color:var(--text);font-weight:600;text-decoration:none;overflow-wrap:anywhere;word-break:break-all}}
.card{{overflow-x:auto}}table{{table-layout:fixed}}
th:nth-child(1){{width:130px}}th:nth-child(3){{width:120px}}th:nth-child(4){{width:140px}}
td:nth-child(2){{overflow-wrap:anywhere}}
a.title:hover{{color:var(--accent)}}
.url{{color:var(--muted);font-size:12px;word-break:break-all;max-width:520px}}
.src{{color:var(--muted);font-size:11px}}
.muted{{color:var(--muted);white-space:nowrap}}
td:nth-child(3){{white-space:nowrap}}
.layout{{display:grid;grid-template-columns:340px minmax(0,1fr);gap:20px;align-items:start}}
aside{{position:sticky;top:16px;max-height:calc(100vh - 32px);overflow-y:auto}}
@media(max-width:900px){{.layout{{grid-template-columns:1fr}}aside{{position:static;max-height:none}}}}
.sums{{display:flex;flex-direction:column;gap:6px}}
a.sum{{display:grid;grid-template-columns:auto 1fr auto;align-items:baseline;gap:8px;background:var(--bg);border:1px solid var(--line);border-radius:10px;padding:6px 12px;color:var(--text);text-decoration:none;font-size:13px}}
a.sum b{{color:var(--accent)}}a.sum small{{color:var(--muted);font-size:11px}}
a.sum:hover,a.sum.on{{border-color:var(--accent);background:var(--accent-soft)}}
.empty{{text-align:center;color:var(--muted);padding:40px}}
footer{{color:var(--muted);font-size:12px;margin-top:14px;text-align:center}}
</style></head><body><div class=wrap>
<header><div class=logo>🚀</div><div><h1>Launch Watcher</h1><div class=sub>New pages across competitor sites, with go-live dates</div></div></header>
<div class=layout><aside><div class=card style="padding:14px 16px"><div class=sub style="margin-bottom:10px;font-weight:600">What's new, by category{f' · {e(site)}' if site else ''} <span class=muted style="font-weight:400">(click to filter)</span></div><div class=sums>{summ_html}</div></div></aside><main>
<div class=stats>
<div class=stat><b>{total:,}</b><span>Pages tracked</span></div>
<div class=stat><b>{new or 0:,}</b><span>New (incl. live today)</span></div>
<div class=stat><b>{live_today:,}</b><span>Live today ({today})</span></div>
<div class=stat><b>{len(sites)}</b><span>Sites watched</span></div>
</div>
<form><select name=site onchange="this.form.cat.value='';this.form.submit()"><option value=''>All sites</option>{opts}</select>
<select name=cat onchange="this.form.submit()"><option value=''>All categories</option>{cat_opts}</select>
<input name=q placeholder="Search title or URL…" value="{e(q)}">
<select name=new><option value=1{' selected' if new_only else ''}>New only</option><option value=0{'' if new_only else ' selected'}>All pages</option></select>
<button>Filter</button></form>
<div class=card><table><thead><tr><th>Site<th>Page<th>Went live<th>First seen (UTC)</tr></thead><tbody>{body}</tbody></table></div>
<footer><b>{matched:,}</b> matching pages &middot; {LIMIT} per page, newest first</footer>{nav}{note}
</main></div></div></body></html>"""


class H(BaseHTTPRequestHandler):
    def do_GET(self):
        u = urlparse(self.path)
        if u.path != "/":
            self.send_error(404); return
        out = render(parse_qs(u.query)).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    print(f"Serving on http://localhost:{PORT}")
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
