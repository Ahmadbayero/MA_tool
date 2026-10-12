"""Dependency-free, single-destination moving-average crossover Telegram alerts."""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

LOG = logging.getLogger("forex_alert")
API_BASE = "https://api-fxpractice.oanda.com"
TELEGRAM_BASE = "https://api.telegram.org"
GRANULARITY_MINUTES = {"M1": 1, "M5": 5, "M15": 15, "M30": 30, "H1": 60, "H4": 240}
PAIR_RE = re.compile(r"^[A-Z]{3}_[A-Z]{3}$")
SYMBOL_RE = re.compile(r"^(?:[A-Z0-9][A-Z0-9.=-]{0,29}|\^[A-Z0-9][A-Z0-9.=-]{0,28}|[A-Z]{3}_[A-Z]{3})$")

# Data providers: OANDA (official practice API), YAHOO (public chart endpoint),
# and BIQUOTE (public forex OHLC endpoint; no key or registration).
YAHOO_GRANULARITIES = ("M1", "M5", "M15", "M30", "H1")  # Yahoo has no 4-hour bars
YAHOO_INTERVALS = {"M1": "1m", "M5": "5m", "M15": "15m", "M30": "30m", "H1": "1h"}
YAHOO_RANGES = {"M1": "5d", "M5": "5d", "M15": "1mo", "M30": "1mo", "H1": "3mo"}
YAHOO_HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                             "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"}
BIQUOTE_INTERVALS = {"M1": "1m", "M5": "5m", "M15": "15m", "M30": "30m", "H1": "1h", "H4": "4h"}
BIQUOTE_MAX_BARS = 1000
BIQUOTE_MAX_SLOW = BIQUOTE_MAX_BARS - 2
BIQUOTE_ALIASES = {"^GSPC": "US500", "BTC-USD": "BTCUSD"}


def normalize_symbol(raw: str) -> str:
    symbol = raw.strip().upper()
    if re.fullmatch(r"[A-Z]{3}/[A-Z]{3}", symbol):
        symbol = symbol.replace("/", "_")
    if not SYMBOL_RE.fullmatch(symbol):
        raise ValueError("Symbol must look like EUR_USD, EUR/USD, AAPL, ^GSPC or BTC-USD")
    return symbol


def validate_symbol_for(provider: str, symbol: str, granularity: str) -> str:
    symbol = normalize_symbol(symbol)
    validate_granularity_for(provider if provider == "BIQUOTE" or PAIR_RE.fullmatch(symbol) else "YAHOO", granularity)
    return symbol


def validate_periods_for(provider: str, slow: int) -> None:
    if provider == "BIQUOTE" and slow > BIQUOTE_MAX_SLOW:
        raise ValueError(f"PROVIDER=BIQUOTE supports SLOW_PERIOD <= {BIQUOTE_MAX_SLOW}")


def validate_ma_for(provider: str, slow: int, ma_type: str) -> None:
    if ma_type not in ("SMA", "EMA"):
        raise ValueError("Moving average must be SMA or EMA")
    if ma_type == "EMA":
        max_bars = BIQUOTE_MAX_BARS if provider == "BIQUOTE" else 5000
        max_slow = (max_bars - 2) // 4
        if slow > max_slow:
            raise ValueError(f"PROVIDER={provider} supports EMA slow period <= {max_slow}")


def validate_granularity_for(provider: str, granularity: str) -> str:
    allowed = YAHOO_GRANULARITIES if provider == "YAHOO" else list(GRANULARITY_MINUTES)
    if granularity not in allowed:
        raise ValueError(f"GRANULARITY for PROVIDER={provider} must be one of " + ", ".join(allowed))
    return granularity


@dataclass(frozen=True)
class Settings:
    oanda_token: str
    oanda_account_id: str
    telegram_token: str
    telegram_chat_id: str
    pair: str
    granularity: str
    fast: int
    slow: int
    poll_seconds: int
    state_file: Path
    provider: str = "BIQUOTE"  # OANDA needs credentials; YAHOO and BIQUOTE need none

    @classmethod
    def from_env(cls) -> Settings:
        provider = os.getenv("PROVIDER", "BIQUOTE").upper()
        if provider not in ("OANDA", "YAHOO", "BIQUOTE"):
            raise ValueError("PROVIDER must be OANDA, YAHOO or BIQUOTE")
        required = ["TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"]
        if provider == "OANDA":
            required = ["OANDA_TOKEN", "OANDA_ACCOUNT_ID"] + required
        missing = [key for key in required if not os.getenv(key)]
        if missing:
            raise ValueError("Missing environment variables: " + ", ".join(missing))
        granularity = os.getenv("GRANULARITY", "M5").upper()
        pair = validate_symbol_for(provider, os.getenv("PAIR", "EUR_USD"), granularity)
        try:
            fast = int(os.getenv("FAST_PERIOD", "9"))
            slow = int(os.getenv("SLOW_PERIOD", "21"))
            poll_seconds = int(os.getenv("POLL_SECONDS", "30"))
        except ValueError as exc:
            raise ValueError("FAST_PERIOD, SLOW_PERIOD and POLL_SECONDS must be integers") from exc
        if not 1 < fast < slow <= 4998:
            raise ValueError("Periods must satisfy 1 < FAST_PERIOD < SLOW_PERIOD <= 4998")
        validate_periods_for(provider, slow)
        if not 10 <= poll_seconds <= 3600:
            raise ValueError("POLL_SECONDS must be between 10 and 3600")
        return cls(
            oanda_token=os.environ.get("OANDA_TOKEN", ""),
            oanda_account_id=os.environ.get("OANDA_ACCOUNT_ID", ""),
            telegram_token=os.environ["TELEGRAM_BOT_TOKEN"],
            telegram_chat_id=os.environ["TELEGRAM_CHAT_ID"],
            pair=pair,
            granularity=granularity,
            fast=fast,
            slow=slow,
            poll_seconds=poll_seconds,
            state_file=Path(os.getenv("STATE_FILE", ".alert_state.json")),
            provider=provider,
        )

    @property
    def checkpoint_key(self) -> str:
        return f"{self.pair}:{self.granularity}:SMA:{self.fast}:{self.slow}"


def request_json(url: str, *, token: str | None = None, payload: dict | None = None,
                 timeout: float = 15.0, headers: dict | None = None) -> dict:
    request_headers = {"Accept": "application/json"}
    if headers:
        request_headers.update(headers)
    if token:
        request_headers["Authorization"] = f"Bearer {token}"
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        request_headers["Content-Type"] = "application/json"
    req = Request(url, data=data, headers=request_headers, method="POST" if data is not None else "GET")
    try:
        with urlopen(req, timeout=timeout) as response:
            result = json.load(response)
    except HTTPError as exc:
        # Never print HTTP request URL or body: Telegram URLs include the bot token.
        raise RuntimeError(f"API returned HTTP {exc.code}") from None
    except (URLError, TimeoutError, OSError, ValueError) as exc:
        raise RuntimeError(f"API request failed: {type(exc).__name__}") from None
    if not isinstance(result, dict):
        raise RuntimeError("API returned an invalid JSON object")
    return result


def parse_time(value: str) -> datetime:
    # OANDA timestamps can carry nanoseconds; datetime.fromisoformat handles up to microseconds.
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Candle time must include a timezone")
    return parsed.astimezone(timezone.utc)


def fetch_candles(settings, now: datetime | None = None, count: int | None = None) -> list[dict]:
    """Fetch closed candles via the settings' provider; all return the same shape."""
    provider = getattr(settings, "provider", "OANDA")
    validate_symbol_for(provider, settings.pair, settings.granularity)
    if provider == "BIQUOTE":
        candles = fetch_candles_biquote(settings, now=now, count=count)
    elif provider == "YAHOO" or not PAIR_RE.fullmatch(settings.pair):
        candles = fetch_candles_yahoo(settings.pair, settings.granularity, now=now)
    else:
        candles = fetch_candles_oanda(settings, now=now, count=count)
    return candles if count is None else candles[-count:]


def fetch_candles_biquote(settings, now: datetime | None = None,
                           count: int | None = None) -> list[dict]:
    limit = count if count is not None else settings.slow + 2
    if not 1 <= limit <= BIQUOTE_MAX_BARS:
        raise ValueError(f"PROVIDER=BIQUOTE supports at most {BIQUOTE_MAX_BARS} candles per request")
    symbol = BIQUOTE_ALIASES.get(settings.pair, settings.pair.replace("_", ""))
    query = urlencode({"interval": BIQUOTE_INTERVALS[settings.granularity], "limit": limit})
    data = request_json(f"https://biquote.io/api/{quote(symbol, safe='')}/ohlc?{query}")
    bars = data.get("bars")
    if not isinstance(bars, list):
        raise RuntimeError("BiQuote response did not contain bars")
    if not bars:
        raise RuntimeError(f"BiQuote returned no candles for {settings.pair} ({symbol}); check BiQuote's symbol catalog")
    now = now or datetime.now(timezone.utc)
    duration = timedelta(minutes=GRANULARITY_MINUTES[settings.granularity])
    complete = []
    for bar in bars:
        if bar["isOpen"] is True:
            continue
        candle_time = parse_time(bar["openTime"])
        if candle_time + duration <= now:
            complete.append({"time": candle_time.strftime("%Y-%m-%dT%H:%M:%SZ"),
                             "complete": True, "mid": {"c": bar["close"]}})
    return sorted(complete, key=lambda candle: candle["time"])


def fetch_candles_yahoo(pair: str, granularity: str, now: datetime | None = None) -> list[dict]:
    if granularity not in YAHOO_INTERVALS:
        raise ValueError(f"PROVIDER=YAHOO supports only {', '.join(YAHOO_GRANULARITIES)}")
    pair = normalize_symbol(pair)
    symbol = pair.replace("_", "") + "=X" if PAIR_RE.fullmatch(pair) else pair
    query = urlencode({"interval": YAHOO_INTERVALS[granularity], "range": YAHOO_RANGES[granularity]})
    data = request_json(f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(symbol, safe='=')}?{query}",
                        headers=YAHOO_HEADERS)
    chart = data.get("chart") or {}
    if chart.get("error"):
        raise RuntimeError(f"Yahoo Finance returned an error for {symbol}")
    results = chart.get("result") or []
    if not results:
        raise RuntimeError(f"Yahoo Finance returned no data for {symbol}")
    result = results[0]
    stamps = result.get("timestamp") or []
    quotes = (((result.get("indicators") or {}).get("quote")) or [{}])[0]
    closes = quotes.get("close") or []
    now = now or datetime.now(timezone.utc)
    duration = timedelta(minutes=GRANULARITY_MINUTES[granularity])
    complete = []
    for stamp, close in zip(stamps, closes):
        if close is None:
            continue
        candle_time = datetime.fromtimestamp(stamp, tz=timezone.utc)
        if candle_time + duration <= now:
            complete.append({"time": candle_time.strftime("%Y-%m-%dT%H:%M:%SZ"),
                             "complete": True, "mid": {"c": close}})
    return complete


def fetch_candles_oanda(settings: Settings, now: datetime | None = None,
                        count: int | None = None) -> list[dict]:
    query = urlencode({"granularity": settings.granularity, "price": "M",
                       "count": count or settings.slow + 2})
    url = (f"{API_BASE}/v3/accounts/{settings.oanda_account_id}/instruments/"
           f"{settings.pair}/candles?{query}")
    data = request_json(url, token=settings.oanda_token)
    candles = data.get("candles")
    if not isinstance(candles, list):
        raise RuntimeError("OANDA response did not contain candles")
    now = now or datetime.now(timezone.utc)
    duration = timedelta(minutes=GRANULARITY_MINUTES[settings.granularity])
    complete = []
    for candle in candles:
        if candle.get("complete") is True and parse_time(candle["time"]) + duration <= now:
            complete.append(candle)
    return complete


def detect_crossover(candles: list[dict], fast: int, slow: int,
                     ma_type: str = "SMA") -> tuple[str | None, dict]:
    """Compare the previous two complete-candle moving averages; return newest candle."""
    if len(candles) < slow + 1:
        raise ValueError(f"Need at least {slow + 1} completed candles; received {len(candles)}")
    if ma_type == "EMA":
        events = replay_candles(candles, fast, slow, ma_type)
        return (events[-1][0] if events and events[-1][1] is candles[-1] else None, candles[-1])
    if ma_type != "SMA":
        raise ValueError("Moving average must be SMA or EMA")
    closes = [float(c["mid"]["c"]) for c in candles[-(slow + 1):]]
    previous_fast = sum(closes[-fast - 1:-1]) / fast
    current_fast = sum(closes[-fast:]) / fast
    previous_slow = sum(closes[-slow - 1:-1]) / slow
    current_slow = sum(closes[-slow:]) / slow
    direction = None
    if previous_fast <= previous_slow and current_fast > current_slow:
        direction = "BULLISH"
    elif previous_fast >= previous_slow and current_fast < current_slow:
        direction = "BEARISH"
    return direction, candles[-1]


def ema_series(closes: list[float], period: int) -> list[float | None]:
    values: list[float | None] = [None] * (period - 1)
    previous = sum(closes[:period]) / period
    values.append(previous)
    alpha = 2 / (period + 1)
    for close in closes[period:]:
        previous += alpha * (close - previous)
        values.append(previous)
    return values


def replay_candles(candles: list[dict], fast: int, slow: int,
                   ma_type: str = "SMA") -> list[tuple[str, dict]]:
    """Backtest: every crossover across the full history of completed candles."""
    if len(candles) < slow + 1:
        raise ValueError(f"Need at least {slow + 1} completed candles; received {len(candles)}")
    if ma_type not in ("SMA", "EMA"):
        raise ValueError("Moving average must be SMA or EMA")
    closes = [float(c["mid"]["c"]) for c in candles]
    fast_ema = ema_series(closes, fast) if ma_type == "EMA" else None
    slow_ema = ema_series(closes, slow) if ma_type == "EMA" else None
    events: list[tuple[str, dict]] = []
    for i in range(slow, len(closes)):
        if ma_type == "EMA":
            previous_fast, current_fast = fast_ema[i - 1], fast_ema[i]
            previous_slow, current_slow = slow_ema[i - 1], slow_ema[i]
        else:
            previous_fast = sum(closes[i - fast:i]) / fast
            current_fast = sum(closes[i - fast + 1:i + 1]) / fast
            previous_slow = sum(closes[i - slow:i]) / slow
            current_slow = sum(closes[i - slow + 1:i + 1]) / slow
        direction = None
        if previous_fast <= previous_slow and current_fast > current_slow:
            direction = "BULLISH"
        elif previous_fast >= previous_slow and current_fast < current_slow:
            direction = "BEARISH"
        if direction:
            events.append((direction, candles[i]))
    return events


def load_state(path: Path) -> dict[str, str]:
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in data.items()):
        raise ValueError(f"Invalid state file: {path}")
    return data


def save_state(path: Path, state: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(path.name + ".tmp")
    with temp_path.open("w", encoding="utf-8") as handle:
        json.dump(state, handle, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    temp_path.replace(path)


def send_telegram(settings: Settings, text: str) -> None:
    url = f"{TELEGRAM_BASE}/bot{settings.telegram_token}/sendMessage"
    data = request_json(url, payload={"chat_id": settings.telegram_chat_id, "text": text})
    if data.get("ok") is not True:
        raise RuntimeError("Telegram did not accept the message; check bot token and chat ID")


def check_once(settings: Settings, *, dry_run: bool = False) -> str:
    candles = fetch_candles(settings)
    direction, newest = detect_crossover(candles, settings.fast, settings.slow)
    candle_time = newest["time"]
    previous = load_state(settings.state_file)
    last_time = previous.get(settings.checkpoint_key)
    if last_time is not None and parse_time(candle_time) <= parse_time(last_time):
        return f"Already checked candle {candle_time}"

    if direction:
        close_time = parse_time(candle_time) + timedelta(minutes=GRANULARITY_MINUTES[settings.granularity])
        text = (f"{direction} SMA crossover: {settings.pair.replace('_', '/')} ({settings.granularity})\n"
                f"SMA {settings.fast} crossed {'above' if direction == 'BULLISH' else 'below'} SMA {settings.slow}\n"
                f"Candle closed: {close_time:%Y-%m-%d %H:%M} UTC\n"
                f"Close: {newest['mid']['c']}\nSignal only — not financial advice.")
        if dry_run:
            return "DRY RUN — would send:\n" + text
        send_telegram(settings, text)

    if not dry_run:
        previous[settings.checkpoint_key] = candle_time
        save_state(settings.state_file, previous)
    return f"Checked {candle_time}: {direction or 'no crossover'}" + (" (dry run)" if dry_run else "")


def load_env(path: Path) -> None:
    """Load a minimal KEY=value .env file without running shell code."""
    if not path.exists():
        return
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if not separator or not re.fullmatch(r"[A-Z][A-Z0-9_]*", key.strip()):
            raise ValueError(f"Invalid .env entry on line {number}")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key.strip(), value)


def main() -> int:
    parser = argparse.ArgumentParser(description="Forex SMA crossover Telegram alerts")
    parser.add_argument("--once", action="store_true", help="Check now and exit (useful for schedulers)")
    parser.add_argument("--dry-run", action="store_true", help="Do not send or update the checkpoint")
    parser.add_argument("--test-telegram", action="store_true", help="Send a connection-test message")
    parser.add_argument("--replay", type=int, metavar="N",
                        help="Backtest the last N completed candles and print crossovers; sends nothing")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        load_env(Path(".env"))
        settings = Settings.from_env()
        if args.replay is not None:
            max_replay = BIQUOTE_MAX_BARS if settings.provider == "BIQUOTE" else 5000
            if not settings.slow + 1 <= args.replay <= max_replay:
                raise ValueError(f"--replay must be between {settings.slow + 1} and {max_replay} candles")
            candles = fetch_candles(settings, count=args.replay)
            events = replay_candles(candles, settings.fast, settings.slow)
            duration = timedelta(minutes=GRANULARITY_MINUTES[settings.granularity])
            print(f"{settings.pair.replace('_', '/')} {settings.granularity} "
                  f"SMA {settings.fast}/{settings.slow}: {len(events)} crossover(s) "
                  f"in the last {len(candles)} completed candles")
            for direction, candle in events:
                close_time = parse_time(candle["time"]) + duration
                print(f"{close_time:%Y-%m-%d %H:%M} UTC  {direction}  close {candle['mid']['c']}")
            return 0
        if args.test_telegram:
            if args.dry_run:
                print("DRY RUN — would send Telegram connection-test message")
            else:
                send_telegram(settings, "Forex crossover alert bot connected. This is a test message.")
                print("Telegram test message sent")
            return 0
        if args.once:
            print(check_once(settings, dry_run=args.dry_run))
            return 0
        LOG.info("Monitoring %s %s SMA %s/%s every %ss", settings.pair, settings.granularity,
                 settings.fast, settings.slow, settings.poll_seconds)
        while True:
            try:
                LOG.info("%s", check_once(settings, dry_run=args.dry_run))
            except (RuntimeError, ValueError, KeyError, TypeError, OSError) as exc:
                LOG.error("Check failed: %s", exc)
            time.sleep(settings.poll_seconds)
    except (RuntimeError, ValueError, KeyError, TypeError, OSError) as exc:
        LOG.error("%s", exc)
        return 1
    except KeyboardInterrupt:
        LOG.info("Stopped")
        return 0


if __name__ == "__main__":
    sys.exit(main())
