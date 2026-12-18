# Paper trading bot

Scans every stock listed on a US exchange each weekday morning and trades a pretend $20 USD account against real prices. It only buys (shorting is off; set `allow_shorts` to turn it back on). No brokerage account is connected and no real orders are placed.

- `bot/run.py`: the morning run, the past test and the data download
- `bot/scanner.py`: indicators, the long and short setups, order planning and the trading simulation
- `bot/data.py`: market data from [Massive](https://massive.com) (formerly Polygon.io), cached in `cache/`
- `bot/config.json`: every setting (risk, stops, filters, longs and/or shorts)
- `docs/`: the dashboard, served by GitHub Pages; add it to your phone's home screen
- `docs/data/state.json`: the live paper account; `docs/data/backtest.json`: the past test
- `.github/workflows/paper-trade.yml`: runs the bot each weekday morning and saves results

## Each morning

1. **Settle yesterday.** Apply yesterday's prices to open positions and to yesterday's orders: fills, stop losses, trailing stops, profit targets, time limits.
2. **Scan.** Every US-listed common stock and ADR (NYSE, Nasdaq, NYSE American, Cboe and others; no OTC). Keep the ones priced `min_price` or more that trade at least `min_dollar_volume` a day, and whose average daily range (ATR) is between `min_atr_pct` and `max_atr_pct` of the price.
3. **Find setups.**
   - **Long:** a new 20-day closing high, price above its 20-day average, which is above the 50-day average, and the 50-day average is rising.
   - **Market filter** (`market_filter`): while SPY closes below its 50-day average, buys are made at `down_market_size_pct`% of the normal size (0 means no buys; 100 is the same as turning the filter off). `down_market_max_positions` can also cap how many stocks are held then.
   - **Earnings filter** (`earnings_filter`): the free data plan has no earnings calendar, so earnings days are spotted as an opening gap of `earnings_gap_pct`% or more on `earnings_volume_x`× normal volume. The bot only buys stocks whose last such day was within `earnings_window_days` trading days, since companies report about every 63 trading days. The price-based detection can miss quiet reports or flag non-earnings news.
   - **Short (off by default):** the mirror image, a new 20-day low in a downtrend.
   - Ranked by the 20-day move divided by ATR %, so steady trends beat jumpy ones.
4. **Plan orders**, up to `max_positions` open at once:
   - **Entry:** a limit order `entry_limit_atr` × ATR beyond the last close, good for one day, so it doesn't chase a big opening jump.
   - **Stop loss:** `stop_atr` × ATR from the entry. The size is set so hitting the stop loses about `risk_per_trade_pct` of the account. No position is bigger than `max_position_pct` of the account, and longs plus shorts never exceed the account value (no leverage).
   - **Profit target:** `target_atr` × ATR.
   - **Trailing stop:** after each close, the stop moves to `trail_atr` × ATR behind the best close so far, and never moves back.
   - **Time limit:** a trade still open after `max_hold_days` is closed.

Daily prices can't show what happened first within a day. When a day touches both the stop and the target, the simulation assumes the stop came first. If a stock opens past its stop, the simulation sells at the open.

## Setup

1. Create a free account at massive.com and copy your API key.
2. In this repo: Settings → Secrets and variables → Actions → New repository secret, named `MASSIVE_API_KEY` (`MASSIVE_API` also works).
3. Actions → Paper trade → Run workflow → `backfill`. This downloads about 2 years of daily prices for every stock (about 2 hours on the free plan's 5 requests a minute), then runs the past test.
4. From then on the bot runs on its own each weekday at 8:17am New York time (9:17am in summer).

## Phone notifications

Each weekday morning, after the run, the bot sends a short message: the account value, yesterday's fills and closed trades, and today's orders with their limit, stop and target prices. It uses [ntfy](https://ntfy.sh), a free app for iPhone and Android with no account needed.

1. Install the ntfy app and subscribe to a hard-to-guess topic name. Anyone who knows the name can read the messages.
2. Add the same name as a repository secret named `NTFY_TOPIC`.
3. Actions → Paper trade → Run workflow → `notify-test` to check that it arrives.

## Running it locally

```bash
pip install numpy
export MASSIVE_API_KEY=...       # your key
python bot/run.py --backfill     # download history
python bot/run.py --backtest     # replay the strategy over it
python bot/run.py                # morning run
python bot/run.py --reset        # start the live account over
cd docs && python -m http.server 8000
```

## Limits worth knowing

- **Survivorship bias:** the past test only includes companies listed today. Ones that went bankrupt or were bought out are missing, which flatters the results.
- **Earnings:** the bot doesn't avoid earnings reports, so some stops are hit by overnight gaps, at a worse price than planned.
- **Shorting real money** needs a margin account (US brokers usually require about $2,000) and shares the broker can borrow. The simulation ignores borrow fees.
- **Dividends** aren't included in prices.
- `fractional_shares` and `fractional_shorts` are on so $20 can hold anything. Many brokers don't allow fractional shorts.

## Adding a real broker later

The scanner only decides orders and records simulated fills. To trade through a broker, a separate step would send each morning's planned orders to the broker's API: a limit entry, with the stop and target attached. Start with the broker's own paper account.
