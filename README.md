# Paper trading bot

Trades a pretend $20 USD against real daily closing prices for US stocks and ETFs, once every weekday after the market closes. No brokerage account is connected and no real orders are placed.

- `bot/bot.py`: the bot (Python standard library only, no installs)
- `bot/config.json`: starting cash, watchlist, benchmark (SPY), stop-loss, fees, whole or partial shares
- `docs/`: the dashboard, served by GitHub Pages; add it to your phone's home screen
- `docs/data/state.json`: the live paper account (updated by the bot)
- `docs/data/backtest.json`: the same strategy replayed over the past year
- `.github/workflows/paper-trade.yml`: runs the bot on a schedule and saves results

## Strategy

Each trading day, for every stock on the watchlist:

- **Buy signal**: price above its 50-day average, 20-day average above the 50-day, and up over the last 20 days. The bot puts its cash into the buy signal with the biggest 20-day gain (one position at a time by default).
- **Sell**: the uptrend breaks (price or 20-day average under the 50-day), or the price drops `stop_loss_pct` below its high since buying.
- After selling a stock, the bot won't buy it again for `cooldown_days`.

Fills use the closing price plus `slippage_pct`, minus `commission_per_trade`.

## Running it

On GitHub: the **Paper trade** workflow runs on its own each weekday. To run it now, go to Actions → Paper trade → Run workflow, with mode `live`, `backtest` or `reset`.

Locally:

```bash
python bot/bot.py              # live: process new trading days
python bot/bot.py --backtest   # replay the past year
python bot/bot.py --reset      # start the live account over
cd docs && python -m http.server 8000   # dashboard at http://localhost:8000
```

## Notes

- Prices come from Yahoo Finance's unofficial chart endpoint. It's free but can change or rate-limit without notice.
- `fractional_shares` is on, as at most US brokers. Set it to `false` to test whole shares only.
- If you fund a US account from Canadian dollars, converting CAD to USD costs about 1.5–2% at many brokers. That cost isn't in the results.
- To switch markets, edit `watchlist`, `benchmark` and `currency` in `bot/config.json`, then run `reset` and `backtest`.

## Adding a real broker later

The strategy (`analyze`, `step`) only decides trades and records them in the account. It doesn't place orders. To trade through a broker, a separate module would take each new trade from a run and send it to the broker's API, starting with the broker's own paper account. Questrade's API doesn't allow placing orders for personal apps, so this would be a broker with an order API.
