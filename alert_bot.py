"""Multi-user moving-average crossover Telegram bot.

One always-on process serves everyone: people press /start in Telegram, and the
bot stores only their chat ID and alert settings in a local JSON file. It
long-polls Telegram for commands and periodically scans market candles,
sending each subscriber alerts for that subscriber's own settings.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import forex_alert as core

LOG = logging.getLogger("alert_bot")
MAX_SLOW_PERIOD = 4998  # OANDA returns at most 5000 candles per request
MAX_REPLAY_CANDLES = 1000
MAX_REPLAY_EVENTS = 20
MAX_PAIRS = 6

HELP_TEXT = (
    "Commands:\n"
    "/start [code] - subscribe to crossover alerts\n"
    "/stop - unsubscribe\n"
    "/status - show your alert settings\n"
    "/pair AAPL - change the primary symbol\n"
    "/addpair ^GSPC - add a symbol (up to 6 total)\n"
    "/removepair ^GSPC - remove a symbol\n"
    "/timeframe M15 - change the candle timeframe\n"
    "/periods 9 21 - change fast/slow periods\n"
    "/ma EMA - choose SMA or EMA for all symbols\n"
    "/replay 100 - show historical crossovers for your settings (up to 1000 candles)\n"
    "Alerts are signals only, not financial advice."
)


def checkpoint_key(pair: str, granularity: str, fast: int, slow: int,
                   ma_type: str = "SMA") -> str:
    return f"{pair}:{granularity}:{ma_type}:{fast}:{slow}"


def normalize_pair(raw: str) -> str:
    return core.normalize_symbol(raw)


def normalize_granularity(raw: str) -> str:
    granularity = raw.strip().upper()
    if granularity not in core.GRANULARITY_MINUTES:
        raise ValueError("Timeframe must be one of " + ", ".join(core.GRANULARITY_MINUTES))
    return granularity


def normalize_periods(raw_fast: str, raw_slow: str) -> tuple[int, int]:
    try:
        fast, slow = int(raw_fast), int(raw_slow)
    except ValueError as exc:
        raise ValueError("Periods must be whole numbers") from exc
    if not 1 < fast < slow <= MAX_SLOW_PERIOD:
        raise ValueError(f"Periods must satisfy 1 < fast < slow <= {MAX_SLOW_PERIOD}")
    return fast, slow


def subscribed_pairs(settings: dict) -> list[str]:
    return [settings["pair"], *settings.get("extra_pairs", [])]


def describe(settings: dict) -> str:
    pairs = ", ".join(pair.replace("_", "/") for pair in subscribed_pairs(settings))
    ma_type = settings.get("ma_type", "SMA")
    return (f"Symbols: {pairs}\n"
            f"Timeframe: {settings['granularity']}\n"
            f"Moving averages: {ma_type} {settings['fast']} / {ma_type} {settings['slow']}")


def format_alert(pair: str, granularity: str, fast: int, slow: int, direction: str,
                 newest: dict, ma_type: str = "SMA") -> str:
    close_time = core.parse_time(newest["time"]) + timedelta(minutes=core.GRANULARITY_MINUTES[granularity])
    arrow = "🟢" if direction == "BULLISH" else "🔴"
    word = "above" if direction == "BULLISH" else "below"
    return (f"{arrow} {direction} {ma_type} crossover\n"
            f"{pair.replace('_', '/')} ({granularity})\n"
            f"{ma_type} {fast} crossed {word} {ma_type} {slow}\n"
            f"Candle closed: {close_time:%Y-%m-%d %H:%M} UTC\n"
            f"Close: {newest['mid']['c']}\n"
            "Signal only — not financial advice.")


@dataclass(frozen=True)
class CandleQuery:
    """Minimal attributes core.fetch_candles needs, one per distinct setting."""

    oanda_token: str
    oanda_account_id: str
    pair: str
    granularity: str
    slow: int
    provider: str = "BIQUOTE"


@dataclass(frozen=True)
class BotConfig:
    oanda_token: str
    oanda_account_id: str
    telegram_token: str
    access_code: str
    max_subscribers: int
    default_pair: str
    default_granularity: str
    default_fast: int
    default_slow: int
    poll_seconds: int
    state_file: Path
    subscribers_file: Path
    provider: str = "BIQUOTE"

    @classmethod
    def from_env(cls) -> "BotConfig":
        provider = os.getenv("PROVIDER", "BIQUOTE").upper()
        if provider not in ("OANDA", "YAHOO", "BIQUOTE"):
            raise ValueError("PROVIDER must be OANDA, YAHOO or BIQUOTE")
        required = ["TELEGRAM_BOT_TOKEN"]
        if provider == "OANDA":
            required = ["OANDA_TOKEN", "OANDA_ACCOUNT_ID"] + required
        missing = [name for name in required if not os.getenv(name)]
        if missing:
            raise ValueError("Missing environment variables: " + ", ".join(missing))
        try:
            max_subscribers = int(os.getenv("MAX_SUBSCRIBERS", "100"))
            default_fast = int(os.getenv("FAST_PERIOD", "9"))
            default_slow = int(os.getenv("SLOW_PERIOD", "21"))
            poll_seconds = int(os.getenv("POLL_SECONDS", "30"))
        except ValueError as exc:
            raise ValueError(
                "MAX_SUBSCRIBERS, FAST_PERIOD, SLOW_PERIOD and POLL_SECONDS must be integers") from exc
        if not 1 <= max_subscribers <= 10000:
            raise ValueError("MAX_SUBSCRIBERS must be between 1 and 10000")
        if not 1 < default_fast < default_slow <= MAX_SLOW_PERIOD:
            raise ValueError(f"Periods must satisfy 1 < FAST_PERIOD < SLOW_PERIOD <= {MAX_SLOW_PERIOD}")
        core.validate_periods_for(provider, default_slow)
        if not 10 <= poll_seconds <= 3600:
            raise ValueError("POLL_SECONDS must be between 10 and 3600")
        granularity = core.validate_granularity_for(provider, os.getenv("GRANULARITY", "M5").upper())
        default_pair = core.validate_symbol_for(provider, os.getenv("PAIR", "EUR_USD"), granularity)
        return cls(
            oanda_token=os.environ.get("OANDA_TOKEN", ""),
            oanda_account_id=os.environ.get("OANDA_ACCOUNT_ID", ""),
            telegram_token=os.environ["TELEGRAM_BOT_TOKEN"],
            access_code=os.getenv("TELEGRAM_ACCESS_CODE", ""),
            max_subscribers=max_subscribers,
            default_pair=default_pair,
            default_granularity=granularity,
            default_fast=default_fast,
            default_slow=default_slow,
            poll_seconds=poll_seconds,
            state_file=Path(os.getenv("STATE_FILE", ".alert_state_bot.json")),
            subscribers_file=Path(os.getenv("SUBSCRIBERS_FILE", "subscribers.json")),
            provider=provider,
        )


class Subscribers:
    """Chat IDs and alert settings only; no names or contact details."""

    def __init__(self, path: Path, max_subscribers: int = 10000):
        self._path = path
        self._max = max_subscribers
        self._lock = threading.Lock()
        self._data = self._load()

    def _load(self) -> dict[str, dict]:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        if not isinstance(data, dict):
            raise ValueError(f"Invalid subscribers file: {self._path}")
        for chat_id, settings in data.items():
            if not isinstance(chat_id, str) or not isinstance(settings, dict):
                raise ValueError(f"Invalid subscribers file: {self._path}")
            for field in ("pair", "granularity", "fast", "slow"):
                if field not in settings:
                    raise ValueError(f"Subscriber {chat_id} is missing {field}")
            extras = settings.get("extra_pairs", [])
            if (not isinstance(settings["pair"], str) or not core.SYMBOL_RE.fullmatch(settings["pair"])
                    or not isinstance(extras, list) or len(extras) >= MAX_PAIRS
                    or any(not isinstance(pair, str) or not core.SYMBOL_RE.fullmatch(pair) for pair in extras)
                    or len(set([settings["pair"], *extras])) != len(extras) + 1
                    or settings.get("ma_type", "SMA") not in ("SMA", "EMA")):
                raise ValueError(f"Invalid alert settings for subscriber {chat_id}")
        return data

    def _save_locked(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = self._path.with_name(self._path.name + ".tmp")
        with temp_path.open("w", encoding="utf-8") as handle:
            json.dump(self._data, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        temp_path.replace(self._path)

    def snapshot(self) -> dict[str, dict]:
        with self._lock:
            return {chat_id: {**settings, "extra_pairs": list(settings.get("extra_pairs", []))}
                    for chat_id, settings in self._data.items()}

    def count(self) -> int:
        with self._lock:
            return len(self._data)

    def add(self, chat_id: str, settings: dict) -> str:
        with self._lock:
            if chat_id in self._data:
                return "already"
            if len(self._data) >= self._max:
                return "full"
            self._data[chat_id] = dict(settings)
            self._save_locked()
            return "added"

    def remove(self, chat_id: str) -> bool:
        with self._lock:
            if chat_id not in self._data:
                return False
            del self._data[chat_id]
            self._save_locked()
            return True

    def update(self, chat_id: str, **fields) -> bool:
        with self._lock:
            if chat_id not in self._data:
                return False
            self._data[chat_id].update(fields)
            self._save_locked()
            return True


class TelegramBot:
    def __init__(self, token: str):
        self._base_url = f"{core.TELEGRAM_BASE}/bot{token}"

    def get_updates(self, offset: int, timeout_s: int = 25) -> dict:
        query = urlencode({"timeout": timeout_s, "offset": offset,
                           "allowed_updates": '["message"]'})
        data = core.request_json(f"{self._base_url}/getUpdates?{query}", timeout=timeout_s + 10)
        if data.get("ok") is not True:
            raise RuntimeError("Telegram getUpdates request was rejected")
        return data

    def send_message(self, chat_id: str, text: str) -> None:
        data = core.request_json(f"{self._base_url}/sendMessage",
                                 payload={"chat_id": chat_id, "text": text})
        if data.get("ok") is not True:
            raise RuntimeError("Telegram did not accept the message; check token and chat")


class AlertBot:
    def __init__(self, config: BotConfig, subscribers: Subscribers, telegram: TelegramBot):
        self.config = config
        self.subscribers = subscribers
        self.telegram = telegram
        self._offset = 0

    # ---------- Telegram updates ----------

    def run_poller(self) -> None:
        while True:
            try:
                data = self.telegram.get_updates(self._offset)
                updates = data.get("result", [])
                if not isinstance(updates, list):
                    raise RuntimeError("Telegram returned an invalid updates list")
                for update in updates:
                    update_id = update.get("update_id")
                    if isinstance(update_id, int):
                        self._offset = max(self._offset, update_id + 1)
                    self.handle_update(update)
            except (RuntimeError, ValueError, KeyError, TypeError, OSError) as exc:
                LOG.error("Telegram poll failed: %s", exc)
                time.sleep(3)

    def handle_update(self, update: dict) -> None:
        message = update.get("message") if isinstance(update, dict) else None
        if not isinstance(message, dict):
            return
        sender = message.get("from")
        if isinstance(sender, dict) and sender.get("is_bot") is True:
            return
        chat = message.get("chat")
        text = message.get("text")
        if not isinstance(chat, dict) or not isinstance(text, str):
            return
        try:
            chat_id = str(chat["id"])
        except (KeyError, TypeError, OSError):
            return
        if not text.startswith("/") and text.lower().split(maxsplit=1)[:1] != ["replay"]:
            return
        try:
            reply = self.handle_command(chat_id, text)
        except (RuntimeError, ValueError, KeyError, TypeError, OSError) as exc:
            LOG.error("Command from %s failed: %s", chat_id, exc)
            reply = "Sorry, something went wrong handling that command."
        try:
            self.telegram.send_message(chat_id, reply)
        except (RuntimeError, ValueError, KeyError, TypeError, OSError) as exc:
            LOG.error("Reply to %s failed: %s", chat_id, exc)

    # ---------- Commands ----------

    def handle_command(self, chat_id: str, text: str) -> str:
        command, _, argument = text.partition(" ")
        command = command.split("@", 1)[0].lower()  # strip /command@botname in groups
        argument = argument.strip()
        settings = self.subscribers.snapshot().get(chat_id)
        if command == "/start":
            return self._start(chat_id, argument, settings)
        if command == "/stop":
            return self._stop(chat_id, settings)
        if command == "/status":
            return describe(settings) if settings else "You are not subscribed. Send /start to subscribe."
        if command == "/help":
            return HELP_TEXT
        if command in ("/pair", "/addpair", "/removepair", "/timeframe", "/periods", "/ma"):
            return self._configure(chat_id, settings, command, argument)
        if command in ("/replay", "replay"):
            return self._replay(settings, argument)
        return "Unknown command. Send /help to see what I understand."

    def _start(self, chat_id: str, argument: str, settings: dict | None) -> str:
        if self.config.access_code and argument != self.config.access_code:
            return "This bot needs an access code: send /start followed by the code, like /start mycode"
        if settings:
            return "You are already subscribed.\n" + describe(settings)
        result = self.subscribers.add(chat_id, {
            "pair": self.config.default_pair,
            "extra_pairs": [],
            "ma_type": "SMA",
            "granularity": self.config.default_granularity,
            "fast": self.config.default_fast,
            "slow": self.config.default_slow,
            "joined": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        })
        if result == "full":
            return "Sorry, this bot has reached its subscriber limit."
        if result == "already":
            return "You are already subscribed."
        return ("Welcome! You will get an alert when the fast moving average crosses the slow one "
                "on a completed candle.\n" + describe({
                    "pair": self.config.default_pair,
                    "granularity": self.config.default_granularity,
                    "fast": self.config.default_fast,
                    "slow": self.config.default_slow,
                }) + "\n\n" + HELP_TEXT)

    def _stop(self, chat_id: str, settings: dict | None) -> str:
        if not settings:
            return "You are not subscribed. Send /start to subscribe."
        self.subscribers.remove(chat_id)
        return "Unsubscribed. You will not receive further alerts."

    def _configure(self, chat_id: str, settings: dict | None, command: str, argument: str) -> str:
        if not settings:
            return "Send /start first to subscribe."
        try:
            if command in ("/pair", "/addpair", "/removepair"):
                value = core.validate_symbol_for(self.config.provider, argument, settings["granularity"])
                pairs = subscribed_pairs(settings)
                if command == "/pair":
                    pairs = [value, *(pair for pair in pairs[1:] if pair != value)]
                elif command == "/addpair":
                    if value in pairs:
                        return "Symbol already subscribed.\n" + describe(settings)
                    if len(pairs) >= MAX_PAIRS:
                        return f"You can subscribe to at most {MAX_PAIRS} symbols."
                    pairs.append(value)
                else:
                    if value not in pairs:
                        return "Symbol is not subscribed."
                    if len(pairs) == 1:
                        return "Keep at least one symbol; use /pair to replace it."
                    pairs.remove(value)
                self.subscribers.update(chat_id, pair=pairs[0], extra_pairs=pairs[1:])
                settings["pair"], settings["extra_pairs"] = pairs[0], pairs[1:]
            elif command == "/timeframe":
                value = normalize_granularity(argument)
                for symbol in subscribed_pairs(settings):
                    core.validate_symbol_for(self.config.provider, symbol, value)
                self.subscribers.update(chat_id, granularity=value)
                settings["granularity"] = value
            elif command == "/ma":
                ma_type = argument.upper()
                core.validate_ma_for(self.config.provider, int(settings["slow"]), ma_type)
                self.subscribers.update(chat_id, ma_type=ma_type)
                settings["ma_type"] = ma_type
            else:
                parts = argument.split()
                if len(parts) != 2:
                    return "Usage: /periods 9 21"
                fast, slow = normalize_periods(parts[0], parts[1])
                core.validate_periods_for(self.config.provider, slow)
                core.validate_ma_for(self.config.provider, slow, settings.get("ma_type", "SMA"))
                self.subscribers.update(chat_id, fast=fast, slow=slow)
                settings["fast"], settings["slow"] = fast, slow
        except ValueError as exc:
            return f"Could not update settings: {exc}"
        return "Updated.\n" + describe(settings)

    def _replay(self, settings: dict | None, argument: str) -> str:
        if not settings:
            return "Send /start first to subscribe."
        slow = int(settings["slow"])
        if slow >= MAX_REPLAY_CANDLES:
            return f"Replay supports slow periods below {MAX_REPLAY_CANDLES}; change yours with /periods."
        try:
            count = int(argument)
        except ValueError:
            return f"Usage: /replay N (N from {slow + 1} to {MAX_REPLAY_CANDLES})"
        if not slow + 1 <= count <= MAX_REPLAY_CANDLES:
            return f"Usage: /replay N (N from {slow + 1} to {MAX_REPLAY_CANDLES})"
        granularity, fast = settings["granularity"], int(settings["fast"])
        ma_type = settings.get("ma_type", "SMA")
        pairs = subscribed_pairs(settings)
        max_bars = core.BIQUOTE_MAX_BARS if self.config.provider == "BIQUOTE" else 5000
        fetch_count = count if ma_type == "SMA" else min(max_bars, count + 3 * slow + 2)
        duration = timedelta(minutes=core.GRANULARITY_MINUTES[granularity])
        event_limit = MAX_REPLAY_EVENTS // len(pairs)
        sections = []
        for pair in pairs:
            query = CandleQuery(self.config.oanda_token, self.config.oanda_account_id,
                                pair, granularity, slow, self.config.provider)
            try:
                candles = core.fetch_candles(query, count=fetch_count)
                events = core.replay_candles(candles, fast, slow, ma_type)
                window = candles[-count:]
                events = [(direction, candle) for direction, candle in events
                          if core.parse_time(candle["time"]) >= core.parse_time(window[0]["time"])]
            except (RuntimeError, ValueError) as exc:
                sections.append(f"{pair.replace('_', '/')}: Replay unavailable: {exc}")
                continue
            lines = [f"{pair.replace('_', '/')} {granularity} {ma_type} {fast}/{slow}: "
                     f"{len(events)} crossover(s) in the last {len(window)} completed candles"]
            if len(events) > event_limit:
                lines.append(f"Showing latest {event_limit} crossovers.")
            for direction, candle in events[-event_limit:]:
                closed = core.parse_time(candle["time"]) + duration
                lines.append(f"{closed:%Y-%m-%d %H:%M} UTC  {direction}  close {candle['mid']['c']}")
            sections.append("\n".join(lines))
        return "\n\n".join([*sections, "Historical signals only — not financial advice."])

    # ---------- Scanner ----------

    def scan_once(self, now: datetime | None = None) -> str:
        groups: dict[tuple[str, str, int, int, str], list[str]] = {}
        for chat_id, settings in self.subscribers.snapshot().items():
            for pair in subscribed_pairs(settings):
                key = (pair, settings["granularity"], int(settings["fast"]),
                       int(settings["slow"]), settings.get("ma_type", "SMA"))
                groups.setdefault(key, []).append(chat_id)
        state = core.load_state(self.config.state_file)
        now = now or datetime.now(timezone.utc)
        state_changed = False
        alerts = 0
        errors = 0
        for (pair, granularity, fast, slow, ma_type), chats in sorted(groups.items()):
            key = checkpoint_key(pair, granularity, fast, slow, ma_type)
            last = state.get(key)
            try:
                duration = timedelta(minutes=core.GRANULARITY_MINUTES[granularity])
                max_count = core.BIQUOTE_MAX_BARS if self.config.provider == "BIQUOTE" else 5000
                count = slow + 2 if ma_type == "SMA" else 4 * slow + 2
                count = min(max_count, count)
                last_time = core.parse_time(last) if last is not None else None
                if last_time is not None:
                    elapsed = max(0, (now - last_time).total_seconds())
                    count = min(max_count, count + int(elapsed // duration.total_seconds()) + 1)
                query = CandleQuery(self.config.oanda_token, self.config.oanda_account_id,
                                    pair, granularity, slow, self.config.provider)
                candles = core.fetch_candles(query, now=now, count=count)
                direction, newest = core.detect_crossover(candles, fast, slow, ma_type)
                if last_time is not None and core.parse_time(newest["time"]) <= last_time:
                    continue
                events = core.replay_candles(candles, fast, slow, ma_type) if last_time else (
                    [(direction, newest)] if direction else [])
            except (RuntimeError, ValueError, KeyError, TypeError, OSError) as exc:
                # One bad setting (e.g. an unsupported timeframe) must not break
                # alerts for everyone else; state stays unchanged and is retried.
                errors += 1
                LOG.error("Scan for %s %s failed: %s", pair, granularity, exc)
                continue
            if last_time is not None and core.parse_time(candles[slow - 1]["time"]) > last_time:
                LOG.warning("Scan for %s %s has a history gap; older crossovers may be unavailable",
                            pair, granularity)
            for event_direction, candle in events:
                if last_time is not None and core.parse_time(candle["time"]) <= last_time:
                    continue
                text = format_alert(pair, granularity, fast, slow, event_direction, candle, ma_type)
                for chat_id in chats:
                    try:
                        self.telegram.send_message(chat_id, text)
                        alerts += 1
                    except (RuntimeError, ValueError, KeyError, TypeError, OSError) as exc:
                        errors += 1
                        LOG.error("Alert to %s failed: %s", chat_id, exc)
            state[key] = newest["time"]
            state_changed = True
        if state_changed:
            core.save_state(self.config.state_file, state)
        return f"Scanned {len(groups)} setting(s): {alerts} alert(s) sent, {errors} failure(s)"


def main() -> int:
    parser = argparse.ArgumentParser(description="Multi-user moving-average crossover Telegram bot")
    parser.add_argument("--scan-once", action="store_true", help="Run one alert scan and exit")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        core.load_env(Path(".env"))
        config = BotConfig.from_env()
        subscribers = Subscribers(config.subscribers_file, max_subscribers=config.max_subscribers)
        bot = AlertBot(config, subscribers, TelegramBot(config.telegram_token))
        if args.scan_once:
            print(bot.scan_once())
            return 0
        LOG.info("Bot running with %s subscriber(s); scanning every %ss. Press Ctrl+C to stop.",
                 subscribers.count(), config.poll_seconds)
        threading.Thread(target=bot.run_poller, daemon=True).start()
        while True:
            started = time.monotonic()
            try:
                LOG.info("%s", bot.scan_once())
            except (RuntimeError, ValueError, KeyError, TypeError, OSError) as exc:
                LOG.error("Scan failed: %s", exc)
            time.sleep(max(0.0, config.poll_seconds - (time.monotonic() - started)))
    except (RuntimeError, ValueError, KeyError, TypeError, OSError) as exc:
        LOG.error("%s", exc)
        return 1
    except KeyboardInterrupt:
        LOG.info("Stopped")
        return 0


if __name__ == "__main__":
    sys.exit(main())
