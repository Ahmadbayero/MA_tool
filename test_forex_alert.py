import tempfile
import unittest
import os
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import forex_alert as bot


class CrossoverTests(unittest.TestCase):
    @staticmethod
    def candles(values):
        return [{"time": f"2026-01-01T00:{i:02d}:00Z", "complete": True, "mid": {"c": str(value)}}
                for i, value in enumerate(values)]

    def test_bullish_cross(self):
        direction, _ = bot.detect_crossover(self.candles([10, 10, 9, 9, 11]), 2, 3)
        self.assertEqual(direction, "BULLISH")

    def test_bearish_cross(self):
        direction, _ = bot.detect_crossover(self.candles([10, 10, 11, 11, 9]), 2, 3)
        self.assertEqual(direction, "BEARISH")

    def test_no_cross(self):
        direction, _ = bot.detect_crossover(self.candles([10, 10, 10, 10, 10]), 2, 3)
        self.assertIsNone(direction)

    def test_insufficient_history(self):
        with self.assertRaises(ValueError):
            bot.detect_crossover(self.candles([1, 2, 3]), 2, 3)

    def test_replay_finds_all_crosses(self):
        events = bot.replay_candles(self.candles([10, 10, 9, 9, 11, 11, 8]), 2, 3)
        self.assertEqual([direction for direction, _ in events], ["BULLISH", "BEARISH"])
        for _, candle in events:
            self.assertTrue(candle["complete"])

    def test_ema_uses_sma_seed_and_standard_smoothing(self):
        self.assertEqual(bot.ema_series([10, 10, 10, 12], 2)[:3], [None, 10, 10])
        self.assertAlmostEqual(bot.ema_series([10, 10, 10, 12], 2)[-1], 11.3333333333)
        self.assertEqual(bot.ema_series([10, 10, 10, 12], 3), [None, None, 10, 11])

    def test_ema_replay_and_latest_crossover(self):
        data = self.candles([10, 10, 9, 9, 11, 11, 8])
        events = bot.replay_candles(data, 2, 3, ma_type="EMA")
        self.assertEqual([(direction, candle["time"]) for direction, candle in events],
                         [("BULLISH", data[4]["time"]), ("BEARISH", data[6]["time"])])
        self.assertEqual(bot.detect_crossover(data, 2, 3, ma_type="EMA"), ("BEARISH", data[-1]))
        self.assertEqual(bot.detect_crossover(data[:-1], 2, 3, ma_type="EMA")[0], None)
        self.assertEqual(bot.replay_candles(self.candles([10, 10, 10, 10]), 2, 3, "EMA"), [])
        with self.assertRaises(ValueError):
            bot.replay_candles(self.candles([1, 2, 3]), 2, 3, "EMA")

    def test_replay_needs_history(self):
        with self.assertRaises(ValueError):
            bot.replay_candles(self.candles([1, 2, 3]), 2, 3)

    def test_request_json_posts_payload_with_content_type(self):
        with patch.object(bot, "urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = b'{"ok": true}'
            result = bot.request_json("https://example.test/send", payload={"chat_id": "123"})
        request = urlopen.call_args.args[0]
        self.assertEqual(result, {"ok": True})
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Content-type"), "application/json")
        self.assertEqual(request.data, b'{"chat_id": "123"}')

    def test_fetch_accepts_custom_count(self):
        settings = self.settings(Path("unused"))
        with patch.object(bot, "request_json", return_value={"candles": []}) as request:
            bot.fetch_candles(settings, count=500)
        self.assertIn("count=500", request.call_args[0][0])

    def test_yahoo_fetch_filters_forming_and_null_candles(self):
        settings = self.settings(Path("unused"), provider="YAHOO")
        base = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp())  # 00:00 UTC
        payload = {"chart": {"result": [{"timestamp": [base, base + 300, base + 600, base + 900],
                                         "indicators": {"quote": [{"close": ["1.10", "1.11", None, "1.12"]}]}}],
                             "error": None}}
        with patch.object(bot, "request_json", return_value=payload) as request:
            candles = bot.fetch_candles(settings, now=datetime(2026, 1, 1, 0, 12, tzinfo=timezone.utc))
        self.assertEqual([(c["time"], c["mid"]["c"]) for c in candles],
                         [("2026-01-01T00:00:00Z", "1.10"), ("2026-01-01T00:05:00Z", "1.11")])
        url = request.call_args[0][0]
        self.assertIn("EURUSD=X", url)
        self.assertIn("interval=5m", url)
        self.assertIn(bot.YAHOO_HEADERS["User-Agent"], request.call_args.kwargs["headers"].values())

    def test_biquote_routes_stock_index_and_crypto_to_biquote(self):
        settings = self.settings(Path("unused"), provider="BIQUOTE")
        with patch.object(bot, "fetch_candles_biquote", return_value=self.candles([1, 2, 3])) as fetch, \
                patch.object(bot, "fetch_candles_yahoo") as yahoo:
            for symbol in ("AAPL", "US500", "^GSPC", "BTC-USD"):
                query = settings.__class__(
                    settings.oanda_token, settings.oanda_account_id, settings.telegram_token,
                    settings.telegram_chat_id, symbol, "H4", settings.fast,
                    settings.slow, settings.poll_seconds, settings.state_file, settings.provider)
                bot.fetch_candles(query)
                self.assertEqual(fetch.call_args.args[0].pair, symbol)
            self.assertEqual(fetch.call_count, 4)
            yahoo.assert_not_called()

    def test_oanda_non_forex_still_uses_yahoo(self):
        settings = self.settings(Path("unused"), provider="OANDA")
        query = settings.__class__(settings.oanda_token, settings.oanda_account_id,
                                   settings.telegram_token, settings.telegram_chat_id, "AAPL", "M5",
                                   settings.fast, settings.slow, settings.poll_seconds,
                                   settings.state_file, settings.provider)
        with patch.object(bot, "fetch_candles_yahoo", return_value=self.candles([1, 2, 3])) as fetch:
            bot.fetch_candles(query)
        self.assertEqual(fetch.call_args.args[:2], ("AAPL", "M5"))

    def test_biquote_uses_biquote_symbol_aliases(self):
        settings = self.settings(Path("unused"), provider="BIQUOTE")
        with patch.object(bot, "request_json", return_value={"bars": []}) as request:
            for symbol, expected in (("EUR_USD", "EURUSD"), ("AAPL", "AAPL"),
                                     ("^GSPC", "US500"), ("BTC-USD", "BTCUSD")):
                query = settings.__class__(
                    settings.oanda_token, settings.oanda_account_id, settings.telegram_token,
                    settings.telegram_chat_id, symbol, settings.granularity, settings.fast,
                    settings.slow, settings.poll_seconds, settings.state_file, settings.provider)
                with self.assertRaisesRegex(RuntimeError, "no candles"):
                    bot.fetch_candles(query)
                self.assertIn(f"/api/{expected}/ohlc", request.call_args.args[0])

    def test_yahoo_requests_native_symbol_safely(self):
        payload = {"chart": {"result": [{"timestamp": [], "indicators": {"quote": [{"close": []}]}}],
                             "error": None}}
        with patch.object(bot, "request_json", return_value=payload) as request:
            bot.fetch_candles_yahoo("^GSPC", "M5")
        self.assertIn("%5EGSPC", request.call_args.args[0])
        with self.assertRaises(ValueError):
            bot.normalize_symbol("AAPL?interval=1m")

    def test_yahoo_count_trims_to_latest(self):
        settings = self.settings(Path("unused"), provider="YAHOO")
        base = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp())
        payload = {"chart": {"result": [{"timestamp": [base, base + 300],
                                         "indicators": {"quote": [{"close": ["1.10", "1.11"]}]}}],
                             "error": None}}
        with patch.object(bot, "request_json", return_value=payload):
            candles = bot.fetch_candles(settings, now=datetime(2026, 1, 1, 0, 11, tzinfo=timezone.utc), count=1)
        self.assertEqual(len(candles), 1)
        self.assertEqual(candles[0]["mid"]["c"], "1.11")

    def test_biquote_fetch_filters_open_future_and_sorts_bars(self):
        settings = self.settings(Path("unused"), provider="BIQUOTE")
        payload = {"symbol": "EURUSD", "interval": "5m", "bars": [
            {"openTime": "2026-01-01T00:15:00Z", "close": 1.13, "isOpen": True},
            {"openTime": "2026-01-01T00:10:00Z", "close": 1.12, "isOpen": False},
            {"openTime": "2026-01-01T00:05:00Z", "close": 1.11, "isOpen": False},
            {"openTime": "2026-01-01T00:00:00Z", "close": 1.10, "isOpen": False},
        ]}
        with patch.object(bot, "request_json", return_value=payload) as request:
            candles = bot.fetch_candles(settings, now=datetime(2026, 1, 1, 0, 12, tzinfo=timezone.utc))
        self.assertEqual([(c["time"], c["mid"]["c"]) for c in candles],
                         [("2026-01-01T00:00:00Z", 1.10), ("2026-01-01T00:05:00Z", 1.11)])
        self.assertEqual(request.call_args.args[0],
                         "https://biquote.io/api/EURUSD/ohlc?interval=5m&limit=5")
        self.assertEqual(request.call_args.kwargs, {})

    def test_biquote_replay_count_and_h4(self):
        settings = self.settings(Path("unused"), provider="BIQUOTE")
        settings = bot.Settings(settings.oanda_token, settings.oanda_account_id,
                                settings.telegram_token, settings.telegram_chat_id, settings.pair,
                                "H4", settings.fast, settings.slow, settings.poll_seconds,
                                settings.state_file, settings.provider)
        with patch.object(bot, "request_json", return_value={"bars": [
                {"openTime": "2026-01-01T00:00:00Z", "close": 1.1, "isOpen": False}]}) as request:
            bot.fetch_candles(settings, count=100)
        self.assertIn("interval=4h&limit=100", request.call_args.args[0])
        with self.assertRaisesRegex(ValueError, "BIQUOTE"):
            bot.fetch_candles(settings, count=1001)

    def test_biquote_empty_history_names_invalid_pair(self):
        settings = self.settings(Path("unused"), provider="BIQUOTE")
        with patch.object(bot, "request_json", return_value={"bars": []}):
            with self.assertRaisesRegex(RuntimeError, "EUR_USD"):
                bot.fetch_candles(settings)

    def test_biquote_rejects_malformed_response(self):
        settings = self.settings(Path("unused"), provider="BIQUOTE")
        with patch.object(bot, "request_json", return_value={"message": "not found"}):
            with self.assertRaisesRegex(RuntimeError, "BiQuote"):
                bot.fetch_candles(settings)

    def test_settings_from_env_provider_rules(self):
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "c",
                                     "PROVIDER": "YAHOO"}, clear=True):
            settings = bot.Settings.from_env()
        self.assertEqual(settings.provider, "YAHOO")
        self.assertEqual(settings.oanda_token, "")
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "c",
                                     "PROVIDER": "BIQUOTE", "GRANULARITY": "H4"}, clear=True):
            settings = bot.Settings.from_env()
        self.assertEqual(settings.provider, "BIQUOTE")
        self.assertEqual(settings.granularity, "H4")
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "c",
                                     "PROVIDER": "BIQUOTE", "SLOW_PERIOD": "999"}, clear=True):
            with self.assertRaisesRegex(ValueError, "BIQUOTE"):
                bot.Settings.from_env()
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "c",
                                     "PROVIDER": "OANDA"}, clear=True):
            with self.assertRaises(ValueError) as caught:
                bot.Settings.from_env()
        self.assertIn("OANDA_TOKEN", str(caught.exception))
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "c",
                                     "PROVIDER": "YAHOO", "GRANULARITY": "H4"}, clear=True):
            with self.assertRaises(ValueError) as caught:
                bot.Settings.from_env()
        self.assertIn("PROVIDER=YAHOO", str(caught.exception))

    def test_only_closed_candles_from_oanda(self):
        settings = self.settings(Path("unused"))
        response = {"candles": [
            {"time": "2026-01-01T00:00:00Z", "complete": True, "mid": {"c": "1"}},
            {"time": "2026-01-01T00:05:00Z", "complete": False, "mid": {"c": "2"}},
            {"time": "2026-01-01T00:10:00Z", "complete": True, "mid": {"c": "3"}},
        ]}
        with patch.object(bot, "request_json", return_value=response):
            result = bot.fetch_candles(settings, now=datetime(2026, 1, 1, 0, 12, tzinfo=timezone.utc))
        self.assertEqual([c["mid"]["c"] for c in result], ["1"])

    @staticmethod
    def settings(path, provider="OANDA"):
        return bot.Settings("oanda", "account", "telegram", "chat", "EUR_USD", "M5", 2, 3, 30, path,
                            provider)

    def test_state_prevents_duplicates_across_checks(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = self.settings(Path(directory) / "state.json")
            candles = self.candles([10, 10, 9, 9, 11])
            with patch.object(bot, "fetch_candles", return_value=candles), patch.object(bot, "send_telegram") as send:
                self.assertIn("BULLISH", bot.check_once(settings))
                self.assertIn("Already checked", bot.check_once(settings))
                send.assert_called_once()
            self.assertEqual(bot.load_state(settings.state_file)[settings.checkpoint_key], candles[-1]["time"])

    def test_dry_run_does_not_send_or_write(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = self.settings(Path(directory) / "state.json")
            with patch.object(bot, "fetch_candles", return_value=self.candles([10, 10, 9, 9, 11])), patch.object(bot, "send_telegram") as send:
                self.assertIn("DRY RUN", bot.check_once(settings, dry_run=True))
                send.assert_not_called()
                self.assertFalse(settings.state_file.exists())

    def test_failed_delivery_does_not_checkpoint(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = self.settings(Path(directory) / "state.json")
            with patch.object(bot, "fetch_candles", return_value=self.candles([10, 10, 9, 9, 11])), patch.object(bot, "send_telegram", side_effect=RuntimeError("failed")):
                with self.assertRaises(RuntimeError):
                    bot.check_once(settings)
            self.assertFalse(settings.state_file.exists())


if __name__ == "__main__":
    unittest.main()
