# Moving-average crossover alerts (Telegram)

Two ways to run the same alert engine:

| File | Mode | Who receives alerts |
| --- | --- | --- |
| `alert_bot.py` | Multi-user bot | Anyone who presses **Start** on your bot in Telegram |
| `forex_alert.py` | Single-user script | One chat ID you configure in `.env` |

How it works: one always-on process fetches candles (free public BiQuote data by default; Yahoo Finance and OANDA practice API optional), computes moving averages (default **SMA 9/21**, or per-subscriber **EMA** in multi-user mode) on **completed candles only**, and sends a Telegram message when the fast average crosses the slow one. Each subscriber can monitor up to six symbols (forex pairs, stocks, indices, and other provider-supported tickers). Phones just run Telegram — the bot process does the scanning and sending.

## Requirements

- Python 3.10+ on a computer/server that stays on and online while you want alerts to flow.
- A Telegram bot created via [@BotFather](https://t.me/BotFather) (gives you the bot token). Keep the token secret; revoke it in BotFather if it leaks.
- Candle data via `PROVIDER` in `.env` — see the next section. The tool never places trades, so **no broker account of any kind is required.**

## Data providers (free)

`PROVIDER=BIQUOTE` (default): the public [BiQuote OHLC API](https://biquote.io/docs/), with no key or signup. The bot requests **all** subscribed symbols from BiQuote, including supported stocks (`AAPL`), indices (`US500`), crypto (`BTCUSD`), and forex (`EUR_USD` maps to `EURUSD`). `^GSPC` maps to BiQuote's `US500` index CFD and `BTC-USD` maps to `BTCUSD`; prices may differ from the corresponding Yahoo symbols. Other Yahoo tickers are not necessarily BiQuote instruments: use its symbol catalog to find a supported name. Supports **M1, M5, M15, M30, H1, H4** and returns open/closed bar flags; the bot ignores forming bars and checks close times in UTC. Its history combines Yahoo Finance bootstrap data and MT5/tick feeds, so prices are indicative and can differ from a broker chart. It is a third-party free service with no guaranteed availability. At most 1000 bars can be requested at once: `SLOW_PERIOD` and `/periods` must use a slow period of **998 or less** for SMA or **249 or less** for EMA (which needs more warmup history), and `--replay` accepts up to **1000** candles. If an API request is rate-limited (HTTP 429), raise `POLL_SECONDS` or reduce the number of distinct subscriber settings.

`PROVIDER=YAHOO`: a public Yahoo Finance chart endpoint for forex (`EUR_USD` maps to `EURUSD=X`) and native Yahoo symbols such as `AAPL`, `^GSPC`, `BRK-B`, and `BTC-USD`. Yahoo is used for all symbols when selected as the provider, and for non-forex symbols when OANDA is selected; BiQuote configurations now use BiQuote for all symbols. No API key or registration. Trade-offs: it is **unofficial** (endpoint could change without notice), prices are indicative, heavy polling and six distinct symbols can get rate-limited, it supports **M1, M5, M15, M30, H1 but not H4**, and backtests are limited to the history it serves (about the last week of M5 candles). A syntactically valid symbol may still be unavailable from Yahoo.

`PROVIDER=OANDA`: the official v20 practice API — better history and no scraping concerns, but requires an OANDA demo account, and **OANDA refuses new clients in some countries**. Never fake residence or KYC to get one.

## Multi-user bot setup

1. If you don't have `.env`, copy `.env.example` to `.env`; otherwise keep your existing secrets and set `PROVIDER=BIQUOTE` in your existing `.env`. Fill in `TELEGRAM_BOT_TOKEN` if needed. No market-data key or broker account is required.
2. Recommended before sharing publicly: set `TELEGRAM_ACCESS_CODE` in `.env`. People then subscribe with `/start <code>`, so random people who find your bot cannot join.
3. Run: `python3 alert_bot.py` (Ctrl+C to stop). One scan cycle only: `python3 alert_bot.py --scan-once`.
4. Share your bot's link (`t.me/<yourbotusername>`). Friends open it on their phones and press **Start** — Telegram requires the user to message a bot first; bots cannot initiate chats.
5. From your phone, send `/status` to confirm your subscription.

**Subscriber commands:** `/start [code]`, `/stop`, `/status`, `/pair AAPL`, `/addpair ^GSPC`, `/removepair ^GSPC`, `/timeframe H1`, `/periods 9 21`, `/ma EMA` (or `/ma SMA`), `/replay 100`, `/help`. New subscribers start with one symbol and SMA using your `.env` defaults (`PAIR`, `GRANULARITY`, `FAST_PERIOD`, `SLOW_PERIOD`); existing subscribers keep their settings and default to SMA. `/addpair` adds another symbol (up to **six total**, no duplicates), `/removepair` removes one (at least one must remain), and `/pair AAPL` replaces the **primary** symbol without dropping the others. Forex pairs accept `EUR/USD` or `EUR_USD`; for stocks, indices and crypto use symbols supported by your provider. With BiQuote, examples are `AAPL`, `US500`, and `BTCUSD` (also accepts `^GSPC` and `BTC-USD` as aliases). With Yahoo, use native tickers such as `BRK-B` or `GC=F`; these may not be available on BiQuote. `/timeframe` (M1, M5, M15, M30, H1, or H4 on BiQuote and for OANDA forex), `/periods`, and `/ma` apply to **all symbols** for that chat. Yahoo-sourced symbols cannot use H4. EMA starts with the SMA of the first full period and uses a 2/(period+1) smoothing factor; extra historical candles reduce seed sensitivity. Send `/status` to confirm. Changes are saved per chat and do not require a restart or edits to `.env`; group-chat settings belong to the group, not each member. `MAX_SUBSCRIBERS` caps load (default 100). The bot fetches candles once per *distinct* symbol/timeframe/period/MA setting per cycle, not once per person.

`/replay 100` (or `replay 100`) fetches the last 100 completed candles for **each subscribed symbol** using your timeframe, periods, and chosen MA type, and replies with historical crossover times and prices. It works when the FX market is closed, never changes alert checkpoints, and displays up to 20 crossover events **total** in one reply (split across symbols). You must subscribe first. The count must be at least your slow period plus one and no more than 1000; limited provider history may return fewer candles. A replay is not an alert and does not predict future signals.

## What is stored (privacy)

- `subscribers.json` — subscriber **chat IDs and alert settings only** (primary and extra symbols, timeframe, MA type and periods, join date). Existing single-pair records remain valid. No names, usernames, or passwords. A multi-user bot must remember where to send alerts; a local JSON file avoids a database server. Deleting the file unsubscribes everyone.
- `.alert_state_bot.json` — last processed candle per symbol/timeframe/MA/period setting, to prevent duplicate alerts after restarts. Existing SMA checkpoints remain valid; EMA uses separate keys.

Both files stay local and are git-ignored. The bot uses Telegram **long polling**, so it needs no public URL, web server, or webhook — it works from a home network behind NAT.

## Single-user mode (previous behavior)

`python3 forex_alert.py` with `TELEGRAM_CHAT_ID` set: `--test-telegram` sends a test message, `--replay 100` backtests completed candles and prints every crossover without sending anything (up to 1000 candles on BiQuote, 5000 on OANDA), `--once` checks once, `--dry-run` sends nothing. Run **either** mode, not both with identical pair/timeframe/periods (separate `STATE_FILE` values if you must).

## Cost and hosting reality

Running Python locally, Telegram's regular bot messaging, and public/registered free data endpoints are free, and this project uses only the Python standard library — no paid packages. **But "free" does not include hosting:** alerts flow only while the bot process runs on an always-on machine (your computer, or a cloud VM on a free tier if one is available and its current terms allow it — free tiers change often, verify before relying on one). If the machine sleeps or the market is closed, no alerts are sent.

## Tests and troubleshooting

`python3 -m unittest -v` — offline tests, no credentials or internet needed.

- Repeated `API returned HTTP 409`: another getUpdates consumer or a webhook is active. Run only one bot process per token; remove webhooks by visiting `https://api.telegram.org/bot<TOKEN>/deleteWebhook` (never share that URL or the token).
- Repeated `API returned HTTP 429` means the configured data source is rate-limiting requests: raise `POLL_SECONDS` or monitor fewer distinct symbols. With `PROVIDER=BIQUOTE`, non-forex symbols use BiQuote, not Yahoo. If a symbol returns no candles, check BiQuote's symbol catalog for its instrument name.
- A friend gets nothing: they must press **Start** first; check they haven't sent `/stop`; and there is simply no alert if no crossover occurs on their chosen setting. With `GRANULARITY=M1` and `POLL_SECONDS=300`, alerts can arrive up to five minutes late: the bot catches up on completed candles since the last successful scan, within the provider's available history. Set `POLL_SECONDS=30` for faster M1 alerts.
- `GPB_USD` is not `GBP_USD`; if a scan reports no candles for a pair, send `/pair GBP_USD` from the affected subscriber chat. An occasional `Telegram poll failed: API request failed: URLError` is a transient update-fetch error, not an alert send failure; the bot retries polling.
- A phone that missed an alert (blocked bot, failed send) is not retried; delivery is best-effort per scan cycle.
- Alerts are based on indicative mid prices and are **signals only, not financial advice**.

Data and API references: [BiQuote OHLC API](https://biquote.io/docs/), [OANDA API introduction](https://developer.oanda.com/rest-live-v20/introduction/), [OANDA candle endpoint](https://developer.oanda.com/rest-live-v20/pricing-ep/), [OANDA candle `complete` flag](https://developer.oanda.com/rest-live-v20/instrument-df/), [Telegram Bot API](https://core.telegram.org/bots/api).
