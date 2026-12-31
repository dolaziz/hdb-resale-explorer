#!/usr/bin/env python3
"""sgp.fyi — HDB resale transaction explorer.

Stdlib-only HTTP server (no dependencies):
  GET /                    single page app
  GET /static/<file>       assets
  GET /api/meta            dataset freshness
  GET /api/suggest?q=      block/postal/street autocomplete
  GET /api/block?key=      everything for one block
"""
import gzip
import hashlib
import heapq
import http.client
import json
import math
import os
import re
import sqlite3
import tempfile
import threading
import time
from datetime import datetime
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(HERE, "data", "sgpfyi.db")
STATIC = os.path.join(HERE, "static")
PORT = int(os.environ.get("SGPFYI_PORT", "8090"))
HOST = os.environ.get("SGPFYI_HOST", "0.0.0.0")

ABBREV = {
    "AVE": "AVENUE", "AV": "AVENUE", "ST": "STREET", "RD": "ROAD", "DR": "DRIVE",
    "CRES": "CRESCENT", "CL": "CLOSE", "PK": "PARK", "JLN": "JALAN", "BT": "BUKIT",
    "NTH": "NORTH", "STH": "SOUTH", "CTRL": "CENTRAL", "PL": "PLACE",
    "TER": "TERRACE", "LK": "LINK", "GDNS": "GARDENS", "HTS": "HEIGHTS",
    "KG": "KAMPONG", "LOR": "LORONG", "UPP": "UPPER", "LWR": "LOWER",
    "MT": "MOUNT", "FT": "FORT", "EXT": "EXTENSION", "BDR": "BOUNDARY",
}

_NON_ALNUM_RE = re.compile(r"[^A-Z0-9' ]+")
_NON_DIGIT_RE = re.compile(r"[^0-9]")
_WS_RE = re.compile(r"\s+")

_BBOX_DEG = 0.006  # ~667 m at Singapore's latitude; wider than the 600 m search radius

_local = threading.local()
_blocks = []
_postal_index = {}
_meta = {}


def norm_street(s):
    s = (s or "").upper().replace(".", " ")
    s = _NON_ALNUM_RE.sub(" ", s)
    return " ".join(ABBREV.get(w, w) for w in s.split())


def db():
    con = getattr(_local, "con", None)
    if con is None:
        uri = f"file:{quote(DB)}?mode=ro"
        con = sqlite3.connect(uri, uri=True, check_same_thread=False)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA query_only=ON")
        con.execute("PRAGMA mmap_size=268435456")
        con.execute("PRAGMA cache_size=-16384")
        _local.con = con
    return con


def load_index():
    """Load the block index + dataset metadata into memory (called at boot)."""
    global _blocks, _postal_index, _meta
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    out = []
    postal_idx = {}
    for r in con.execute(
        "SELECT addr_key, block, street, town, postal, lat, lon, lease_year,"
        " n_tx, first_month, last_month FROM blocks"
    ):
        b = dict(r)
        b["postal"] = b["postal"] or ""
        b["street_norm"] = norm_street(b["street"])
        b["street_norm_words"] = set(b["street_norm"].split())
        b["label"] = f"{b['block']} {b['street']}"
        b["label_upper"] = b["label"].upper()
        b["words"] = set(
            f"{b['block']} {b['street']} {b['street_norm']} {b['postal']} {b['town'] or ''}".upper().split()
        )
        out.append(b)
        if b["postal"]:
            postal_idx.setdefault(b["postal"], []).append(b)
    _blocks = out
    _postal_index = postal_idx
    _town_median_psf.cache_clear()
    _nearby_candidates.cache_clear()
    row = con.execute(
        "SELECT MIN(month), MAX(month), COUNT(*) FROM tx"
    ).fetchone()
    _meta = {
        "first_month": row[0],
        "last_month": row[1],
        "transactions": row[2],
        "blocks": len(out),
        "built_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    mt = os.path.join(HERE, "data", "meta.json")
    if os.path.exists(mt):
        try:
            with open(mt, encoding="utf-8") as f:
                m = json.load(f)
            _meta["ingested_at"] = m.get("built_at")
            _meta["dataset_last_month"] = m.get("last_month")
        except Exception:  # noqa: BLE001
            pass
    con.close()


# ---------------------------------------------------------------- helpers
def median(vals):
    vals = [v for v in vals if v is not None]
    if not vals:
        return None
    return round(statistics_median(vals), 2)


def statistics_median(vals):
    s = sorted(vals)
    n = len(s)
    if n == 0:
        return 0
    if n % 2:
        return s[n // 2]
    return (s[n // 2 - 1] + s[n // 2]) / 2


def pct(a, b):
    if a is None or not b:
        return None
    return round((a - b) / b * 100, 1)


def month_add(m, delta):
    y, mo = int(m[:4]), int(m[5:7])
    y += (mo - 1 + delta) // 12
    mo = (mo - 1 + delta) % 12 + 1
    return f"{y:04d}-{mo:02d}"


def quarter(m):
    return f"{m[:4]} Q{(int(m[5:7]) - 1) // 3 + 1}"


def haversine(lat1, lon1, lat2, lon2):
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def token_hit(tok, words):
    """Word match: exact, or prefix for tokens of 3+ chars.

    Short numeric tokens ("5", "13") must match a whole word — otherwise
    "Tampines Ave 5" matches block 803 because its postal starts with 520...
    """
    if tok in words:
        return True
    return len(tok) >= 3 and any(w.startswith(tok) for w in words)


FLAT_ORDER = ["1 ROOM", "2 ROOM", "3 ROOM", "4 ROOM", "5 ROOM", "EXECUTIVE",
              "MULTI-GENERATION", "MULTI GENERATION"]


def flat_rank(t):
    try:
        return FLAT_ORDER.index(t)
    except ValueError:
        return len(FLAT_ORDER)


def _sorted_median(sorted_vals):
    n = len(sorted_vals)
    if n == 0:
        return None
    mid = n // 2
    if n % 2:
        return round(sorted_vals[mid], 2)
    return round((sorted_vals[mid - 1] + sorted_vals[mid]) / 2, 2)


def _sorted_percentile(sorted_vals, p):
    n = len(sorted_vals)
    if n == 0:
        return None
    if n == 1:
        return round(sorted_vals[0], 2)
    k = (n - 1) * p
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return round(sorted_vals[f], 2)
    return round(sorted_vals[f] * (c - k) + sorted_vals[c] * (k - f), 2)


# ---------------------------------------------------------------- suggest
def suggest(q, limit=15):
    q = (q or "").strip().upper()
    if not q:
        return []
    digits = _NON_DIGIT_RE.sub("", q)
    has_alpha = any("A" <= ch <= "Z" for ch in q)
    tokens = [t for t in _WS_RE.split(q) if t]
    first_tok = tokens[0]
    scored = []
    if len(digits) == 6 and not has_alpha and q == digits:
        hits = _postal_index.get(digits)
        if hits:
            top = heapq.nsmallest(limit, hits, key=lambda b: -b["n_tx"])
            return [{
                "key": b["addr_key"],
                "label": b["label"],
                "block": b["block"],
                "street": b["street"],
                "town": b["town"] or "",
                "postal": b["postal"],
                "lease_year": b["lease_year"],
                "n_tx": b["n_tx"],
            } for b in top]
    for b in _blocks:
        s = None
        postal = b["postal"]
        if not has_alpha:
            if len(digits) == 6:
                if postal == digits:
                    s = 0
                elif postal.startswith(digits):
                    s = 2
            elif len(digits) >= 3:
                # partial postal (rare) — fall through to token match too
                if postal.startswith(digits):
                    s = 2
        if s is None:
            if all(token_hit(t, b["words"]) for t in tokens):
                if b["label_upper"].startswith(q):
                    s = 3
                elif b["block"] == first_tok:
                    s = 4
                elif first_tok in b["street_norm_words"] or b["street_norm"].startswith(first_tok):
                    s = 5
                else:
                    s = 6
        if s is not None:
            scored.append((s, -b["n_tx"], b))
    top = heapq.nsmallest(limit, scored, key=lambda x: (x[0], x[1]))
    out = []
    for _, _, b in top:
        out.append({
            "key": b["addr_key"],
            "label": b["label"],
            "block": b["block"],
            "street": b["street"],
            "town": b["town"] or "",
            "postal": b["postal"],
            "lease_year": b["lease_year"],
            "n_tx": b["n_tx"],
        })
    return out


# ---------------------------------------------------------------- caches
@lru_cache(maxsize=512)
def _town_median_psf(town, c12):
    vals = [
        r[0]
        for r in db().execute(
            "SELECT psf FROM tx WHERE town = ? AND month >= ? LIMIT 40000",
            (town, c12),
        )
    ]
    return median(vals)


@lru_cache(maxsize=2048)
def _nearby_candidates(addr_key, lat, lon):
    cands = []
    lat_lo, lat_hi = lat - _BBOX_DEG, lat + _BBOX_DEG
    lon_lo, lon_hi = lon - _BBOX_DEG, lon + _BBOX_DEG
    for o in _blocks:
        olat = o["lat"]
        olon = o["lon"]
        if not olat or not olon or o["addr_key"] == addr_key:
            continue
        if olat < lat_lo or olat > lat_hi or olon < lon_lo or olon > lon_hi:
            continue
        d = haversine(lat, lon, olat, olon)
        if d <= 600:
            cands.append((d, o))
    cands.sort(key=lambda x: x[0])
    return tuple(cands[:40])


def _series_from_buckets(buckets):
    out = []
    for q in sorted(buckets):
        rs = buckets[q]
        out.append({
            "q": q,
            "n": len(rs),
            "price": median([r["price"] for r in rs]),
            "psf": median([r["psf"] for r in rs]),
            "area": median([r["area"] for r in rs]),
        })
    return out


# ---------------------------------------------------------------- block page
def block_payload(key):
    key = unquote(key or "").strip()
    con = db()
    b = con.execute(
        "SELECT * FROM blocks WHERE addr_key = ?", (key,)
    ).fetchone()
    if b is None:
        # tolerate "BLOCK|STREET" typed by hand, or block + street args
        parts = key.split("|")
        if len(parts) == 2:
            blk, st = parts[0].strip().upper(), parts[1].strip().upper()
            for candidate in (st, norm_street(st)):
                b = con.execute(
                    "SELECT * FROM blocks WHERE block = ? AND street = ?",
                    (blk, candidate),
                ).fetchone()
                if b is not None:
                    break
    if b is None:
        return None

    rows = con.execute(
        "SELECT month, flat_type, storey_range, storey_lo, storey_hi, area, model,"
        " lease_year, remaining, price, psf FROM tx WHERE addr_key = ?"
        " ORDER BY month DESC, price DESC",
        (b["addr_key"],),
    ).fetchall()
    if not rows:
        return None

    last_month = rows[0]["month"]
    c12 = month_add(last_month, -11)
    c24 = month_add(last_month, -23)

    # Single pass over rows to partition by window, quarter, year, and flat type
    recent = []
    prior = []
    all_buckets = {}
    yearly = {}
    by_type_rows = {}
    by_type_rec = {}
    by_type_prev = {}
    by_type_buckets = {}

    for r in rows:
        m = r["month"]
        ft = r["flat_type"]
        q = quarter(m)
        all_buckets.setdefault(q, []).append(r)
        yearly.setdefault(m[:4], []).append(r)
        by_type_rows.setdefault(ft, []).append(r)
        by_type_buckets.setdefault(ft, {}).setdefault(q, []).append(r)
        if m >= c12:
            recent.append(r)
            by_type_rec.setdefault(ft, []).append(r)
        elif m >= c24:
            prior.append(r)
            by_type_prev.setdefault(ft, []).append(r)

    types = sorted(by_type_rows, key=flat_rank)

    by_type = {}
    type_stats = []
    for t in types:
        sub = by_type_rows[t]
        if len(sub) >= 3:
            by_type[t] = _series_from_buckets(by_type_buckets[t])
        rec = by_type_rec.get(t, [])
        prev = by_type_prev.get(t, [])
        sample = rec or sub
        sample_prices = sorted(r["price"] for r in sample if r["price"] is not None)
        med_price = _sorted_median(sample_prices)
        med_psf = median([r["psf"] for r in sample])
        prev_prices = [r["price"] for r in prev]
        prev_psf = [r["psf"] for r in prev]
        type_stats.append({
            "flat_type": t,
            "n": len(sub),
            "n_12m": len(rec),
            "median_area": median([r["area"] for r in sample]),
            "median_storey": median([r["storey_lo"] for r in sample]),
            "median_price": med_price,
            "median_psf": med_psf,
            "yoy_price": pct(med_price, median(prev_prices)),
            "yoy_psf": pct(med_psf, median(prev_psf)),
            "p25_price": _sorted_percentile(sample_prices, 0.25),
            "p75_price": _sorted_percentile(sample_prices, 0.75),
        })

    year_series = [{
        "year": y,
        "n": len(rs),
        "price": median([r["price"] for r in rs]),
        "psf": median([r["psf"] for r in rs]),
    } for y, rs in sorted(yearly.items())]

    med_price_12m = median([r["price"] for r in recent])
    if med_price_12m is None:
        med_price_12m = median([r["price"] for r in rows])
    med_psf_12m = median([r["psf"] for r in recent])
    if med_psf_12m is None:
        med_psf_12m = median([r["psf"] for r in rows])

    overall = {
        "latest_month": last_month,
        "n_total": len(rows),
        "n_12m": len(recent),
        "median_price_12m": med_price_12m,
        "median_psf_12m": med_psf_12m,
        "median_price_prev": median([r["price"] for r in prior]),
        "median_psf_prev": median([r["psf"] for r in prior]),
    }
    overall["yoy_price"] = pct(overall["median_price_12m"], overall["median_price_prev"])
    overall["yoy_psf"] = pct(overall["median_psf_12m"], overall["median_psf_prev"])
    overall["last_price"] = rows[0]["price"]
    overall["last_tx"] = {
        "month": rows[0]["month"],
        "flat_type": rows[0]["flat_type"],
        "storey_range": rows[0]["storey_range"],
        "area": rows[0]["area"],
        "price": rows[0]["price"],
        "psf": rows[0]["psf"],
    }

    # town context: median psf last 12 months for the whole town (cached per town + window)
    town_med = _town_median_psf(b["town"], c12)

    # nearby blocks — compare like with like: same flat type where possible
    nearby = []
    dominant = None
    ref_psf = None
    if b["lat"] and b["lon"]:
        c18 = month_add(last_month, -17)
        # this block's dominant flat type (last 12 months, else all-time)
        counts = {}
        for r in recent or rows:
            ft = r["flat_type"]
            counts[ft] = counts.get(ft, 0) + 1
        dominant = max(counts, key=counts.get) if counts else None
        if dominant:
            dom_rec = by_type_rec.get(dominant)
            if dom_rec:
                ref_psf = median([r["psf"] for r in dom_rec])
        if ref_psf is None:
            ref_psf = overall["median_psf_12m"]

        cands = _nearby_candidates(b["addr_key"], b["lat"], b["lon"])
        keys = [o["addr_key"] for _, o in cands]
        if keys:
            qs = ",".join("?" * len(keys))
            agg = {}
            for r in con.execute(
                f"SELECT addr_key, price, psf, month, flat_type FROM tx"
                f" WHERE addr_key IN ({qs}) AND month >= ?", (*keys, c18)
            ):
                agg.setdefault(r["addr_key"], []).append(r)
            for d, o in cands:
                rs = agg.get(o["addr_key"])
                if not rs or len(rs) < 3:
                    continue
                same = [r for r in rs if r["flat_type"] == dominant]
                use = same if len(same) >= 3 else rs
                psf_med = median([r["psf"] for r in use])
                nearby.append({
                    "key": o["addr_key"],
                    "block": o["block"],
                    "street": o["street"],
                    "postal": o["postal"],
                    "dist_m": int(round(d)),
                    "n": len(use),
                    "flat_type": dominant if len(same) >= 3 else "mixed",
                    "match": len(same) >= 3,
                    "median_price": median([r["price"] for r in use]),
                    "median_psf": psf_med,
                    "vs_this": pct(psf_med, ref_psf),
                    "lease_year": o["lease_year"],
                })
    nearby.sort(key=lambda x: x["dist_m"])  # nearest first

    tx_rows = [{
        "month": r["month"],
        "flat_type": r["flat_type"],
        "storey_range": r["storey_range"],
        "storey_lo": r["storey_lo"],
        "area": r["area"],
        "model": r["model"],
        "lease_year": r["lease_year"],
        "remaining": r["remaining"],
        "price": r["price"],
        "psf": r["psf"],
    } for r in rows[:600]]

    remaining_now = None
    if b["lease_year"]:
        remaining_now = round(max(0.0, 99 - (int(last_month[:4]) - int(b["lease_year"]))), 1)

    return {
        "key": b["addr_key"],
        "block": b["block"],
        "street": b["street"],
        "town": b["town"],
        "postal": b["postal"],
        "lat": b["lat"],
        "lon": b["lon"],
        "lease_year": b["lease_year"],
        "remaining_lease": remaining_now,
        "first_month": b["first_month"],
        "last_month": b["last_month"],
        "overall": overall,
        "town_median_psf": town_med,
        "types": types,
        "type_stats": type_stats,
        "series": {"by_type": by_type, "yearly": year_series, "all": _series_from_buckets(all_buckets)},
        "transactions": tx_rows,
        "tx_truncated": len(rows) > 600,
        "nearby": nearby,
        "nearby_ref": {
            "flat_type": dominant if b["lat"] else None,
            "median_psf": ref_psf if b["lat"] else None,
        },
    }


def percentile(vals, p):
    return _sorted_percentile(sorted(v for v in vals if v is not None), p)


# ---------------------------------------------------------------- tiles
TILE_DIR = os.path.join(HERE, "data", "tiles")
TILE_HOST = "tile.openstreetmap.de"
TILE_UA = "sgpfyi-homelab/1.0 (personal HDB price explorer; cached proxy)"
TILE_NEG_TTL = 60.0  # seconds to cache upstream tile failures

_tile_locks_guard = threading.Lock()
_tile_locks = {}
_tile_neg_cache = {}


def _fetch_tile_upstream(z, x, y):
    # NOTE: tile.openstreetmap.org serves a blank "access blocked" PNG to
    # datacenter IPs; the German OSM style server works and is still OSM data.
    # Reuse one HTTPSConnection per worker thread across tile bursts.
    req_path = f"/{z}/{x}/{y}.png"
    headers = {"User-Agent": TILE_UA}
    for attempt in range(2):
        conn = getattr(_local, "tile_conn", None)
        try:
            if conn is None:
                conn = http.client.HTTPSConnection(TILE_HOST, timeout=15)
                _local.tile_conn = conn
            conn.request("GET", req_path, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            if resp.status == 200 and data:
                return data
            return None
        except (http.client.HTTPException, OSError):
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
                _local.tile_conn = None
            if attempt == 1:
                return None
    return None


def get_tile(z, x, y):
    """Raster tile proxy with on-disk cache (polite to openstreetmap.org)."""
    if not (0 <= z <= 19 and 0 <= x < 2 ** z and 0 <= y < 2 ** z):
        return None
    path = os.path.join(TILE_DIR, str(z), str(x), f"{y}.png")
    if os.path.exists(path):
        return path

    key = (z, x, y)
    now = time.monotonic()
    with _tile_locks_guard:
        exp = _tile_neg_cache.get(key)
        if exp is not None:
            if exp > now:
                return None
            del _tile_neg_cache[key]
        lock = _tile_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _tile_locks[key] = lock

    try:
        with lock:
            if os.path.exists(path):
                return path
            data = _fetch_tile_upstream(z, x, y)
            if not data:
                with _tile_locks_guard:
                    _tile_neg_cache[key] = time.monotonic() + TILE_NEG_TTL
                return None
            tile_dir = os.path.dirname(path)
            os.makedirs(tile_dir, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=tile_dir, prefix=f"{y}.", suffix=".part")
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(data)
                os.replace(tmp, path)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            return path
    finally:
        with _tile_locks_guard:
            if _tile_locks.get(key) is lock and not lock.locked():
                del _tile_locks[key]


# ---------------------------------------------------------------- static cache
_CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".json": "application/json",
    ".webmanifest": "application/manifest+json",
}
_COMPRESSIBLE_PREFIXES = ("text/", "application/javascript", "application/json",
                          "image/svg+xml", "application/manifest+json")
_VERSIONED_ASSETS = ("app.js", "style.css", "chart.umd.js")
_static_cache = {}
_static_lock = threading.Lock()


def _is_compressible(ctype):
    return ctype.startswith(_COMPRESSIBLE_PREFIXES)


def _get_static_asset(full):
    st = os.stat(full)
    mtime_ns = st.st_mtime_ns
    entry = _static_cache.get(full)
    if entry and entry[0] == mtime_ns:
        return entry[1]
    ctype = _CONTENT_TYPES.get(os.path.splitext(full)[1], "application/octet-stream")
    with open(full, "rb") as f:
        raw = f.read()
    gz = gzip.compress(raw, 6) if _is_compressible(ctype) and len(raw) > 900 else None
    etag = f'"{hashlib.sha1(raw).hexdigest()[:12]}"'
    data = (raw, gz, ctype, etag)
    with _static_lock:
        _static_cache[full] = (mtime_ns, data)
    return data


def _get_index_html(full):
    mtimes = []
    for f in _VERSIONED_ASSETS:
        fp = os.path.join(STATIC, f)
        if os.path.exists(fp):
            mtimes.append(str(os.stat(fp).st_mtime_ns))
    html_mtime = os.stat(full).st_mtime_ns
    cache_key = (html_mtime, tuple(mtimes))
    entry = _static_cache.get(full)
    if entry and entry[0] == cache_key:
        return entry[1]
    ver = hashlib.sha1("".join(mtimes).encode()).hexdigest()[:8]
    with open(full, "rb") as fh:
        raw = fh.read().replace(b"{{v}}", ver.encode())
    gz = gzip.compress(raw, 6) if len(raw) > 900 else None
    etag = f'"{hashlib.sha1(raw).hexdigest()[:12]}"'
    data = (raw, gz, "text/html; charset=utf-8", etag)
    with _static_lock:
        _static_cache[full] = (cache_key, data)
    return data


# ---------------------------------------------------------------- http
class Handler(BaseHTTPRequestHandler):
    server_version = "sgpfyi/1.1"
    protocol_version = "HTTP/1.1"
    timeout = 30  # close idle keep-alive sockets (above 15s tile fetch timeout)

    def log_message(self, fmt, *args):  # quieter logs
        if "/api/" in (self.path or ""):
            return
        super().log_message(fmt, *args)

    def _send(self, code, body, ctype="application/json; charset=utf-8", cache=None,
              gz_body=None, etag=None):
        if isinstance(body, str):
            body = body.encode()
        if etag and self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            if cache:
                self.send_header("Cache-Control", cache)
            self.send_header("ETag", etag)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        hdrs = [("Content-Type", ctype),
                ("X-Content-Type-Options", "nosniff")]
        if cache:
            hdrs.append(("Cache-Control", cache))
        if etag:
            hdrs.append(("ETag", etag))
        if _is_compressible(ctype) and len(body) > 900:
            hdrs.append(("Vary", "Accept-Encoding"))
            ae = self.headers.get("Accept-Encoding", "")
            if "gzip" in ae:
                body = gz_body if gz_body is not None else gzip.compress(body, 3)
                hdrs.append(("Content-Encoding", "gzip"))
        hdrs.append(("Content-Length", str(len(body))))
        self.send_response(code)
        for k, v in hdrs:
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, separators=(",", ":")), cache="no-store")

    def do_GET(self):
        u = urlparse(self.path)
        path = u.path
        qs = parse_qs(u.query)
        try:
            if path == "/api/meta":
                return self._json(_meta)
            if path == "/api/suggest":
                return self._json({"results": suggest((qs.get("q") or [""])[0])})
            if path == "/api/block":
                key = (qs.get("key") or [""])[0]
                payload = block_payload(key)
                if payload is None:
                    return self._json({"error": "block not found"}, 404)
                return self._json(payload)
            if path.startswith("/api/tile/"):
                parts = path.strip("/").split("/")
                if len(parts) != 5:
                    return self._send(404, "bad tile", "text/plain")
                z, x, y = (int(v.split(".")[0]) for v in parts[2:5])
                tile = get_tile(z, x, y)
                if not tile:
                    return self._send(404, "no tile", "text/plain")
                with open(tile, "rb") as f:
                    return self._send(200, f.read(), "image/png",
                                      "public, max-age=604800, immutable")
            if path == "/api/health":
                return self._json({"ok": True, "blocks": len(_blocks)})
            return self._static(path, has_version=bool(qs.get("v")))
        except Exception as e:  # noqa: BLE001
            self._json({"error": str(e)}, 500)

    def _static(self, path, has_version=False):
        if path in ("", "/"):
            path = "/index.html"
        rel = path.lstrip("/")
        if rel.startswith("static/"):
            rel = rel[len("static/"):]
        full = os.path.normpath(os.path.join(STATIC, rel))
        if not full.startswith(STATIC + os.sep) or not os.path.isfile(full):
            return self._send(404, "not found", "text/plain; charset=utf-8")
        if full.endswith(".html"):
            raw, gz, ctype, etag = _get_index_html(full)
            return self._send(200, raw, ctype, "no-cache", gz_body=gz, etag=etag)
        raw, gz, ctype, etag = _get_static_asset(full)
        if ctype.startswith(("application/javascript", "text/css")):
            cache = "public, max-age=31536000, immutable" if has_version else "public, max-age=300"
        else:
            cache = "no-cache"
        return self._send(200, raw, ctype, cache, gz_body=gz, etag=etag)


def main():
    load_index()
    print(f"sgp.fyi serving {_meta['transactions']:,} transactions / "
          f"{_meta['blocks']:,} blocks on {HOST}:{PORT}", flush=True)
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    srv.daemon_threads = True
    srv.serve_forever()


if __name__ == "__main__":
    main()
