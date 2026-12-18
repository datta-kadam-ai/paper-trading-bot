"""Morning phone notification via ntfy (https://ntfy.sh): free, no account.

Set the NTFY_TOPIC secret to a hard-to-guess topic name and subscribe to the
same name in the ntfy app. Anyone who knows the name can read the messages,
so keep it private. Sending never fails the bot run.
"""
import os
import time
import urllib.request

DASHBOARD = "https://datta-kadam-ai.github.io/paper-trading-bot/"


def _m(x):
    return f"${x:,.2f}" if abs(x) >= 1 else f"${x:.3f}"


def _q(q):
    return f"{q:g}"


def message(acct, days):
    """Title and body for the morning after processing `days` (list of dates)."""
    cfg, st = acct["config"], acct["stats"]
    eq = acct["history"][-1]["equity"]
    title = f"Paper bot: {_m(eq)} ({st['return_pct']:+.1f}%)"
    if st["bench_pct"] is not None:
        title += f", SPY {st['bench_pct']:+.1f}%"
    lines = []
    done = [t for t in acct["trades"] if t["date"] in set(days)]
    if days:
        lines.append(f"Since last update ({', '.join(days[-3:])}):" if len(days) > 1 else f"{days[0]}:")
        verb = {"buy": "Bought", "sell": "Sold", "short": "Shorted", "cover": "Covered"}
        for t in done:
            s = f"  {verb[t['action']]} {_q(t['qty'])} {t['symbol']} at {_m(t['price'])}"
            if t["pnl"] is not None:
                s += f", {'+' if t['pnl'] >= 0 else '−'}{_m(abs(t['pnl']))} ({t['reason']})"
            lines.append(s)
        missed = [o for o in acct.get("last_orders", []) if o["status"] == "not filled"]
        for o in missed:
            lines.append(f"  Not filled: {'buy' if o['side'] == 'long' else 'short'} {o['symbol']}")
        if not done and not missed:
            lines.append("  No trades.")
    orders = acct["orders"]
    lines.append(f"Today's orders ({len(orders)}):" if orders else "No new orders today.")
    for o in orders:
        long = o["side"] == "long"
        lines.append(f"  {'Buy' if long else 'Short'} {_q(o['qty'])} {o['symbol']} "
                     f"at or {'under' if long else 'over'} {_m(o['limit'])}, "
                     f"stop {_m(o['stop'])}, target {_m(o['target'])}")
    pos = acct["positions"]
    if pos:
        lines.append("Open: " + ", ".join(
            f"{s} ({'long' if p['side'] == 'long' else 'short'}, "
            f"{(p['last'] / p['entry'] - 1) * (100 if p['side'] == 'long' else -100):+.1f}%)"
            for s, p in pos.items()))
    lines.append("Pretend money only.")
    return title, "\n".join(lines)


def send(acct, days):
    send_text(*message(acct, days))


def send_text(title, body):
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        print("No NTFY_TOPIC set; skipping the phone notification")
        return
    req = urllib.request.Request(
        "https://ntfy.sh/" + topic, data=body.encode("utf-8")[:4000], method="POST",
        headers={"Title": title.encode("utf-8"), "Tags": "chart_with_upwards_trend",
                 "Click": DASHBOARD, "User-Agent": "paper-trading-bot"})
    for attempt in (1, 2):
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                print(f"Notification sent ({r.status})")
                return
        except Exception as e:  # a notification problem must never stop the bot
            print(f"Notification attempt {attempt} failed: {e}")
            if attempt == 1:
                time.sleep(30)
