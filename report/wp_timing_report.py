#!/usr/bin/env python3
"""
wp_timing_report.py - turn a wp-timing JSON-lines log into a dashboard.

Each log line is one JSON object, e.g.
  {"ts":"2026-01-01T12:00:00+00:00","pid":12345,"method":"GET","uri":"/",
   "status":200,"type":"front","slow":true,"total_ms":2452,"queries":77,
   "mem_mb":362.2,"redis_calls":347,"redis_time":0.04,"opcache":{...}}

Usage:
  wp_timing_report.py wp-timing.log                    # -> wp-timing-report.html
  wp_timing_report.py a.log b.log.gz -o report.html     # several files, .gz ok
  tail -n 5000 wp-timing.log | wp_timing_report.py -    # stdin
  wp_timing_report.py wp-timing.log --text              # console summary only
  wp_timing_report.py wp-timing.log --since 2026-01-01T12:00 --until 2026-01-01T13:00

Python 3.8+, standard library only. The HTML output is a single self-contained
file (no CDN, no external assets) so it can be opened anywhere or attached.
"""
import argparse
import gzip
import html
import json
import re
import statistics
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone

VERSION = "1.0.0"


# --------------------------------------------------------------------------- #
# Loading
# --------------------------------------------------------------------------- #
def open_any(path):
    if path == "-":
        return sys.stdin
    if path.endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return open(path, "r", encoding="utf-8", errors="replace")


def parse_ts(s):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


def load(paths, since=None, until=None):
    rows, bad = [], 0
    for p in paths:
        with open_any(p) as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:
                    bad += 1
                    continue
                dt = parse_ts(r.get("ts", ""))
                if dt is None:
                    bad += 1
                    continue
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                if since and dt < since:
                    continue
                if until and dt > until:
                    continue
                r["_dt"] = dt
                rows.append(r)
    rows.sort(key=lambda r: r["_dt"])
    return rows, bad


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def pct(values, p):
    """Nearest-rank percentile."""
    if not values:
        return None
    v = sorted(values)
    k = max(0, min(len(v) - 1, int(round(p / 100.0 * len(v) + 0.5)) - 1))
    return v[k]


def num(r, key, default=0.0):
    v = r.get(key)
    return default if v is None else v


def normalize_uri(uri):
    """Group URIs into endpoints so counts and percentiles mean something."""
    path, _, query = uri.partition("?")
    params = {}
    for part in query.split("&"):
        if "=" in part:
            k, _, v = part.partition("=")
            params[k] = v
        elif part:
            params[part] = ""
    if path.endswith("/wp-cron.php"):
        return "/wp-cron.php"
    if path.endswith("/admin-ajax.php"):
        return "admin-ajax: " + (params.get("action") or "(POST body action)")
    if "wc-ajax" in params:
        return "wc-ajax: " + params["wc-ajax"]
    if path.startswith("/wp-json/"):
        # collapse numeric ids
        return re.sub(r"/\d+(?=/|$)", "/{id}", path)
    if path in ("", "/") and "v" in params and params["v"].isdigit():
        return "/?v={timestamp}"
    if path in ("", "/") and "p" in params:
        return "/?p={id}"
    if path in ("", "/") and "s" in params:
        return "/?s={search}"
    return path or "/"


def fmt_ms(v):
    if v is None:
        return "-"
    return f"{v/1000:.2f} s" if v >= 1000 else f"{v:.0f} ms"


# --------------------------------------------------------------------------- #
# Analysis
# --------------------------------------------------------------------------- #
def analyse(rows):
    n = len(rows)
    t0, t1 = rows[0]["_dt"], rows[-1]["_dt"]
    minutes = max((t1 - t0).total_seconds() / 60.0, 1 / 60.0)
    totals = [num(r, "total_ms") for r in rows]
    mems = [num(r, "mem_mb") for r in rows]
    queries = [num(r, "queries") for r in rows]
    redis_ms = [num(r, "redis_time") * 1000 for r in rows]

    # ---- endpoints ------------------------------------------------------- #
    groups = defaultdict(list)
    for r in rows:
        r["_ep"] = normalize_uri(r.get("uri", ""))
        groups[r["_ep"]].append(r)
    endpoints = []
    for ep, rs in groups.items():
        t = [num(x, "total_ms") for x in rs]
        endpoints.append({
            "endpoint": ep,
            "type": Counter(x.get("type", "?") for x in rs).most_common(1)[0][0],
            "count": len(rs),
            "p50": pct(t, 50), "p95": pct(t, 95), "max": max(t),
            "sum_s": round(sum(t) / 1000, 1),
            "queries": round(statistics.mean(num(x, "queries") for x in rs), 1),
            "mem": round(statistics.mean(num(x, "mem_mb") for x in rs), 1),
            "redis_ms": round(statistics.mean(num(x, "redis_time") * 1000 for x in rs), 1),
            "statuses": dict(Counter(str(x.get("status")) for x in rs)),
        })
    endpoints.sort(key=lambda e: e["sum_s"], reverse=True)

    # ---- by type / status ------------------------------------------------ #
    by_type = []
    tmp = defaultdict(list)
    for r in rows:
        tmp[r.get("type", "?")].append(num(r, "total_ms"))
    for ty, t in sorted(tmp.items(), key=lambda kv: -len(kv[1])):
        by_type.append({"type": ty, "count": len(t), "p50": pct(t, 50), "p95": pct(t, 95)})
    by_status = sorted(Counter(str(r.get("status")) for r in rows).items())

    # ---- per-minute ------------------------------------------------------ #
    per_min = defaultdict(list)
    for r in rows:
        per_min[r["_dt"].strftime("%H:%M")].append(num(r, "total_ms"))
    timeline = [{"m": k, "count": len(v), "p50": pct(v, 50)} for k, v in sorted(per_min.items())]

    # ---- latency histogram ---------------------------------------------- #
    edges = [0, 500, 1000, 1500, 2000, 2500, 3000, 4000, 5000, 7500, 10000, float("inf")]
    hist = []
    for lo, hi in zip(edges, edges[1:]):
        c = sum(1 for t in totals if lo <= t < hi)
        label = f"{lo/1000:g}-{hi/1000:g}s" if hi != float("inf") else f"{lo/1000:g}s+"
        hist.append({"label": label, "count": c})
    while hist and hist[-1]["count"] == 0:
        hist.pop()
    while hist and hist[0]["count"] == 0:
        hist.pop(0)

    # ---- opcache --------------------------------------------------------- #
    oc_series = []
    for r in rows:
        oc = r.get("opcache") or {}
        if oc.get("hit_pct") is not None:
            oc_series.append({"ts": r["ts"], "hit": oc.get("hit_pct")})
    oc_last = next((r.get("opcache") for r in reversed(rows) if r.get("opcache")), {}) or {}

    # ---- raw points (for scatter + table) ------------------------------- #
    points = [{
        "ts": r["ts"], "t": r["_dt"].timestamp(), "ms": num(r, "total_ms"),
        "type": r.get("type", "?"), "status": r.get("status"), "method": r.get("method", ""),
        "uri": r.get("uri", ""), "ep": r["_ep"], "q": num(r, "queries"),
        "mem": num(r, "mem_mb"), "redis": round(num(r, "redis_time") * 1000, 1),
        "pid": r.get("pid"),
    } for r in rows]

    summary = {
        "n": n, "start": t0.isoformat(), "end": t1.isoformat(), "minutes": round(minutes, 1),
        "rpm": round(n / minutes, 1),
        "p50": pct(totals, 50), "p95": pct(totals, 95), "max": max(totals),
        "mem_p50": pct(mems, 50), "mem_max": max(mems),
        "q_p50": pct(queries, 50), "redis_p50": round(pct(redis_ms, 50), 1),
        "slow_share": round(100 * sum(1 for r in rows if r.get("slow")) / n, 1),
        "workers": len({r.get("pid") for r in rows}),
    }
    findings = build_findings(rows, summary, endpoints, oc_last, minutes)
    return {
        "summary": summary, "findings": findings, "endpoints": endpoints,
        "by_type": by_type, "by_status": by_status, "timeline": timeline,
        "hist": hist, "opcache": oc_series, "opcache_last": oc_last, "points": points,
    }


def build_findings(rows, s, endpoints, oc, minutes):
    """Rule-based checks. severity: critical | serious | warning | info."""
    F = []
    n = s["n"]

    # OPcache
    if oc:
        full = oc.get("full") or (oc.get("mem_free_mb") is not None and oc.get("mem_free_mb") < 5)
        hit = oc.get("hit_pct")
        if full or (hit is not None and hit < 90):
            bits = []
            if full:
                bits.append(f"OPcache memory is full ({oc.get('mem_free_mb')} MB free)")
            if oc.get("strings_free_mb") is not None and oc.get("strings_free_mb") < 1:
                bits.append("the interned strings buffer is exhausted")
            if hit is not None:
                bits.append(f"hit rate is {hit:.1f}%")
            detail = "; ".join(bits) + "."
            if (oc.get("oom_restarts") or 0) == 0 and (oc.get("wasted_pct") or 0) < 5 and full:
                detail += (" With 0% wasted memory OPcache never triggers a restart, so it stays full and any"
                           " file not already cached is compiled from source on every request.")
            F.append({"sev": "critical", "title": "OPcache is full and mostly missing",
                      "detail": detail,
                      "fix": "Raise opcache.memory_consumption (e.g. 256-512) and opcache.interned_strings_buffer"
                             " (e.g. 32-64), then reload PHP-FPM. Keys used: " + str(oc.get("keys", "?")) +
                             " so max_accelerated_files is not the limit. Expect the ~1.2 s floor on even trivial"
                             " requests to drop sharply."})

    # Baseline bootstrap cost
    cheap = [r for r in rows if r.get("status") in (301, 302, 404) or num(r, "queries") <= 20]
    if cheap:
        floor = pct([num(r, "total_ms") for r in cheap], 50)
        if floor and floor > 800:
            F.append({"sev": "serious", "title": f"Redirects and 404s cost {fmt_ms(floor)} each (median)",
                      "detail": f"{len(cheap)} requests that do almost no work (redirects, 404s, ≤20 queries) still take "
                                f"{fmt_ms(floor)}. That is the cost of booting WordPress itself, not page work.",
                      "fix": "Fixing OPcache lowers this for everything. Move known redirects to nginx or Cloudflare"
                             " rules, and serve static paths (favicon.ico, scanner probes) without PHP."})

    # Static-ish paths through PHP
    static_hits = [r for r in rows if re.search(r"\.(ico|png|jpe?g|gif|svg|txt|css|js)$|^/ipfs/|/wp-content/",
                                                  r.get("uri", "").split("?")[0])]
    if static_hits:
        uris = sorted({r["uri"] for r in static_hits})[:5]
        F.append({"sev": "warning", "title": f"{len(static_hits)} static or probe requests reached PHP",
                  "detail": "Examples: " + ", ".join(uris),
                  "fix": "Return these from nginx (try_files / location blocks) or block probes at the WAF."})

    # WP-Cron
    cron = [r for r in rows if r.get("type") == "cron" or "/wp-cron.php" in r.get("uri", "")]
    if cron and len(cron) / minutes > 0.5:
        F.append({"sev": "warning", "title": f"wp-cron.php fired {len(cron)} times ({len(cron)/minutes:.1f}/min)",
                  "detail": f"Each spawn costs about {fmt_ms(pct([num(r,'total_ms') for r in cron],50))} and a PHP worker.",
                  "fix": "Set DISABLE_WP_CRON in wp-config.php and run cron from the system every 1-5 minutes."})

    # Action Scheduler
    asr = [r for r in rows if "as_async_request_queue_runner" in r.get("uri", "")]
    if asr:
        F.append({"sev": "warning", "title": f"Action Scheduler async runner: {len(asr)} runs, up to {fmt_ms(max(num(r,'total_ms') for r in asr))}",
                  "detail": "The async queue runner is triggered over admin-ajax and ties up a front-end PHP worker.",
                  "fix": "Run the queue from system cron with WP-CLI (wp action-scheduler run) and disable the async"
                         " runner (action_scheduler_allow_async_request_runner filter → false). Check what is queued."})

    # Uptime monitor cache-busting
    bust = [r for r in rows if r.get("_ep") == "/?v={timestamp}"]
    if len(bust) >= 3:
        gaps = [(b["_dt"] - a["_dt"]).total_seconds() for a, b in zip(bust, bust[1:])]
        F.append({"sev": "warning", "title": f"Cache-busting homepage hits every ~{statistics.median(gaps):.0f}s",
                  "detail": f"{len(bust)} requests to /?v=<timestamp> skip the page cache and render the full homepage"
                            f" ({fmt_ms(pct([num(r,'total_ms') for r in bust],50))} median). This looks like an uptime monitor.",
                  "fix": "Point the monitor at the cached homepage or a lightweight health endpoint, or lengthen its interval."})

    # Admin-ajax / wc-ajax chatter
    for ep in endpoints:
        if ep["endpoint"].startswith(("admin-ajax:", "wc-ajax:")) and ep["count"] >= 3:
            name = ep["endpoint"]
            hint = {
                "wc-ajax: get_refreshed_fragments": "Cart fragments run on every page view. Disable them on non-shop pages"
                                                     " or use a plugin/snippet that loads them only when the cart has items.",
                "admin-ajax: pys_get_pbid": "PixelYourSite calls this on page views. Check whether the plugin needs it,"
                                             " or move its tracking to server-side / Cloudflare Zaraz.",
            }.get(name, "Find the caller (plugin or theme JS) and cache, throttle or remove the call.")
            F.append({"sev": "warning", "title": f"{name}: {ep['count']} uncached calls, {fmt_ms(ep['p50'])} median",
                      "detail": f"Together these used {ep['sum_s']} s of PHP time in the window.", "fix": hint})

    # Memory
    if s["mem_p50"] and s["mem_p50"] > 256:
        F.append({"sev": "warning", "title": f"Requests use {s['mem_p50']:.0f} MB median (max {s['mem_max']:.0f} MB)",
                  "detail": "High per-request memory limits how many PHP-FPM workers fit in RAM and usually points to"
                            " heavy plugins loading on every request.",
                  "fix": "Profile a front-end request (Query Monitor / Xdebug / New Relic) to see which plugins load most."})

    # Redis is not it
    redis_share = statistics.mean(num(r, "redis_time") * 1000 / max(num(r, "total_ms"), 1) for r in rows) * 100
    if redis_share < 5:
        F.append({"sev": "info", "title": f"Redis object cache is not the bottleneck ({redis_share:.1f}% of request time)",
                  "detail": f"Median Redis time per request is {s['redis_p50']} ms.", "fix": ""})

    # Data quality
    if s["slow_share"] >= 99:
        F.append({"sev": "info", "title": "Every logged request is flagged slow",
                  "detail": "The logger appears to record only slow requests, so this shows the slow tail, not typical"
                            " traffic. Counts per minute are not total traffic.",
                  "fix": "Log a small random sample of fast requests too if you want a true baseline."})
    if all(r.get("db_ms") is None for r in rows) and all(r.get("php_ms") is None for r in rows):
        F.append({"sev": "info", "title": "db_ms and php_ms are always empty",
                  "detail": "Without these the log can't split time between database and PHP.",
                  "fix": "Enable SAVEQUERIES (or time $wpdb queries) in the timing plugin to fill db_ms."})

    order = {"critical": 0, "serious": 1, "warning": 2, "info": 3}
    F.sort(key=lambda f: order[f["sev"]])
    return F


# --------------------------------------------------------------------------- #
# Output: text
# --------------------------------------------------------------------------- #
def render_text(a, top):
    s = a["summary"]
    out = [f"wp-timing report  {s['start']} -> {s['end']}  ({s['minutes']} min)",
           f"requests {s['n']}  ({s['rpm']}/min)   p50 {fmt_ms(s['p50'])}  p95 {fmt_ms(s['p95'])}  max {fmt_ms(s['max'])}",
           f"memory p50 {s['mem_p50']} MB  max {s['mem_max']} MB   queries p50 {s['q_p50']}   redis p50 {s['redis_p50']} ms",
           ""]
    oc = a["opcache_last"]
    if oc:
        out.append(f"opcache: hit {oc.get('hit_pct')}%  full={oc.get('full')}  free {oc.get('mem_free_mb')} MB  "
                   f"strings free {oc.get('strings_free_mb')} MB  keys {oc.get('keys')}")
        out.append("")
    out.append("FINDINGS")
    for f in a["findings"]:
        out.append(f"  [{f['sev'].upper():8}] {f['title']}")
        if f["fix"]:
            out.append(f"             fix: {f['fix']}")
    out.append("")
    out.append(f"TOP {top} ENDPOINTS BY TOTAL TIME")
    out.append(f"  {'endpoint':52} {'n':>4} {'p50':>8} {'p95':>8} {'total':>8}")
    for e in a["endpoints"][:top]:
        out.append(f"  {e['endpoint'][:52]:52} {e['count']:>4} {fmt_ms(e['p50']):>8} {fmt_ms(e['p95']):>8} {e['sum_s']:>7}s")
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# Output: HTML
# --------------------------------------------------------------------------- #
HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__</title>
<style>
.viz-root{color-scheme:light;
 --surface-0:#f4f3f0;--surface-1:#fcfcfb;--border:#e2e1dc;--grid:#ecebe7;
 --text-primary:#0b0b0b;--text-secondary:#52514e;--text-muted:#7c7b76;
 --series-1:#2a78d6;--seq-light:#cde2fb;
 --good:#0ca30c;--warning:#fab219;--serious:#ec835a;--critical:#d03b3b;--info:#7c7b76}
@media (prefers-color-scheme:dark){:root:where(:not([data-theme="light"])) .viz-root{color-scheme:dark;
 --surface-0:#121211;--surface-1:#1a1a19;--border:#2f2f2d;--grid:#262624;
 --text-primary:#f0efec;--text-secondary:#c3c2b7;--text-muted:#8f8e87;--series-1:#3987e5;--seq-light:#184f95}}
:root[data-theme="dark"] .viz-root{color-scheme:dark;
 --surface-0:#121211;--surface-1:#1a1a19;--border:#2f2f2d;--grid:#262624;
 --text-primary:#f0efec;--text-secondary:#c3c2b7;--text-muted:#8f8e87;--series-1:#3987e5;--seq-light:#184f95}
*{box-sizing:border-box}
body{margin:0}
.viz-root{background:var(--surface-0);color:var(--text-primary);font:14px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;min-height:100vh;padding:24px}
.wrap{max-width:1280px;margin:0 auto}
h1{font-size:22px;margin:0 0 4px}h2{font-size:15px;margin:0 0 12px}
.sub{color:var(--text-secondary);margin-bottom:20px}
.grid{display:grid;gap:16px}
.tiles{grid-template-columns:repeat(auto-fit,minmax(160px,1fr));margin-bottom:16px}
.two{grid-template-columns:repeat(auto-fit,minmax(460px,1fr));margin-bottom:16px}
.card{background:var(--surface-1);border:1px solid var(--border);border-radius:10px;padding:16px;min-width:0}
.tile .k{color:var(--text-secondary);font-size:12px;text-transform:uppercase;letter-spacing:.04em}
.tile .v{font-size:26px;font-weight:650;margin-top:4px;font-variant-numeric:tabular-nums}
.tile .s{color:var(--text-muted);font-size:12px}
.badge{display:inline-flex;align-items:center;gap:5px;font-size:11px;font-weight:600;text-transform:uppercase;letter-spacing:.04em;padding:2px 8px;border-radius:999px;border:1px solid var(--border);color:var(--text-primary);white-space:nowrap}
.dot{width:8px;height:8px;border-radius:50%;display:inline-block}
.finding{display:grid;grid-template-columns:110px 1fr;gap:12px;padding:12px 0;border-top:1px solid var(--grid)}
.finding:first-of-type{border-top:0}
.finding .t{font-weight:600}.finding .d{color:var(--text-secondary);margin-top:2px}
.finding .f{margin-top:4px}.finding .f b{color:var(--text-secondary);font-weight:600}
svg{display:block;width:100%;height:auto;overflow:visible}
svg text{fill:var(--text-muted);font-size:11px;font-family:inherit}
.axis line,.gridl{stroke:var(--grid)}
.mark{fill:var(--series-1)}
.mark:hover,.mark.hot{fill-opacity:.75}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}
th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--grid);white-space:nowrap}
th{color:var(--text-secondary);font-weight:600;font-size:12px;cursor:pointer;user-select:none;position:sticky;top:0;background:var(--surface-1)}
th.num,td.num{text-align:right}
td.ep{white-space:normal;word-break:break-all;max-width:480px}
.scroll{max-height:460px;overflow:auto}
.controls{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:10px}
select,input{background:var(--surface-1);color:var(--text-primary);border:1px solid var(--border);border-radius:6px;padding:5px 8px;font:inherit}
#tip{position:fixed;pointer-events:none;background:var(--surface-1);color:var(--text-primary);border:1px solid var(--border);border-radius:8px;padding:8px 10px;font-size:12px;box-shadow:0 4px 16px rgba(0,0,0,.15);display:none;max-width:420px;z-index:10}
#tip .tk{color:var(--text-secondary)}
.legend{color:var(--text-secondary);font-size:12px;margin-top:6px}
footer{color:var(--text-muted);font-size:12px;margin-top:20px}
.toggle{float:right}
</style></head>
<body><div class="viz-root"><div class="wrap">
<button class="toggle badge" id="themeBtn" type="button">Toggle theme</button>
<h1>__TITLE__</h1>
<div class="sub" id="sub"></div>
<div class="grid tiles" id="tiles"></div>
<div class="card" style="margin-bottom:16px"><h2>Findings</h2><div id="findings"></div></div>
<div class="grid two">
 <div class="card"><h2>Response time per request</h2><div id="scatter"></div><div class="legend">Each dot is one logged request. Hover for the URI.</div></div>
 <div class="card"><h2>Response time distribution</h2><div id="hist"></div></div>
</div>
<div class="grid two">
 <div class="card"><h2>Median response time by request type</h2><div id="bytype"></div></div>
 <div class="card"><h2>Logged requests per minute</h2><div id="permin"></div></div>
</div>
<div class="grid two">
 <div class="card"><h2>Total PHP time by endpoint (top 10)</h2><div id="eptime"></div></div>
 <div class="card"><h2>OPcache hit rate</h2><div id="ocline"></div><div class="legend" id="ocnote"></div></div>
</div>
<div class="card" style="margin-bottom:16px"><h2>Endpoints</h2><div class="scroll"><table id="eptable"></table></div></div>
<div class="card"><h2>Requests</h2>
 <div class="controls"><label>Type <select id="ftype"><option value="">All</option></select></label>
 <label>Status <select id="fstatus"><option value="">All</option></select></label>
 <input id="fq" placeholder="Filter URI…" size="30"><span class="legend" id="rcount"></span></div>
 <div class="scroll"><table id="rtable"></table></div></div>
<footer id="foot"></footer>
</div><div id="tip"></div></div>
<script>
const D = __DATA__;
const $ = s => document.querySelector(s);
const esc = s => String(s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const fms = v => v == null ? '-' : (v >= 1000 ? (v/1000).toFixed(2)+' s' : Math.round(v)+' ms');
const S = D.summary;
const SEV = {critical:['var(--critical)','✖ Critical'],serious:['var(--serious)','▲ Serious'],warning:['var(--warning)','! Warning'],info:['var(--info)','i Info']};

// theme toggle (wins over OS setting both ways)
$('#themeBtn').onclick = () => {
  const r = document.documentElement, dark = r.dataset.theme ? r.dataset.theme === 'dark' : matchMedia('(prefers-color-scheme: dark)').matches;
  r.dataset.theme = dark ? 'light' : 'dark';
};

// tooltip
const tip = $('#tip');
function showTip(e, h){ tip.innerHTML = h; tip.style.display='block';
  const x = Math.min(e.clientX + 14, innerWidth - tip.offsetWidth - 8), y = Math.min(e.clientY + 14, innerHeight - tip.offsetHeight - 8);
  tip.style.left = x+'px'; tip.style.top = y+'px'; }
function hideTip(){ tip.style.display='none'; }
function bindTips(root){ root.querySelectorAll('[data-tip]').forEach(el => {
  el.addEventListener('mousemove', e => showTip(e, el.dataset.tip)); el.addEventListener('mouseleave', hideTip); }); }

// header + tiles
$('#sub').textContent = `${S.start.replace('T',' ')} → ${S.end.replace('T',' ')} · ${S.minutes} min · ${S.n} requests · ${S.workers} PHP workers seen`;
const oc = D.opcache_last || {};
const ocSev = oc.hit_pct == null ? null : (oc.hit_pct < 90 || oc.full ? 'critical' : oc.hit_pct < 98 ? 'warning' : null);
const tiles = [
  ['Requests', S.n, `${S.rpm}/min logged`],
  ['Median time', fms(S.p50), 'p50 total_ms'],
  ['p95 time', fms(S.p95), `max ${fms(S.max)}`],
  ['Median memory', S.mem_p50 + ' MB', `max ${S.mem_max} MB`],
  ['Median queries', S.q_p50, `Redis p50 ${S.redis_p50} ms`],
  ['OPcache hit', oc.hit_pct == null ? '-' : oc.hit_pct.toFixed(1)+'%', oc.full ? 'memory FULL' : (oc.mem_free_mb != null ? oc.mem_free_mb+' MB free' : ''), ocSev],
];
$('#tiles').innerHTML = tiles.map(([k,v,s,sev]) => `<div class="card tile"><div class="k">${k}</div><div class="v">${esc(v)}</div>
 <div class="s">${sev ? `<span class="badge"><span class="dot" style="background:${SEV[sev][0]}"></span>${SEV[sev][1]}</span> ` : ''}${esc(s)}</div></div>`).join('');

// findings
$('#findings').innerHTML = D.findings.length ? D.findings.map(f => `<div class="finding">
 <div><span class="badge"><span class="dot" style="background:${SEV[f.sev][0]}"></span>${SEV[f.sev][1]}</span></div>
 <div><div class="t">${esc(f.title)}</div><div class="d">${esc(f.detail)}</div>${f.fix ? `<div class="f"><b>Fix:</b> ${esc(f.fix)}</div>` : ''}</div></div>`).join('')
 : '<div class="legend">No issues detected.</div>';

// ---------- chart helpers ----------
function niceMax(v){ if(v<=0) return 1; const p = Math.pow(10, Math.floor(Math.log10(v))); for (const m of [1,1.5,2,2.5,3,4,5,6,8,10]) if (m*p >= v) return m*p; return 10*p; }
function yAxis(W, H, L, T, B, max, fmt){ let g=''; for(let i=0;i<=4;i++){ const v=max*i/4, y=T+(H-T-B)*(1-i/4);
  g+=`<line class="gridl" x1="${L}" x2="${W-8}" y1="${y}" y2="${y}"/><text x="${L-6}" y="${y+4}" text-anchor="end">${fmt(v)}</text>`; } return g; }
const fAxisMs = v => v >= 1000 ? (v/1000)+'s' : Math.round(v)+'';

// vertical bars, rounded top ends, 2px gaps
function bars(el, labels, values, opts={}){
  const W=560,H=opts.h||240,L=46,T=10,B=opts.rot?70:28, n=values.length, max=niceMax(Math.max(...values));
  const slot=(W-L-8)/n, bw=Math.max(2, Math.min(40, slot-2));
  let s=`<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(opts.title||'bar chart')}">`+yAxis(W,H,L,T,B,max,opts.yfmt||(v=>Math.round(v)));
  values.forEach((v,i)=>{ const h=(H-T-B)*v/max, x=L+slot*i+(slot-bw)/2, y=H-B-h, r=Math.min(4,bw/2,h);
    const path = h>0 ? `M${x},${H-B}V${y+r}Q${x},${y} ${x+r},${y}H${x+bw-r}Q${x+bw},${y} ${x+bw},${y+r}V${H-B}Z` : '';
    s+=`<g data-tip="${esc(opts.tip?opts.tip(i):labels[i]+': '+v)}"><rect x="${L+slot*i}" y="${T}" width="${slot}" height="${H-T-B}" fill="transparent"/><path class="mark" d="${path}"/></g>`;
    const lx=L+slot*i+slot/2; if(!opts.every || i%opts.every===0)
      s+= opts.rot ? `<text transform="translate(${lx},${H-B+10}) rotate(-40)" text-anchor="end">${esc(labels[i])}</text>` : `<text x="${lx}" y="${H-B+16}" text-anchor="middle">${esc(labels[i])}</text>`; });
  el.innerHTML=s+'</svg>'; bindTips(el); }

// horizontal bars
function hbars(el, labels, values, opts={}){
  const W=560,row=24,L=200,T=4,H=T+row*values.length+4, max=niceMax(Math.max(...values));
  let s=`<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(opts.title||'bar chart')}">`;
  values.forEach((v,i)=>{ const y=T+i*row, w=(W-L-60)*v/max, r=Math.min(4,w,9), bh=row-6;
    const path = w>0 ? `M${L},${y}H${L+w-r}Q${L+w},${y} ${L+w},${y+r}V${y+bh-r}Q${L+w},${y+bh} ${L+w-r},${y+bh}H${L}Z` : '';
    const lab = labels[i].length>30 ? labels[i].slice(0,29)+'…' : labels[i];
    s+=`<g data-tip="${esc(opts.tip?opts.tip(i):labels[i])}"><rect x="0" y="${y-2}" width="${W}" height="${row}" fill="transparent"/>
      <text x="${L-8}" y="${y+bh/2+4}" text-anchor="end" style="fill:var(--text-secondary)">${esc(lab)}</text><path class="mark" d="${path}"/>
      <text x="${L+w+6}" y="${y+bh/2+4}" style="fill:var(--text-primary)">${esc(opts.fmt?opts.fmt(v):v)}</text></g>`; });
  el.innerHTML=s+'</svg>'; bindTips(el); }

const tfmt = t => new Date(t*1000).toISOString().slice(11,16);
function timeAxis(W,H,L,B,t0,t1){ let g=''; for(let i=0;i<=5;i++){ const t=t0+(t1-t0)*i/5, x=L+(W-L-8)*i/5; g+=`<text x="${x}" y="${H-B+16}" text-anchor="middle">${tfmt(t)}</text>`; } return g; }

// scatter
(function(){ const P=D.points, W=560,H=260,L=46,T=10,B=28; const t0=P[0].t, t1=Math.max(P[P.length-1].t, t0+1), max=niceMax(Math.max(...P.map(p=>p.ms)));
  let s=`<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Response time per request over time">`+yAxis(W,H,L,T,B,max,fAxisMs)+timeAxis(W,H,L,B,t0,t1);
  P.forEach(p=>{ const x=L+(W-L-8)*(p.t-t0)/(t1-t0), y=T+(H-T-B)*(1-p.ms/max);
    s+=`<g data-tip="<b>${fms(p.ms)}</b> · ${esc(p.method)} ${esc(p.status)}<br>${esc(p.uri)}<br><span class=tk>${esc(p.ts)} · ${esc(p.type)} · ${p.q} queries · ${p.mem} MB</span>">
      <circle cx="${x}" cy="${y}" r="10" fill="transparent"/><circle class="mark" cx="${x}" cy="${y}" r="4" stroke="var(--surface-1)" stroke-width="2"/></g>`; });
  $('#scatter').innerHTML=s+'</svg>'; bindTips($('#scatter')); })();

bars($('#hist'), D.hist.map(h=>h.label), D.hist.map(h=>h.count), {title:'Response time distribution', rot:D.hist.length>8, tip:i=>`${D.hist[i].label}: ${D.hist[i].count} requests`});
hbars($('#bytype'), D.by_type.map(t=>`${t.type} (${t.count})`), D.by_type.map(t=>t.p50), {fmt:fms, tip:i=>`${D.by_type[i].type}: p50 ${fms(D.by_type[i].p50)}, p95 ${fms(D.by_type[i].p95)}, ${D.by_type[i].count} requests`});
bars($('#permin'), D.timeline.map(m=>m.m), D.timeline.map(m=>m.count), {title:'Requests per minute', every:Math.ceil(D.timeline.length/8), tip:i=>`${D.timeline[i].m}: ${D.timeline[i].count} requests, p50 ${fms(D.timeline[i].p50)}`});
const topE = D.endpoints.slice(0,10);
hbars($('#eptime'), topE.map(e=>e.endpoint), topE.map(e=>e.sum_s), {fmt:v=>v+' s', tip:i=>`${topE[i].endpoint}<br>${topE[i].count} requests · p50 ${fms(topE[i].p50)} · total ${topE[i].sum_s} s`});

// opcache line
(function(){ const O=D.opcache; if(!O.length){ $('#ocline').innerHTML='<div class="legend">No OPcache data in log.</div>'; return; }
  const W=560,H=200,L=46,T=10,B=28, ts=O.map(o=>Date.parse(o.ts)/1000), t0=ts[0], t1=Math.max(ts[ts.length-1],t0+1);
  let s=`<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="OPcache hit rate over time">`+yAxis(W,H,L,T,B,100,v=>v+'%')+timeAxis(W,H,L,B,t0,t1);
  const pts=O.map((o,i)=>[L+(W-L-8)*(ts[i]-t0)/(t1-t0), T+(H-T-B)*(1-o.hit/100)]);
  s+=`<polyline points="${pts.map(p=>p.join(',')).join(' ')}" fill="none" stroke="var(--series-1)" stroke-width="2" stroke-linejoin="round"/>`;
  O.forEach((o,i)=>{ s+=`<circle cx="${pts[i][0]}" cy="${pts[i][1]}" r="8" fill="transparent" data-tip="${esc(o.ts)}: ${o.hit}% hit"/>`; });
  const last=pts[pts.length-1]; s+=`<text x="${last[0]-4}" y="${last[1]-8}" text-anchor="end" style="fill:var(--text-primary)">${O[O.length-1].hit}%</text>`;
  $('#ocline').innerHTML=s+'</svg>'; bindTips($('#ocline'));
  $('#ocnote').textContent = `Latest: keys ${oc.keys ?? '?'} · ${oc.mem_free_mb ?? '?'} MB free · strings free ${oc.strings_free_mb ?? '?'} MB · wasted ${oc.wasted_pct ?? '?'}% · OOM restarts ${oc.oom_restarts ?? '?'}`; })();

// sortable tables
function table(el, cols, rows){ let key=null, dir=-1;
  function draw(){ const r=[...rows]; if(key) r.sort((a,b)=>{ const x=a[key], y=b[key]; return (typeof x==='number'&&typeof y==='number' ? x-y : String(x).localeCompare(String(y)))*dir; });
    el.innerHTML='<thead><tr>'+cols.map(c=>`<th class="${c.num?'num':''}" data-k="${c.k}">${c.label}${key===c.k?(dir>0?' ▲':' ▼'):''}</th>`).join('')+'</tr></thead><tbody>'+
      r.map(row=>'<tr>'+cols.map(c=>`<td class="${c.num?'num':''} ${c.cls||''}">${c.fmt?c.fmt(row[c.k],row):esc(row[c.k])}</td>`).join('')+'</tr>').join('')+'</tbody>';
    el.querySelectorAll('th').forEach(th=>th.onclick=()=>{ dir = key===th.dataset.k ? -dir : -1; key=th.dataset.k; draw(); }); }
  draw(); }
table($('#eptable'), [
  {k:'endpoint',label:'Endpoint',cls:'ep'},{k:'type',label:'Type'},{k:'count',label:'Count',num:1},
  {k:'p50',label:'p50',num:1,fmt:fms},{k:'p95',label:'p95',num:1,fmt:fms},{k:'max',label:'Max',num:1,fmt:fms},
  {k:'sum_s',label:'Total',num:1,fmt:v=>v+' s'},{k:'queries',label:'Avg queries',num:1},{k:'mem',label:'Avg MB',num:1},
  {k:'redis_ms',label:'Avg Redis ms',num:1},{k:'statuses',label:'Status',fmt:v=>esc(Object.entries(v).map(([k,c])=>k+'×'+c).join(' '))}], D.endpoints);

const types=[...new Set(D.points.map(p=>p.type))], statuses=[...new Set(D.points.map(p=>String(p.status)))].sort();
types.forEach(t=>$('#ftype').insertAdjacentHTML('beforeend',`<option>${esc(t)}</option>`));
statuses.forEach(t=>$('#fstatus').insertAdjacentHTML('beforeend',`<option>${esc(t)}</option>`));
function drawRaw(){ const ft=$('#ftype').value, fs=$('#fstatus').value, q=$('#fq').value.toLowerCase();
  const r=D.points.filter(p=>(!ft||p.type===ft)&&(!fs||String(p.status)===fs)&&(!q||p.uri.toLowerCase().includes(q)));
  $('#rcount').textContent = `${r.length} of ${D.points.length}`;
  table($('#rtable'), [{k:'ts',label:'Time',fmt:v=>esc(v.slice(11,19))},{k:'method',label:'Method'},{k:'status',label:'Status',num:1},{k:'type',label:'Type'},
    {k:'uri',label:'URI',cls:'ep'},{k:'ms',label:'Time',num:1,fmt:fms},{k:'q',label:'Queries',num:1},{k:'mem',label:'MB',num:1},{k:'redis',label:'Redis ms',num:1},{k:'pid',label:'PID',num:1}], r); }
['#ftype','#fstatus'].forEach(s=>$(s).onchange=drawRaw); $('#fq').oninput=drawRaw; drawRaw();
$('#foot').textContent = `Generated __GENERATED__ by wp_timing_report.py v__VERSION__ from __SOURCES__.`;
</script></body></html>"""


def render_html(a, title, sources):
    data = json.dumps(a, default=str, separators=(",", ":")).replace("</", "<\\/")
    return (HTML_TEMPLATE
            .replace("__TITLE__", html.escape(title))
            .replace("__DATA__", data)
            .replace("__GENERATED__", datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"))
            .replace("__VERSION__", VERSION)
            .replace("__SOURCES__", html.escape(", ".join(sources)).replace("\\", "/")))


# --------------------------------------------------------------------------- #
def main():
    ap = argparse.ArgumentParser(description="Build a dashboard from a wp-timing JSON-lines log.")
    ap.add_argument("files", nargs="+", help="log file(s); .gz supported; '-' for stdin")
    ap.add_argument("-o", "--output", default="wp-timing-report.html", help="HTML output path")
    ap.add_argument("-t", "--title", default=None, help="dashboard title (e.g. the site name)")
    ap.add_argument("--text", action="store_true", help="print a console summary instead of writing HTML")
    ap.add_argument("--json", action="store_true", help="print the computed analysis as JSON")
    ap.add_argument("--top", type=int, default=15, help="endpoints shown in --text (default 15)")
    ap.add_argument("--since", help="only include entries at/after this ISO time (UTC if no offset)")
    ap.add_argument("--until", help="only include entries at/before this ISO time (UTC if no offset)")
    args = ap.parse_args()

    def ts_arg(v):
        if not v:
            return None
        dt = parse_ts(v)
        if dt is None:
            ap.error(f"bad time: {v}")
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

    rows, bad = load(args.files, ts_arg(args.since), ts_arg(args.until))
    if not rows:
        sys.exit("No usable log entries found.")
    if bad:
        print(f"note: skipped {bad} unparseable line(s)", file=sys.stderr)

    a = analyse(rows)
    if args.json:
        a2 = dict(a); a2.pop("points")
        print(json.dumps(a2, indent=2, default=str))
        return
    if args.text:
        print(render_text(a, args.top))
        return
    title = args.title or "WordPress request timing"
    with open(args.output, "w", encoding="utf-8") as fh:
        fh.write(render_html(a, title, args.files))
    print(f"wrote {args.output}  ({a['summary']['n']} requests, {len(a['findings'])} findings)")
    print(render_text(a, 5).split("\n\nTOP")[0])


if __name__ == "__main__":
    main()
