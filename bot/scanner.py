"""Whole-market trend scanner and paper trading simulator (longs and shorts).

Each morning, using the previous day's closes for every US-listed stock:
  1. Settle yesterday's orders and open positions against yesterday's bars:
     fills, stop losses, trailing stops, profit targets, time limits.
  2. Scan: keep liquid stocks priced >= min_price, then find
       long setups:  new 20-day closing high, price > 20-day avg > 50-day avg,
                     50-day avg rising
       short setups: the mirror image (new 20-day low in a downtrend)
     ranked by 20-day move divided by volatility (ATR %).
  3. Plan today's orders: a limit price near the last close, a stop loss and
     a profit target in ATRs (average daily range), and a size that loses
     risk_per_trade_pct of the account if the stop is hit.

Daily bars can't show the order of moves within a day, so when a bar touches
both the stop and the target the simulation assumes the stop came first.
"""
from datetime import date

import numpy as np


# ---------- indicators (vectorised over [day, ticker]) ----------

def _shift(x, n):
    out = np.full_like(x, np.nan)
    out[n:] = x[:-n]
    return out


def _rolling_mean(x, n):
    ok = ~np.isnan(x)
    cs = np.vstack([np.zeros((1, x.shape[1])), np.cumsum(np.where(ok, x, 0.0), axis=0)])
    cnt = np.vstack([np.zeros((1, x.shape[1])), np.cumsum(ok, axis=0)])
    out = np.full_like(x, np.nan)
    full = (cnt[n:] - cnt[:-n]) == n
    out[n - 1:] = np.where(full, (cs[n:] - cs[:-n]) / n, np.nan)
    return out


def _rolling_prior(x, n, fn):
    """fn (max/min) of the n values before each day, NaN if any is missing."""
    out = np.full_like(x, np.nan)
    if x.shape[0] > n:
        w = np.lib.stride_tricks.sliding_window_view(x, n, axis=0)  # [day-n+1, ticker, n]
        out[n:] = fn(w, axis=-1)[:-1]
    return out


def indicators(m, cfg):
    c, h, l, v = m.c, m.h, m.l, m.v
    with np.errstate(invalid="ignore", divide="ignore"):
        pc = _shift(c, 1)
        tr = np.maximum(h - l, np.maximum(np.abs(h - pc), np.abs(l - pc)))
        ind = {
            "sma20": _rolling_mean(c, 20),
            "sma50": _rolling_mean(c, 50),
            "atr": _rolling_mean(tr, 14),
            "adv": _rolling_mean(c * v, 20),
            "hi20": _rolling_prior(c, 20, np.max),
            "lo20": _rolling_prior(c, 20, np.min),
            "ret20": c / _shift(c, 20) - 1,
        }
        ind["sma50_prev"] = _shift(ind["sma50"], 5)
        ind["atrp"] = ind["atr"] / c
        base = ((c >= cfg["min_price"]) & (ind["adv"] >= cfg["min_dollar_volume"])
                & (ind["atrp"] >= cfg["min_atr_pct"] / 100) & (ind["atrp"] <= cfg["max_atr_pct"] / 100))
        ind["base"] = base
        ind["long"] = (base & (c > ind["sma20"]) & (ind["sma20"] > ind["sma50"])
                       & (ind["sma50"] > ind["sma50_prev"]) & (c > ind["hi20"]) & (ind["ret20"] > 0))
        ind["short"] = (base & (c < ind["sma20"]) & (ind["sma20"] < ind["sma50"])
                        & (ind["sma50"] < ind["sma50_prev"]) & (c < ind["lo20"]) & (ind["ret20"] < 0))
        ind["score"] = np.abs(ind["ret20"]) / ind["atrp"]

        # Earnings filter. The free data plan has no earnings calendar, so earnings days are
        # spotted from prices: a big opening gap on heavy volume. Companies report about every
        # 63 trading days, so a stock whose last report was recent shouldn't report again
        # while the bot holds it.
        if cfg.get("earnings_filter"):
            v_prior = _rolling_prior(v, 50, np.mean)
            event = (np.abs(m.o / pc - 1) >= cfg["earnings_gap_pct"] / 100) & (v >= cfg["earnings_volume_x"] * v_prior)
            rows = np.arange(len(c))[:, None]
            last = np.maximum.accumulate(np.where(event, rows, -10**6), axis=0)
            ind["since_report"] = rows - last
            ind["long"] &= ind["since_report"] <= cfg["earnings_window_days"]
            ind["short"] &= ind["since_report"] <= cfg["earnings_window_days"]

        # Market filter: while the benchmark (SPY) is below its 50-day average, buy at
        # down_market_size_pct of the normal size (0 = don't buy at all).
        if cfg.get("market_filter"):
            b = m.idx.get(cfg["benchmark"])
            if b is not None:
                up = c[:, b] > ind["sma50"][:, b]
                ind["market_up"] = up
                if not cfg.get("down_market_size_pct", 0):
                    ind["long"] &= up[:, None]
                ind["short"] &= ~up[:, None]
    return ind


# ---------- account ----------

def new_account(cfg):
    return {"cash": cfg["starting_cash"], "positions": {}, "orders": [], "last_orders": [],
            "trades": [], "history": [], "last_date": None, "started": None, "bench_start": None}


def _px(x):
    return round(float(x), 4)


def _qty(q, cfg):
    return int(q * 10000) / 10000 if cfg["fractional_shares"] else float(int(q))


def equity(acct, prices):
    """prices: {ticker: price}; positions without a price use their last price."""
    eq = acct["cash"]
    for t, p in acct["positions"].items():
        val = p["qty"] * prices.get(t, p["last"])
        eq += val if p["side"] == "long" else -val
    return eq


def _close(acct, t, pos, price, day, reason, cfg):
    slip, fee = cfg["slippage_pct"] / 100, cfg["commission_per_trade"]
    long = pos["side"] == "long"
    px = price * (1 - slip) if long else price * (1 + slip)
    if long:
        acct["cash"] += pos["qty"] * px - fee
        pnl = (px - pos["entry"]) * pos["qty"] - fee - pos["fee"]
    else:
        acct["cash"] -= pos["qty"] * px + fee
        pnl = (pos["entry"] - px) * pos["qty"] - fee - pos["fee"]
    acct["trades"].append({"date": day, "action": "sell" if long else "cover", "symbol": t,
                           "side": pos["side"], "qty": pos["qty"], "price": _px(px),
                           "entry": pos["entry"], "since": pos["since"], "pnl": round(pnl, 4),
                           "pnl_pct": round((px / pos["entry"] - 1) * (100 if long else -100), 2),
                           "reason": reason})
    del acct["positions"][t]


def settle(acct, m, ind, t, cfg):
    """Apply day t's bars to open positions, then to the orders planned for day t."""
    day = m.dates[t]
    o, h, l, c = m.o[t], m.h[t], m.l[t], m.c[t]

    for sym, p in list(acct["positions"].items()):
        j = m.idx.get(sym)
        if j is None or np.isnan(c[j]):
            continue  # no bar today (halted or delisted): hold at last price
        long = p["side"] == "long"
        stop_reason = "trailing stop" if p.get("trailed") else "stop loss"
        hit = None
        if long:
            if o[j] <= p["stop"]: hit = (o[j], stop_reason + " (opened below it)")
            elif l[j] <= p["stop"]: hit = (p["stop"], stop_reason)
            elif o[j] >= p["target"]: hit = (o[j], "profit target (opened above it)")
            elif h[j] >= p["target"]: hit = (p["target"], "profit target")
        else:
            if o[j] >= p["stop"]: hit = (o[j], stop_reason + " (opened above it)")
            elif h[j] >= p["stop"]: hit = (p["stop"], stop_reason)
            elif o[j] <= p["target"]: hit = (o[j], "profit target (opened below it)")
            elif l[j] <= p["target"]: hit = (p["target"], "profit target")
        if hit:
            _close(acct, sym, p, hit[0], day, hit[1], cfg)
            continue
        p["days"] += 1
        p["last"] = _px(c[j])
        if long:
            p["peak"] = max(p["peak"], float(c[j]))
            trail = p["peak"] - cfg["trail_atr"] * p["atr"]
            if trail > p["stop"]:
                p["stop"], p["trailed"] = _px(trail), True
        else:
            p["peak"] = min(p["peak"], float(c[j]))
            trail = p["peak"] + cfg["trail_atr"] * p["atr"]
            if trail < p["stop"]:
                p["stop"], p["trailed"] = _px(trail), True
        if p["days"] >= cfg["max_hold_days"]:
            _close(acct, sym, p, c[j], day, f"time limit: {cfg['max_hold_days']} days", cfg)

    slip, fee = cfg["slippage_pct"] / 100, cfg["commission_per_trade"]
    results = []
    for od in acct["orders"]:
        sym, long, lim = od["symbol"], od["side"] == "long", od["limit"]
        j = m.idx.get(sym)
        fill = None
        if j is not None and not np.isnan(c[j]):
            if long:
                fill = o[j] if o[j] <= lim else (lim if l[j] <= lim else None)
            else:
                fill = o[j] if o[j] >= lim else (lim if h[j] >= lim else None)
        if fill is None or sym in acct["positions"]:
            results.append({**od, "status": "not filled"})
            continue
        px = fill * (1 + slip) if long else fill * (1 - slip)
        a = od["atr"]
        pos = {"side": od["side"], "qty": od["qty"], "entry": _px(px), "fee": fee,
               "stop": _px(px - cfg["stop_atr"] * a if long else px + cfg["stop_atr"] * a),
               "target": _px(px + cfg["target_atr"] * a if long else px - cfg["target_atr"] * a),
               "atr": _px(a), "peak": float(c[j]), "since": day, "days": 0, "last": _px(c[j])}
        if long:
            acct["cash"] -= od["qty"] * px + fee
        else:
            acct["cash"] += od["qty"] * px - fee
        acct["positions"][sym] = pos
        acct["trades"].append({"date": day, "action": "buy" if long else "short", "symbol": sym,
                               "side": od["side"], "qty": od["qty"], "price": _px(px),
                               "pnl": None, "reason": od["reason"]})
        results.append({**od, "status": "filled", "fill": _px(px)})
        # Same day: if the bar also reached the stop, assume it was stopped out.
        if (long and l[j] <= pos["stop"]) or (not long and h[j] >= pos["stop"]):
            _close(acct, sym, pos, pos["stop"], day, "stop loss (same day)", cfg)
    acct["orders"] = []
    acct["last_orders"] = results


def mark(acct, m, t, cfg):
    day = m.dates[t]
    prices = {s: float(m.c[t, m.idx[s]]) for s in acct["positions"]
              if s in m.idx and not np.isnan(m.c[t, m.idx[s]])}
    eq = equity(acct, prices)
    b = m.idx.get(cfg["benchmark"])
    bc = m.c[t, b] if b is not None else np.nan
    if acct["bench_start"] is None and not np.isnan(bc):
        acct["bench_start"] = float(bc)
    bench = cfg["starting_cash"] * bc / acct["bench_start"] if acct["bench_start"] and not np.isnan(bc) else None
    acct["history"].append({"date": day, "equity": round(eq, 4),
                            "bench": round(float(bench), 4) if bench is not None else None})
    acct["last_date"] = day
    acct["started"] = acct["started"] or day
    return eq


def candidates(m, ind, t, cfg, limit=None):
    out = []
    for side in ("long", "short"):
        if not cfg["allow_" + side + "s"]:
            continue
        js = np.flatnonzero(ind[side][t])
        for j in js:
            out.append((float(ind["score"][t, j]), side, int(j)))
    out.sort(reverse=True)
    return out[:limit] if limit else out


def plan(acct, m, ind, t, cfg):
    """Orders for the next trading day, from signals at day t's close."""
    day = m.dates[t]
    prices = {s: float(m.c[t, m.idx[s]]) for s in acct["positions"]
              if s in m.idx and not np.isnan(m.c[t, m.idx[s]])}
    eq = equity(acct, prices)
    if eq <= 0:
        return
    gross = sum(p["qty"] * prices.get(s, p["last"]) for s, p in acct["positions"].items())
    room = eq - gross  # no leverage: longs + shorts can't exceed the account value
    slots = cfg["max_positions"] - len(acct["positions"])
    cool = cfg["cooldown_days"]
    recent = {x["symbol"] for x in acct["trades"][-60:] if x["pnl"] is not None
              and (date.fromisoformat(day) - date.fromisoformat(x["date"])).days < cool}
    size = 1.0
    if "market_up" in ind and not ind["market_up"][t]:
        size = cfg.get("down_market_size_pct", 0) / 100
        slots = min(slots, cfg.get("down_market_max_positions", cfg["max_positions"]) - len(acct["positions"]))
    orders = []
    for score, side, j in candidates(m, ind, t, cfg):
        if slots <= 0 or room <= 0.5:
            break
        sym = m.tickers[j]
        if sym in acct["positions"] or sym in recent or sym == cfg["benchmark"]:
            continue
        c, a = float(m.c[t, j]), float(ind["atr"][t, j])
        long = side == "long"
        lim = c + cfg["entry_limit_atr"] * a if long else c - cfg["entry_limit_atr"] * a
        qty = eq * cfg["risk_per_trade_pct"] / 100 / (cfg["stop_atr"] * a)
        qty = min(qty, eq * cfg["max_position_pct"] / 100 / lim) * (size if long else 1.0)
        qty = min(qty, room / lim)
        if not long and not cfg["fractional_shorts"]:
            qty = float(int(qty))
        qty = _qty(qty, cfg)
        if qty <= 0:
            continue
        r20 = float(ind["ret20"][t, j]) * 100
        orders.append({"symbol": sym, "side": side, "qty": qty, "limit": _px(lim), "close": _px(c),
                       "atr": _px(a), "made": day,
                       "stop": _px(lim - cfg["stop_atr"] * a if long else lim + cfg["stop_atr"] * a),
                       "target": _px(lim + cfg["target_atr"] * a if long else lim - cfg["target_atr"] * a),
                       "reason": (f"new 20-day {'high' if long else 'low'}, "
                                  f"{r20:+.1f}% in 20 days")})
        room -= qty * lim
        slots -= 1
    acct["orders"] = orders


def scan_summary(m, ind, t, cfg, top=12):
    def row(side, j):
        return {"symbol": m.tickers[j], "side": side, "price": _px(m.c[t, j]),
                "ret20": round(float(ind["ret20"][t, j]) * 100, 2),
                "atrp": round(float(ind["atrp"][t, j]) * 100, 2),
                "adv_m": round(float(ind["adv"][t, j]) / 1e6, 1),
                "score": round(float(ind["score"][t, j]), 2)}
    traded = int(np.count_nonzero(~np.isnan(m.c[t])))
    return {"date": m.dates[t], "stocks": traded,
            "liquid": int(np.count_nonzero(ind["base"][t])),
            "long_setups": int(np.count_nonzero(ind["long"][t])),
            "short_setups": int(np.count_nonzero(ind["short"][t])),
            "top": [row(s, j) for _, s, j in candidates(m, ind, t, cfg, top * 2)]}


def stats(acct, cfg):
    closed = [x for x in acct["trades"] if x["pnl"] is not None]
    wins = [x["pnl"] for x in closed if x["pnl"] > 0]
    losses = [x["pnl"] for x in closed if x["pnl"] <= 0]
    eqs = [h["equity"] for h in acct["history"]]
    peak, dd = -1e18, 0.0
    for e in eqs:
        peak = max(peak, e)
        dd = min(dd, e / peak - 1)
    last = acct["history"][-1] if acct["history"] else {"equity": cfg["starting_cash"], "bench": None}
    by_side = {s: round(float(sum(x["pnl"] for x in closed if x["side"] == s)), 2) for s in ("long", "short")}
    n_side = {s: sum(1 for x in closed if x["side"] == s) for s in ("long", "short")}
    return {"return_pct": round((last["equity"] / cfg["starting_cash"] - 1) * 100, 2),
            "bench_pct": round((last["bench"] / cfg["starting_cash"] - 1) * 100, 2) if last["bench"] else None,
            "trades": len(closed), "wins": len(wins),
            "avg_win": round(sum(wins) / len(wins), 4) if wins else None,
            "avg_loss": round(sum(losses) / len(losses), 4) if losses else None,
            "profit_factor": round(sum(wins) / -sum(losses), 2) if losses and sum(losses) < 0 else None,
            "max_drawdown_pct": round(dd * 100, 2), "pnl_by_side": by_side, "trades_by_side": n_side,
            "days": len(eqs)}
