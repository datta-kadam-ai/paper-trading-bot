"""Market data: every US-listed stock's daily bars from Massive (formerly Polygon.io).

The free plan allows 5 requests a minute and about 2 years of history. One
"grouped daily" request returns every stock's open/high/low/close/volume for
one day, so the bot keeps a local cache (cache/days/*.csv.gz) and only asks
for days it doesn't have yet.

Prices are stored unadjusted and split-adjusted when loaded, so a split
after a day was cached can't corrupt its history.

Needs the MASSIVE_API_KEY environment variable (a GitHub Actions secret).
"""
import csv
import gzip
import io
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / "cache"
DAYS = CACHE / "days"
UNIVERSE = CACHE / "universe.json"
SPLITS = CACHE / "splits.json"
CLOSED = CACHE / "closed_days.json"  # weekdays with no trading (holidays)

API = "https://api.massive.com"
STOCK_TYPES = ("CS", "ADRC")  # common stock, ADR common; no warrants, units, preferreds, funds
_last_call = [0.0]


class DataError(RuntimeError):
    pass


def _get(path_or_url, params=None, per_minute=5):
    key = os.environ.get("MASSIVE_API_KEY", "")
    if not key:
        raise DataError("MASSIVE_API_KEY is not set. Add it as a GitHub Actions secret.")
    url = path_or_url if path_or_url.startswith("http") else API + path_or_url
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    for attempt in range(6):
        wait = 60 / per_minute - (time.time() - _last_call[0])
        if wait > 0:
            time.sleep(wait)
        _last_call[0] = time.time()
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}",
                                                   "User-Agent": "paper-trading-bot"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429 or e.code >= 500:
                time.sleep(15 * (attempt + 1))
                continue
            body = e.read()[:300].decode("utf-8", "replace")
            raise DataError(f"HTTP {e.code} for {path_or_url}: {body}") from None
        except (urllib.error.URLError, TimeoutError) as e:
            print(f"  network error ({e}); retrying")
            time.sleep(10 * (attempt + 1))
    raise DataError(f"Gave up on {path_or_url}")


def _read_json(path, default):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def _write_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, separators=(",", ":"), sort_keys=True))


# ---------- universe: which tickers count as US-listed stocks ----------

def refresh_universe(max_age_days=7, benchmark="SPY"):
    u = _read_json(UNIVERSE, {})
    if u.get("updated") and (date.today() - date.fromisoformat(u["updated"])).days < max_age_days:
        return u
    tickers = {}
    for typ in STOCK_TYPES:
        res = _get("/v3/reference/tickers", {"market": "stocks", "type": typ,
                                             "active": "true", "limit": 1000})
        while True:
            for t in res.get("results", []):
                tickers[t["ticker"]] = [t.get("primary_exchange", ""), typ, t.get("name", "")[:60]]
            nxt = res.get("next_url")
            if not nxt:
                break
            res = _get(nxt)
    if len(tickers) < 1000:
        raise DataError(f"Universe looks incomplete ({len(tickers)} tickers); keeping the old one")
    tickers[benchmark] = tickers.get(benchmark, ["ARCX", "ETF", "Benchmark"])
    u = {"updated": date.today().isoformat(), "tickers": tickers}
    _write_json(UNIVERSE, u)
    print(f"Universe: {len(tickers)} US-listed stocks")
    return u


# ---------- daily bars ----------

def _day_file(d):
    return DAYS / f"{d}.csv.gz"


def cached_days():
    return sorted(p.name[:10] for p in DAYS.glob("*.csv.gz"))


def fetch_days(start, end=None, keep=None):
    """Download every weekday in [start, end] that isn't cached yet.
    keep: set of tickers to store (the universe), to keep the cache small."""
    end = date.fromisoformat(str(end)) if end else (datetime.now(timezone.utc) - timedelta(days=1)).date()  # free plan: end of day
    closed = set(_read_json(CLOSED, []))
    have = set(cached_days())
    d = date.fromisoformat(str(start))
    todo = []
    while d <= end:
        s = d.isoformat()
        if d.weekday() < 5 and s not in have and s not in closed:
            todo.append(s)
        d += timedelta(days=1)
    if todo:
        print(f"Fetching {len(todo)} day(s) of market data (~{len(todo) * 12 // 60 + 1} min at 5 requests/min)")
    DAYS.mkdir(parents=True, exist_ok=True)
    for i, s in enumerate(todo):
        res = _get(f"/v2/aggs/grouped/locale/us/market/stocks/{s}", {"adjusted": "false"})
        rows = res.get("results") or []
        if not rows:
            if s < date.today().isoformat():
                closed.add(s)
                _write_json(CLOSED, sorted(closed))
            continue
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["T", "o", "h", "l", "c", "v"])
        n = 0
        for r in rows:
            t = r.get("T")
            if keep is not None and t not in keep:
                continue
            if None in (r.get("o"), r.get("h"), r.get("l"), r.get("c")):
                continue
            w.writerow([t, r["o"], r["h"], r["l"], r["c"], int(r.get("v") or 0)])
            n += 1
        with gzip.open(_day_file(s), "wt", compresslevel=9) as f:
            f.write(buf.getvalue())
        if (i + 1) % 20 == 0 or i + 1 == len(todo):
            print(f"  {i + 1}/{len(todo)} days ({s}: {n} stocks)")


def refresh_splits(start):
    """Stock splits since start, so older prices can be adjusted."""
    out = []
    res = _get("/v3/reference/splits", {"execution_date.gte": str(start), "limit": 1000})
    while True:
        for s in res.get("results", []):
            if s.get("split_from") and s.get("split_to"):
                out.append([s["ticker"], s["execution_date"], s["split_from"], s["split_to"]])
        nxt = res.get("next_url")
        if not nxt:
            break
        res = _get(nxt)
    _write_json(SPLITS, sorted(out))
    return out


# ---------- loading into arrays ----------

class Market:
    """Daily bars as [day, ticker] float arrays (NaN where a stock didn't trade)."""

    def __init__(self, dates, tickers, o, h, l, c, v):
        self.dates, self.tickers = dates, tickers
        self.idx = {t: i for i, t in enumerate(tickers)}
        self.o, self.h, self.l, self.c, self.v = o, h, l, c, v


def load(last_n_days=None, universe=None):
    days = cached_days()
    if last_n_days:
        days = days[-last_n_days:]
    if not days:
        raise DataError("No market data cached yet")
    names = set(universe) if universe else None
    rows = []
    seen = {}
    for di, d in enumerate(days):
        with gzip.open(_day_file(d), "rt") as f:
            r = csv.reader(f)
            next(r)
            for t, o, h, l, c, v in r:
                if names is not None and t not in names:
                    continue
                ti = seen.setdefault(t, len(seen))
                rows.append((di, ti, float(o), float(h), float(l), float(c), float(v)))
    tickers = sorted(seen, key=seen.get)
    shape = (len(days), len(tickers))
    arr = np.array(rows, dtype=np.float64)
    di, ti = arr[:, 0].astype(int), arr[:, 1].astype(int)
    fields = []
    for k in range(2, 7):
        m = np.full(shape, np.nan)
        m[di, ti] = arr[:, k]
        fields.append(m)
    o, h, l, c, v = fields
    # Split-adjust: before a split, divide prices by the ratio and multiply volume.
    idx = {t: i for i, t in enumerate(tickers)}
    for t, ex, frm, to in _read_json(SPLITS, []):
        if t not in idx or ex <= days[0] or ex > days[-1]:
            continue
        cut = next((i for i, d in enumerate(days) if d >= ex), None)
        if cut is None:
            continue
        r = to / frm
        j = idx[t]
        for m in (o, h, l, c):
            m[:cut, j] /= r
        v[:cut, j] *= r
    return Market(days, tickers, o, h, l, c, v)
