"""Paper trading bot: scans every US-listed stock each morning, trades long and short.

  python bot/run.py             # morning run: settle yesterday, plan today's orders
  python bot/run.py --backtest  # replay the strategy over all cached history
  python bot/run.py --backfill  # download ~2 years of history (about 1h45 on the free plan)
  python bot/run.py --reset     # start the live paper account over

No real money and no brokerage account are involved.
"""
import json
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import data
import notify
import scanner

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "bot" / "config.json"
OUT = ROOT / "docs" / "data"
STATE = OUT / "state.json"
BACKTEST = OUT / "backtest.json"
WARMUP = 60  # trading days of history the indicators need


def save(path, obj):
    OUT.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=1))


def publish(acct, m, ind, t, cfg, kind):
    acct["updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    acct["data_through"] = m.dates[t]
    acct["kind"] = kind
    acct["config"] = cfg
    acct["stats"] = scanner.stats(acct, cfg)
    acct["scan"] = scanner.scan_summary(m, ind, t, cfg)
    acct["trades"] = acct["trades"][-400:]
    return acct


def update_data(cfg, start):
    u = data.refresh_universe(benchmark=cfg["benchmark"])
    data.fetch_days(start, keep=set(u["tickers"]))
    days = data.cached_days()
    if days:
        data.refresh_splits(days[0])
    return u


def main():
    cfg = json.loads(CONFIG.read_text())
    args = sys.argv[1:]

    if "--test-notify" in args:
        os.environ.get("NTFY_TOPIC") or sys.exit("NTFY_TOPIC secret is missing or empty")
        acct = json.loads(STATE.read_text()) if STATE.exists() else {}
        if acct.get("kind") == "live":
            notify.send(acct, [])
        else:
            notify.send_text("Paper bot test", "Notifications work. Your first morning update "
                             "arrives after the bot's next weekday run.")
        return

    if "--backfill" in args:
        update_data(cfg, date.today() - timedelta(days=cfg["history_days"]))
        print(f"Cached {len(data.cached_days())} trading days")
        return

    if "--backtest" in args:
        u = data._read_json(data.UNIVERSE, {}).get("tickers")
        m = data.load(universe=u)
        if len(m.dates) <= WARMUP + 20:
            sys.exit(f"Only {len(m.dates)} days cached; run --backfill first")
        ind = scanner.indicators(m, cfg)
        acct = scanner.new_account(cfg)
        for t in range(WARMUP, len(m.dates)):
            if t > WARMUP:
                scanner.settle(acct, m, ind, t, cfg)
            scanner.mark(acct, m, t, cfg)
            scanner.plan(acct, m, ind, t, cfg)
        out = publish(acct, m, ind, len(m.dates) - 1, cfg, "backtest")
        save(BACKTEST, out)
        s = out["stats"]
        print(f"Backtest {m.dates[WARMUP]} → {m.dates[-1]}: return {s['return_pct']}% "
              f"vs {cfg['benchmark']} {s['bench_pct']}%, {s['trades']} trades, {s['wins']} wins, "
              f"max drawdown {s['max_drawdown_pct']}%, P&L by side {s['pnl_by_side']}")
        return

    fresh = "--reset" in args or not STATE.exists()
    acct = scanner.new_account(cfg) if fresh else json.loads(STATE.read_text())
    if acct.get("kind") != "live":
        acct = scanner.new_account(cfg)  # state from the old bot: start over
    u = update_data(cfg, date.today() - timedelta(days=200))
    m = data.load(last_n_days=WARMUP + 120, universe=u["tickers"])
    ind = scanner.indicators(m, cfg)
    last = len(m.dates) - 1
    todo = []
    if acct["last_date"] is None:
        scanner.mark(acct, m, last, cfg)
        scanner.plan(acct, m, ind, last, cfg)
        print(f"New account: ${cfg['starting_cash']:.2f}, planning orders from {m.dates[last]} closes")
    else:
        todo = [t for t, d in enumerate(m.dates) if d > acct["last_date"]]
        for t in todo:
            scanner.settle(acct, m, ind, t, cfg)
            scanner.mark(acct, m, t, cfg)
            scanner.plan(acct, m, ind, t, cfg)
        print(f"Processed {len(todo)} new day(s) through {m.dates[last]}")
    out = publish(acct, m, ind, last, cfg, "live")
    save(STATE, out)
    if todo or len(out["history"]) == 1:  # no repeat on a rerun with no new day
        notify.send(out, [m.dates[t] for t in todo])
    print(f"Equity ${out['history'][-1]['equity']:.2f}; {len(out['positions'])} open, "
          f"{len(out['orders'])} order(s) for the next session; "
          f"scan: {out['scan']['long_setups']} long / {out['scan']['short_setups']} short setups "
          f"among {out['scan']['liquid']} liquid stocks")


if __name__ == "__main__":
    main()
