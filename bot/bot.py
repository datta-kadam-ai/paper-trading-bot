"""Paper trading bot: trades a pretend balance against real daily closing prices.

Usage:
  python bot/bot.py            # live paper trading: process any new trading days
  python bot/bot.py --backtest # replay the strategy over the past year
  python bot/bot.py --reset    # start the live account over at starting_cash

No real money and no brokerage account are involved. Prices come from
Yahoo Finance's public chart endpoint (daily bars, ~free, unofficial).
"""
import json
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "bot" / "config.json"
DATA = ROOT / "docs" / "data"
STATE = DATA / "state.json"
BACKTEST = DATA / "backtest.json"


# ---------- market data ----------

def fetch(symbol, rng="1y"):
    """Return [(YYYY-MM-DD, close)] for completed trading days only."""
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
           f"?range={rng}&interval=1d")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                res = json.load(r)["chart"]["result"][0]
            break
        except Exception as e:  # network hiccup: retry, then give up on this symbol
            if attempt == 2:
                print(f"  ! {symbol}: {e}")
                return []
            time.sleep(2 * (attempt + 1))
    meta = res["meta"]
    tz_off = meta.get("gmtoffset", 0)
    closes = res["indicators"]["quote"][0]["close"]
    bars = []
    for ts, c in zip(res.get("timestamp", []), closes):
        if c is None:
            continue
        day = datetime.fromtimestamp(ts + tz_off, timezone.utc).strftime("%Y-%m-%d")
        bars.append((day, round(c, 4)))
    # Drop today's bar while the market is still open: it isn't a close yet.
    reg = meta.get("currentTradingPeriod", {}).get("regular", {})
    if bars and reg and time.time() < reg.get("end", 0):
        today = datetime.fromtimestamp(reg["start"] + tz_off, timezone.utc).strftime("%Y-%m-%d")
        if bars[-1][0] == today:
            bars.pop()
    return bars


# ---------- strategy ----------

def sma(xs, n):
    return sum(xs[-n:]) / n


def analyze(closes):
    """Trend-following signal from a list of closes (oldest first)."""
    if len(closes) < 50:
        return None
    px, s20, s50 = closes[-1], sma(closes, 20), sma(closes, 50)
    mom = (px / closes[-21] - 1) * 100
    if px > s50 and s20 > s50 and mom > 0:
        signal = "buy"
    elif px < s50 or s20 < s50:
        signal = "sell"
    else:
        signal = "hold"
    return {"price": px, "sma20": round(s20, 4), "sma50": round(s50, 4),
            "momentum": round(mom, 2), "signal": signal}


def new_account(cfg):
    return {"cash": cfg["starting_cash"], "positions": {}, "trades": [],
            "history": [], "last_date": None, "started": None,
            "bench_symbol": cfg.get("benchmark", cfg["watchlist"][0]), "bench_start": None}


def step(acct, day, series, cfg):
    """Run one trading day. series: {symbol: [closes up to and including day]}."""
    slip = cfg["slippage_pct"] / 100
    fee = cfg["commission_per_trade"]
    stop = cfg["stop_loss_pct"] / 100
    sigs = {s: analyze(c) for s, c in series.items() if s in cfg["watchlist"]}

    # 1) exits
    for sym, pos in list(acct["positions"].items()):
        a = sigs.get(sym)
        if not a:
            continue
        pos["peak"] = max(pos["peak"], a["price"])
        pos["last"] = a["price"]
        reason = None
        if a["price"] <= pos["peak"] * (1 - stop):
            reason = f"stop loss: {cfg['stop_loss_pct']:.0f}% below its high"
        elif a["signal"] == "sell":
            reason = "uptrend broke (price or 20-day avg fell under 50-day avg)"
        if reason:
            px = a["price"] * (1 - slip)
            proceeds = pos["qty"] * px - fee
            acct["cash"] += proceeds
            pnl = proceeds - pos["cost"]
            acct["trades"].append({"date": day, "side": "sell", "symbol": sym,
                                   "qty": pos["qty"], "price": round(px, 4),
                                   "pnl": round(pnl, 2), "reason": reason})
            del acct["positions"][sym]

    # 2) entries: strongest uptrends first
    slots = cfg["max_positions"] - len(acct["positions"])
    cool = cfg.get("cooldown_days", 10)
    recent = {t["symbol"] for t in acct["trades"][-20:] if t["side"] == "sell"
              and (datetime.fromisoformat(day) - datetime.fromisoformat(t["date"])).days < cool}
    picks = sorted((s for s, a in sigs.items()
                    if a and a["signal"] == "buy" and s not in acct["positions"]
                    and s not in recent),
                   key=lambda s: -sigs[s]["momentum"])
    for sym in picks:
        if slots <= 0:
            break
        budget = acct["cash"] / slots - fee
        px = sigs[sym]["price"] * (1 + slip)
        qty = budget / px
        qty = int(qty * 10000) / 10000 if cfg["fractional_shares"] else int(qty)
        if qty <= 0:
            continue  # can't afford a share: try the next one
        cost = qty * px + fee
        acct["cash"] -= cost
        acct["positions"][sym] = {"qty": qty, "avg": round(px, 4), "cost": round(cost, 4),
                                  "peak": sigs[sym]["price"], "last": sigs[sym]["price"],
                                  "since": day}
        acct["trades"].append({"date": day, "side": "buy", "symbol": sym, "qty": qty,
                               "price": round(px, 4), "pnl": None,
                               "reason": f"strongest uptrend: +{sigs[sym]['momentum']:.1f}% in 20 days"})
        slots -= 1

    # 3) mark to market
    # A stock with no bar today (its exchange was closed) keeps its last price.
    value = acct["cash"] + sum(p["qty"] * (sigs[s]["price"] if sigs.get(s) else p.get("last", p["avg"]))
                               for s, p in acct["positions"].items())
    b = series.get(acct["bench_symbol"])
    if b and acct["bench_start"] is None:
        acct["bench_start"] = b[-1]
    bench = cfg["starting_cash"] * b[-1] / acct["bench_start"] if b and acct["bench_start"] else None
    acct["history"].append({"date": day, "equity": round(value, 4),
                            "bench": round(bench, 4) if bench else None})
    acct["last_date"] = day
    acct["started"] = acct["started"] or day
    return sigs


def load_prices(cfg, rng):
    data = {}
    bench = cfg.get("benchmark")
    for s in cfg["watchlist"] + ([bench] if bench and bench not in cfg["watchlist"] else []):
        bars = fetch(s, rng)
        if bars:
            data[s] = bars
        print(f"  {s}: {len(bars)} days")
    return data


def run(acct, prices, cfg, days):
    sigs = {}
    for day in days:
        series = {s: [c for d, c in bars if d <= day] for s, bars in prices.items()}
        series = {s: c for s, c in series.items() if any(d == day for d, _ in prices[s])}
        sigs = step(acct, day, series, cfg)
    return sigs


def summary(acct, sigs, cfg):
    acct["updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    acct["config"] = cfg
    acct["signals"] = {s: a for s, a in sigs.items() if a}
    return acct


def save(path, obj):
    DATA.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=1))


def main():
    cfg = json.loads(CONFIG.read_text())
    args = sys.argv[1:]

    if "--backtest" in args:
        print("Backtest: fetching 2 years of prices")
        prices = load_prices(cfg, "2y")
        all_days = sorted({d for bars in prices.values() for d, _ in bars})
        days = all_days[-252:]  # last ~12 months, after 50+ days of warm-up
        acct = new_account(cfg)
        sigs = run(acct, prices, cfg, days)
        save(BACKTEST, summary(acct, sigs, cfg))
        eq = acct["history"][-1]["equity"]
        print(f"Backtest {days[0]} → {days[-1]}: ${cfg['starting_cash']:.2f} → ${eq:.2f}, "
              f"{len(acct['trades'])} trades")
        return

    acct = new_account(cfg) if ("--reset" in args or not STATE.exists()) \
        else json.loads(STATE.read_text())
    print("Live paper trading: fetching prices")
    prices = load_prices(cfg, "1y")
    all_days = sorted({d for bars in prices.values() for d, _ in bars})
    if acct["last_date"] is None:
        days = all_days[-1:]  # brand new account: start trading at the latest close
    else:
        days = [d for d in all_days if d > acct["last_date"]]
    if not days:
        print("No new trading days since", acct["last_date"])
        sigs = {s: analyze([c for _, c in b]) for s, b in prices.items() if s in cfg["watchlist"]}
    else:
        sigs = run(acct, prices, cfg, days)
        print(f"Processed {len(days)} day(s) through {days[-1]}; "
              f"equity ${acct['history'][-1]['equity']:.2f}")
    save(STATE, summary(acct, sigs, cfg))


if __name__ == "__main__":
    main()
