import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import forex_alert as core
import alert_bot as bot


def candles(values):
    return [{"time": f"2026-01-01T00:{i:02d}:00Z", "complete": True, "mid": {"c": str(value)}}
            for i, value in enumerate(values)]


class FakeTelegram:
    def __init__(self, fail_for=()):
        self.sent = []
        self.fail_for = set(fail_for)

    def send_message(self, chat_id, text):
        if chat_id in self.fail_for:
            raise RuntimeError("send failed")
        self.sent.append((chat_id, text))


class AlertBotTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.directory = Path(self._tmp.name)
        self.bot, self.telegram = self.make_bot()

    def make_bot(self, **overrides):
        defaults = dict(
            oanda_token="oanda", oanda_account_id="acct", telegram_token="tg",
            access_code="", max_subscribers=10, default_pair="EUR_USD",
            default_granularity="M5", default_fast=2, default_slow=3,
            poll_seconds=30, state_file=self.directory / "state.json",
            subscribers_file=self.directory / "subscribers.json")
        defaults.update(overrides)
        config = bot.BotConfig(**defaults)
        telegram = FakeTelegram()
        subscribers = bot.Subscribers(config.subscribers_file, config.max_subscribers)
        return bot.AlertBot(config, subscribers, telegram), telegram

    @staticmethod
    def update(chat_id, text):
        return {"update_id": 1, "message": {"chat": {"id": int(chat_id)}, "text": text}}

    def command(self, chat_id, text):
        self.bot.handle_update(self.update(chat_id, text))

    def test_start_subscribes_with_defaults(self):
        self.command("111", "/start")
        self.assertEqual(len(self.telegram.sent), 1)
        text = self.telegram.sent[0][1]
        self.assertIn("Welcome", text)
        self.assertIn("EUR/USD", text)
        settings = self.bot.subscribers.snapshot()["111"]
        self.assertEqual(settings["pair"], "EUR_USD")
        self.assertEqual(settings["granularity"], "M5")
        self.assertEqual((settings["fast"], settings["slow"]), (2, 3))

    def test_start_twice_does_not_duplicate(self):
        self.command("111", "/start")
        self.command("111", "/start")
        self.assertIn("already subscribed", self.telegram.sent[-1][1])
        self.assertEqual(self.bot.subscribers.count(), 1)

    def test_stop_removes_subscription(self):
        self.command("111", "/start")
        self.command("111", "/stop")
        self.assertIn("Unsubscribed", self.telegram.sent[-1][1])
        self.assertEqual(self.bot.subscribers.count(), 0)
        self.command("111", "/stop")
        self.assertIn("not subscribed", self.telegram.sent[-1][1])

    def test_access_code_required_when_configured(self):
        bot2, telegram2 = self.make_bot(access_code="SECRET",
                                        subscribers_file=self.directory / "s2.json")
        bot2.handle_update(self.update("111", "/start"))
        self.assertIn("access code", telegram2.sent[-1][1])
        bot2.handle_update(self.update("111", "/start wrong"))
        self.assertIn("access code", telegram2.sent[-1][1])
        bot2.handle_update(self.update("111", "/start SECRET"))
        self.assertIn("Welcome", telegram2.sent[-1][1])

    def test_pair_and_timeframe_commands(self):
        self.command("111", "/start")
        self.command("111", "/pair GBP/USD")
        self.assertEqual(self.bot.subscribers.snapshot()["111"]["pair"], "GBP_USD")
        self.command("111", "/timeframe h1")
        self.assertEqual(self.bot.subscribers.snapshot()["111"]["granularity"], "H1")
        self.command("111", "/pair invalid/symbol")
        self.assertIn("Could not update", self.telegram.sent[-1][1])
        self.assertEqual(self.bot.subscribers.snapshot()["111"]["pair"], "GBP_USD")

    def test_add_remove_pairs_and_limit_persist(self):
        self.command("111", "/start")
        for symbol in ("GBP/USD", "BTC_USD", "aapl", "^gspc", "BRK-B"):
            self.command("111", f"/addpair {symbol}")
        settings = self.bot.subscribers.snapshot()["111"]
        self.assertEqual(settings["extra_pairs"], ["GBP_USD", "BTC_USD", "AAPL", "^GSPC", "BRK-B"])
        self.assertEqual(bot.Subscribers(self.bot.config.subscribers_file).snapshot()["111"]["extra_pairs"],
                         ["GBP_USD", "BTC_USD", "AAPL", "^GSPC", "BRK-B"])
        self.command("111", "/addpair USD_JPY")
        self.assertIn("6", self.telegram.sent[-1][1])
        self.command("111", "/addpair aapl")
        self.assertIn("already", self.telegram.sent[-1][1])
        self.command("111", "/pair AAPL")
        settings = self.bot.subscribers.snapshot()["111"]
        self.assertEqual((settings["pair"], settings["extra_pairs"]),
                         ("AAPL", ["GBP_USD", "BTC_USD", "^GSPC", "BRK-B"]))
        for symbol in ("AAPL", "BTC_USD", "^GSPC", "BRK-B"):
            self.command("111", f"/removepair {symbol}")
        self.assertEqual(self.bot.subscribers.snapshot()["111"]["pair"], "GBP_USD")
        self.command("111", "/removepair GBP_USD")
        self.assertIn("at least one", self.telegram.sent[-1][1])
        self.assertEqual(self.bot.subscribers.snapshot()["111"]["pair"], "GBP_USD")
        reloaded = bot.Subscribers(self.bot.config.subscribers_file)
        self.assertEqual(reloaded.snapshot()["111"]["extra_pairs"], [])

    def test_stock_and_index_allow_biquote_h4(self):
        self.command("111", "/start")
        self.command("111", "/timeframe H4")
        self.command("111", "/addpair ^GSPC")
        self.assertEqual(self.bot.subscribers.snapshot()["111"]["extra_pairs"], ["^GSPC"])
        self.command("111", "/status")
        self.assertIn("^GSPC", self.telegram.sent[-1][1])
        self.assertIn("H4", self.telegram.sent[-1][1])

    def test_existing_subscriber_defaults_to_sma_and_can_switch_ma(self):
        self.bot.config.subscribers_file.write_text(
            '{"111": {"pair": "EUR_USD", "granularity": "M5", "fast": 9, "slow": 21}}',
            encoding="utf-8")
        bot2, telegram2 = self.make_bot()
        bot2.handle_update(self.update("111", "/status"))
        self.assertIn("SMA 9 / SMA 21", telegram2.sent[-1][1])
        bot2.handle_update(self.update("111", "/ma ema"))
        self.assertIn("EMA 9 / EMA 21", telegram2.sent[-1][1])
        bot2.handle_update(self.update("111", "/ma WMA"))
        self.assertIn("SMA or EMA", telegram2.sent[-1][1])
        self.assertEqual(bot.Subscribers(bot2.config.subscribers_file).snapshot()["111"]["ma_type"], "EMA")
        bot2.handle_update(self.update("111", "/ma SMA"))
        self.assertIn("SMA 9 / SMA 21", telegram2.sent[-1][1])

    def test_ema_rejects_periods_without_enough_warmup_history(self):
        self.command("111", "/start")
        self.command("111", "/periods 9 250")
        self.command("111", "/ma EMA")
        self.assertIn("EMA slow period", self.telegram.sent[-1][1])
        self.assertEqual(self.bot.subscribers.snapshot()["111"].get("ma_type", "SMA"), "SMA")
        self.command("111", "/periods 9 21")
        self.command("111", "/ma EMA")
        self.command("111", "/periods 9 250")
        self.assertIn("EMA slow period", self.telegram.sent[-1][1])
        self.assertEqual(self.bot.subscribers.snapshot()["111"]["slow"], 21)

    def test_periods_command_validates(self):
        self.command("111", "/start")
        self.command("111", "/periods 5 10")
        settings = self.bot.subscribers.snapshot()["111"]
        self.assertEqual((settings["fast"], settings["slow"]), (5, 10))
        self.command("111", "/periods 10 5")
        self.assertIn("Could not update", self.telegram.sent[-1][1])
        self.command("111", "/periods 5")
        self.assertIn("Usage", self.telegram.sent[-1][1])
        settings = self.bot.subscribers.snapshot()["111"]
        self.assertEqual((settings["fast"], settings["slow"]), (5, 10))

    def test_status_help_and_unknown_commands(self):
        self.command("111", "/status")
        self.assertIn("not subscribed", self.telegram.sent[-1][1])
        self.command("111", "/start")
        self.command("111", "/status")
        self.assertIn("SMA 2 / SMA 3", self.telegram.sent[-1][1])
        self.command("111", "/help")
        self.assertIn("/timeframe", self.telegram.sent[-1][1])
        self.command("111", "/nonsense")
        self.assertIn("Unknown command", self.telegram.sent[-1][1])

    def test_replay_uses_subscriber_settings_without_changing_checkpoint(self):
        self.command("111", "/start")
        self.command("111", "/pair GBP/USD")
        self.command("111", "/timeframe H1")
        self.command("111", "/periods 2 3")
        self.telegram.sent.clear()
        data = candles([10, 10, 9, 9, 11, 11, 8])
        with patch.object(core, "fetch_candles", return_value=data) as fetch:
            self.command("111", "replay 7")
        query = fetch.call_args.args[0]
        self.assertEqual((query.pair, query.granularity, query.slow, query.provider),
                         ("GBP_USD", "H1", 3, "BIQUOTE"))
        self.assertEqual(fetch.call_args.kwargs, {"count": 7})
        reply = self.telegram.sent[-1][1]
        self.assertIn("GBP/USD H1 SMA 2/3", reply)
        self.assertIn("2 crossover(s)", reply)
        self.assertLess(reply.index("BULLISH"), reply.index("BEARISH"))
        self.assertIn("UTC", reply)
        self.assertFalse(self.bot.config.state_file.exists())

    def test_replay_requires_subscription_and_valid_count(self):
        with patch.object(core, "fetch_candles") as fetch:
            self.command("111", "/replay 100")
            self.assertIn("/start", self.telegram.sent[-1][1])
            self.command("111", "/start")
            for command in ("/replay", "/replay abc", "/replay 3", "/replay 1001", "/replay 7 8"):
                self.command("111", command)
                self.assertIn("/replay", self.telegram.sent[-1][1])
            fetch.assert_not_called()

    def test_replay_handles_short_history_and_limits_reply(self):
        self.command("111", "/start")
        with patch.object(core, "fetch_candles", return_value=candles([1, 2])):
            self.command("111", "/replay 100")
        self.assertIn("Replay unavailable", self.telegram.sent[-1][1])
        data = candles([10, 10, 9, 9, 11])
        events = [("BULLISH", data[-1])] * 25
        with patch.object(core, "fetch_candles", return_value=data), patch.object(
                core, "replay_candles", return_value=events):
            self.command("111", "/replay 100")
        reply = self.telegram.sent[-1][1]
        self.assertIn("25 crossover(s)", reply)
        self.assertIn("latest 20", reply)
        self.assertEqual(reply.count("BULLISH"), 20)
        self.assertLess(len(reply), 4096)

    def test_non_commands_and_bot_senders_are_ignored(self):
        self.command("111", "just chatting")
        self.bot.handle_update({"update_id": 2})
        self.bot.handle_update(self.update("111", "/start") | {"message": {
            "from": {"is_bot": True}, "chat": {"id": 111}, "text": "/start"}})
        self.assertEqual(self.telegram.sent, [])
        self.assertEqual(self.bot.subscribers.count(), 0)

    def test_subscriber_limit(self):
        bot2, telegram2 = self.make_bot(max_subscribers=1,
                                        subscribers_file=self.directory / "s3.json")
        bot2.handle_update(self.update("111", "/start"))
        bot2.handle_update(self.update("222", "/start"))
        self.assertIn("limit", telegram2.sent[-1][1])
        self.assertEqual(bot2.subscribers.count(), 1)

    def test_subscribers_persist_across_restart(self):
        self.command("111", "/start")
        reloaded = bot.Subscribers(self.bot.config.subscribers_file, 10)
        self.assertEqual(reloaded.count(), 1)
        self.assertEqual(reloaded.snapshot()["111"]["pair"], "EUR_USD")

    def test_corrupt_subscribers_file_raises(self):
        path = self.directory / "broken.json"
        path.write_text("not json", encoding="utf-8")
        with self.assertRaises(ValueError):
            bot.Subscribers(path, 10)

    def test_scan_sends_to_all_subscribers_of_same_setting_once(self):
        self.command("111", "/start")
        self.command("222", "/start")
        self.telegram.sent.clear()
        data = candles([10, 10, 9, 9, 11])
        now = datetime(2026, 1, 1, 0, 20, tzinfo=timezone.utc)
        with patch.object(core, "fetch_candles", return_value=data) as fetch:
            summary = self.bot.scan_once(now=now)
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual([chat for chat, _ in self.telegram.sent], ["111", "222"])
        self.assertTrue(all("BULLISH" in text for _, text in self.telegram.sent))
        self.assertIn("2 alert(s) sent", summary)
        key = bot.checkpoint_key("EUR_USD", "M5", 2, 3)
        self.assertEqual(core.load_state(self.bot.config.state_file)[key], data[-1]["time"])
        with patch.object(core, "fetch_candles", return_value=data) as fetch:
            self.bot.scan_once(now=now + timedelta(minutes=5))
        self.assertEqual(len(self.telegram.sent), 2)
        self.assertEqual(fetch.call_count, 1)

    def test_scan_catches_both_crosses_between_m1_polls(self):
        bot2, telegram2 = self.make_bot(default_granularity="M1", poll_seconds=300,
                                        subscribers_file=self.directory / "s_m1.json")
        bot2.handle_update(self.update("111", "/start"))
        telegram2.sent.clear()
        first = candles([10, 10, 9, 9])
        later = candles([10, 10, 9, 9, 11, 11, 8])
        with patch.object(core, "fetch_candles", side_effect=[first, later, later]) as fetch:
            bot2.scan_once(now=datetime(2026, 1, 1, 0, 4, tzinfo=timezone.utc))
            summary = bot2.scan_once(now=datetime(2026, 1, 1, 0, 8, tzinfo=timezone.utc))
            bot2.scan_once(now=datetime(2026, 1, 1, 0, 9, tzinfo=timezone.utc))
        self.assertIn("2 alert(s) sent", summary)
        self.assertEqual(len(telegram2.sent), 2)
        self.assertIn("BULLISH", telegram2.sent[0][1])
        self.assertIn("BEARISH", telegram2.sent[1][1])
        self.assertIn("00:05 UTC", telegram2.sent[0][1])
        self.assertIn("00:07 UTC", telegram2.sent[1][1])
        self.assertGreaterEqual(fetch.call_args_list[1].kwargs["count"], 7)
        key = bot.checkpoint_key("EUR_USD", "M1", 2, 3)
        self.assertEqual(core.load_state(bot2.config.state_file)[key], later[-1]["time"])

    def test_ema_scan_catches_crosses_and_keeps_sma_checkpoint(self):
        bot2, telegram2 = self.make_bot(default_granularity="M1", poll_seconds=300,
                                        subscribers_file=self.directory / "s_ema.json")
        bot2.handle_update(self.update("111", "/start"))
        bot2.handle_update(self.update("111", "/ma EMA"))
        telegram2.sent.clear()
        first = candles([10, 10, 9, 9])
        later = candles([10, 10, 9, 9, 11, 11, 8])
        with patch.object(core, "fetch_candles", side_effect=[first, later]) as fetch:
            bot2.scan_once(now=datetime(2026, 1, 1, 0, 4, tzinfo=timezone.utc))
            self.assertIn("2 alert(s) sent", bot2.scan_once(now=datetime(2026, 1, 1, 0, 8, tzinfo=timezone.utc)))
        self.assertGreaterEqual(fetch.call_args_list[0].kwargs["count"], 4 * 3 + 2)
        self.assertEqual(["BULLISH" in text for _, text in telegram2.sent], [True, False])
        self.assertTrue(all("EMA crossover" in text for _, text in telegram2.sent))
        state = core.load_state(bot2.config.state_file)
        self.assertIn(bot.checkpoint_key("EUR_USD", "M1", 2, 3, "EMA"), state)
        self.assertNotIn(bot.checkpoint_key("EUR_USD", "M1", 2, 3), state)

    def test_scan_retries_crosses_after_data_failure(self):
        bot2, telegram2 = self.make_bot(default_granularity="M1", poll_seconds=300,
                                        subscribers_file=self.directory / "s_retry.json")
        bot2.handle_update(self.update("111", "/start"))
        telegram2.sent.clear()
        first = candles([10, 10, 9, 9])
        later = candles([10, 10, 9, 9, 11, 11, 8])
        with patch.object(core, "fetch_candles", side_effect=[first, RuntimeError("timeout"), later]):
            bot2.scan_once(now=datetime(2026, 1, 1, 0, 4, tzinfo=timezone.utc))
            self.assertIn("1 failure(s)", bot2.scan_once(now=datetime(2026, 1, 1, 0, 8, tzinfo=timezone.utc)))
            self.assertIn("2 alert(s) sent", bot2.scan_once(now=datetime(2026, 1, 1, 0, 9, tzinfo=timezone.utc)))
        self.assertEqual(len(telegram2.sent), 2)

    def test_scan_fetches_each_distinct_setting(self):
        self.command("111", "/start")
        self.command("222", "/start")
        self.command("222", "/pair GBP_USD")
        self.telegram.sent.clear()  # drop the /start and /pair command replies
        flat = candles([10, 10, 10, 10, 10])
        with patch.object(core, "fetch_candles", return_value=flat) as fetch:
            self.bot.scan_once(now=datetime(2026, 1, 1, 0, 20, tzinfo=timezone.utc))
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual({call.args[0].pair for call in fetch.call_args_list},
                         {"EUR_USD", "GBP_USD"})
        self.assertEqual(self.telegram.sent, [])
        state = core.load_state(self.bot.config.state_file)
        self.assertIn(bot.checkpoint_key("EUR_USD", "M5", 2, 3), state)
        self.assertIn(bot.checkpoint_key("GBP_USD", "M5", 2, 3), state)

    def test_scan_all_six_symbols(self):
        self.command("111", "/start")
        for symbol in ("GBP_USD", "AAPL", "^GSPC", "BRK-B", "BTC-USD"):
            self.command("111", f"/addpair {symbol}")
        self.telegram.sent.clear()
        with patch.object(core, "fetch_candles", return_value=candles([10, 10, 9, 9, 11])) as fetch:
            summary = self.bot.scan_once(now=datetime(2026, 1, 1, 0, 20, tzinfo=timezone.utc))
        self.assertIn("6 setting(s)", summary)
        self.assertEqual(fetch.call_count, 6)
        self.assertEqual(len(self.telegram.sent), 6)
        self.assertTrue(any("^GSPC" in text for _, text in self.telegram.sent))

    def test_scan_groups_pairs_and_ma_type_separately(self):
        self.command("111", "/start")
        self.command("111", "/addpair GBP_USD")
        self.command("222", "/start")
        self.command("222", "/ma EMA")
        self.telegram.sent.clear()
        data = candles([10, 10, 9, 9, 11])
        with patch.object(core, "fetch_candles", return_value=data) as fetch:
            summary = self.bot.scan_once(now=datetime(2026, 1, 1, 0, 20, tzinfo=timezone.utc))
        self.assertIn("3 setting(s)", summary)
        self.assertEqual({(call.args[0].pair, call.args[0].granularity) for call in fetch.call_args_list},
                         {("EUR_USD", "M5"), ("GBP_USD", "M5")})
        self.assertEqual([chat for chat, _ in self.telegram.sent], ["222", "111", "111"])
        self.assertIn("EMA", self.telegram.sent[0][1])
        state = core.load_state(self.bot.config.state_file)
        self.assertIn(bot.checkpoint_key("EUR_USD", "M5", 2, 3, "EMA"), state)
        self.assertIn(bot.checkpoint_key("EUR_USD", "M5", 2, 3), state)
        self.assertIn(bot.checkpoint_key("GBP_USD", "M5", 2, 3), state)

    def test_replay_for_multiple_pairs_uses_selected_ma(self):
        self.command("111", "/start")
        self.command("111", "/addpair BTC_USD")
        self.command("111", "/ma EMA")
        self.telegram.sent.clear()
        with patch.object(core, "fetch_candles", return_value=candles([10, 10, 9, 9, 11, 11, 8])) as fetch:
            self.command("111", "/replay 7")
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual({call.args[0].pair for call in fetch.call_args_list}, {"EUR_USD", "BTC_USD"})
        reply = self.telegram.sent[-1][1]
        self.assertIn("EUR/USD M5 EMA 2/3", reply)
        self.assertIn("BTC/USD M5 EMA 2/3", reply)
        self.assertFalse(self.bot.config.state_file.exists())

    def test_replay_failure_for_one_pair_does_not_block_other_pairs(self):
        self.command("111", "/start")
        self.command("111", "/addpair BTC_USD")
        with patch.object(core, "fetch_candles", side_effect=[RuntimeError("no bars"),
                                                               candles([10, 10, 9, 9, 11])]):
            self.command("111", "/replay 100")
        self.assertIn("EUR/USD: Replay unavailable", self.telegram.sent[-1][1])
        self.assertIn("BTC/USD M5 SMA 2/3", self.telegram.sent[-1][1])

    def test_failed_send_does_not_block_other_subscribers(self):
        self.command("111", "/start")
        self.command("222", "/start")
        self.telegram.fail_for.add("222")
        self.telegram.sent.clear()
        with patch.object(core, "fetch_candles", return_value=candles([10, 10, 9, 9, 11])):
            summary = self.bot.scan_once(now=datetime(2026, 1, 1, 0, 20, tzinfo=timezone.utc))
        self.assertEqual([chat for chat, _ in self.telegram.sent], ["111"])
        self.assertIn("1 failure(s)", summary)

    def test_scan_isolates_failed_group(self):
        self.command("111", "/start")          # EUR_USD M5 2/3
        self.command("222", "/start")
        self.command("222", "/pair GBP_USD")   # second group
        self.telegram.sent.clear()
        good = candles([10, 10, 9, 9, 11])
        with patch.object(core, "fetch_candles", side_effect=[RuntimeError("data down"), good]) as fetch:
            summary = self.bot.scan_once(now=datetime(2026, 1, 1, 0, 20, tzinfo=timezone.utc))
        self.assertIn("1 failure(s)", summary)
        self.assertEqual([chat for chat, _ in self.telegram.sent], ["222"])
        state = core.load_state(self.bot.config.state_file)
        self.assertIn(bot.checkpoint_key("GBP_USD", "M5", 2, 3), state)   # succeeded group advances
        self.assertNotIn(bot.checkpoint_key("EUR_USD", "M5", 2, 3), state)  # failed group retries next cycle

    def test_scan_with_biquote_candles(self):
        bot2, telegram2 = self.make_bot(provider="BIQUOTE",
                                        subscribers_file=self.directory / "s6.json")
        bot2.handle_update(self.update("111", "/start"))
        telegram2.sent.clear()
        bars = [{"openTime": f"2026-01-01T00:{i * 5:02d}:00Z", "close": close,
                 "isOpen": False} for i, close in enumerate([10, 10, 9, 9, 11])]
        payload = {"bars": [{"openTime": "2026-01-01T00:25:00Z", "close": 12,
                             "isOpen": True}] + bars[::-1]}
        with patch.object(core, "request_json", return_value=payload) as request:
            now = datetime(2026, 1, 1, 0, 30, tzinfo=timezone.utc)
            self.assertIn("1 alert(s) sent", bot2.scan_once(now=now))
            self.assertIn("0 alert(s) sent", bot2.scan_once(now=now))
        self.assertEqual(len(telegram2.sent), 1)
        self.assertIn("BULLISH", telegram2.sent[0][1])
        self.assertIn("/api/EURUSD/ohlc?interval=5m&limit=5", request.call_args_list[0].args[0])
        self.assertIn("/api/EURUSD/ohlc?interval=5m&limit=8", request.call_args_list[1].args[0])

    def test_biquote_config_and_period_limit(self):
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "t", "PROVIDER": "BIQUOTE",
                                     "GRANULARITY": "H4"}, clear=True):
            config = bot.BotConfig.from_env()
        self.assertEqual((config.provider, config.default_granularity), ("BIQUOTE", "H4"))
        bot2, telegram2 = self.make_bot(provider="BIQUOTE",
                                        subscribers_file=self.directory / "s5.json")
        bot2.handle_update(self.update("111", "/start"))
        bot2.handle_update(self.update("111", "/periods 9 999"))
        self.assertIn("BIQUOTE", telegram2.sent[-1][1])
        self.assertEqual(bot2.subscribers.snapshot()["111"]["slow"], 3)

    def test_stock_default_can_use_biquote_h4(self):
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "t", "PROVIDER": "BIQUOTE",
                                     "PAIR": "aapl", "GRANULARITY": "H4"}, clear=True):
            config = bot.BotConfig.from_env()
        self.assertEqual((config.default_pair, config.default_granularity), ("AAPL", "H4"))

    def test_timeframe_command_respects_provider(self):
        bot2, telegram2 = self.make_bot(provider="YAHOO",
                                        subscribers_file=self.directory / "s4.json")
        bot2.handle_update(self.update("111", "/start"))
        bot2.handle_update(self.update("111", "/timeframe H4"))
        self.assertIn("YAHOO", telegram2.sent[-1][1])
        self.assertEqual(bot2.subscribers.snapshot()["111"]["granularity"], "M5")
        bot2.handle_update(self.update("111", "/timeframe M1"))
        self.assertEqual(bot2.subscribers.snapshot()["111"]["granularity"], "M1")


if __name__ == "__main__":
    unittest.main()
