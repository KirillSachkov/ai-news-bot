import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from newsbot.runner import Runner
from newsbot.store import Store
from test_audit import Transport
from test_editorial import StoreCase, judged


class Automatic(StoreCase):
    def setUp(self):
        super().setUp()
        self.cfg = json.loads((Path(__file__).resolve().parents[1] / "config.json").read_text())
        self.sources = [dict(name="tools", group="author", editorial_lane="practical")]
        self.store.kv_set("bootstrap_done", "yes")
        self.store.kv_set("chat_id", 1)
        self.tg = Transport()
        self.restart()

    def restart(self):
        self.store.close()
        self.store = Store(self.store.path)
        self.runner = Runner(self.tg, self.store, self.sources, self.cfg, verbose=False)

    def case(self, name="Audio diarization for AI agents", **kwargs):
        return self.add(name, source="tools", group="author", verdict=judged(8, rubric="tool"), **kwargs)

    def test_practical_card_without_command_or_normal_slot(self):
        self.store.kv_set("next_ordinary_check", 9999999999)
        self.case()
        self.assertEqual(self.runner.maybe_deliver(), 1)
        _, text, options = self.tg.messages[0]
        self.assertIn("Идея для поста", text)
        self.assertIn("говорящих", text)
        self.assertIn("https://example.com/", text)
        self.assertTrue(options["silent"])
        self.restart()
        self.assertEqual(self.runner.maybe_deliver(), 0)

    def evening(self, hour=20):
        with patch("newsbot.runner.datetime", wraps=datetime) as clock:
            clock.now.side_effect = lambda tz: datetime(2026, 12, 12, hour-8, tzinfo=timezone.utc).astimezone(tz)
            self.runner.scheduled_digest()

    def test_evening_is_one_silent_message_after_daily_news_quota_across_restart(self):
        self.runner.cfg["max_per_day"] = 1
        self.send(self.add("Previously delivered"), kind="news")
        self.add("AI model Alpha", verdict=judged(8))
        self.add("Desktop editor for developers", verdict=judged(7))
        self.add("Expired service", hours_ago=90, verdict=judged(8))
        self.evening(19)
        self.assertFalse(self.tg.messages)
        self.evening()
        self.assertEqual(len(self.tg.messages), 1)
        _, text, options = self.tg.messages[0]
        self.assertIn("Вечерняя подборка", text)
        self.assertIn("Alpha", text)
        self.assertIn("Desktop editor", text)
        self.assertNotIn("Expired", text)
        self.assertNotIn("Previously", text)
        self.assertTrue(options["silent"])
        self.assertEqual(len(options["keyboard"]["inline_keyboard"]), 2)
        self.restart()
        self.add("Another release", verdict=judged(8))
        self.evening(21)
        self.assertEqual(len(self.tg.messages), 1)

    def test_owner_can_disable_both_and_move_evening_without_restart(self):
        for command in ("ideas_per_day 0", "evening_items 0", "evening_hour 21"):
            self.runner.handle_message({"chat":{"id":1}, "text":"/settings " + command})
        self.assertIn("UTC+8", self.tg.messages[-1][1])
        self.restart()
        self.store.kv_set("next_ordinary_check", 9999999999)
        self.case()
        self.assertEqual(self.runner.maybe_deliver(), 0)
        self.evening(22)
        self.assertEqual(len(self.tg.messages), 3)
        self.runner.handle_message({"chat":{"id":1}, "text":"/settings evening_items 2"})
        self.evening(20)
        self.assertEqual(len(self.tg.messages), 4)
        self.evening(21)
        self.assertEqual(len(self.tg.messages), 5)

    def test_evening_unknown_attempt_waits_for_confirmation_after_restart(self):
        for title in ("Claude tools", "Image rendering comparison"):
            self.add(title, verdict=judged(8))
        self.store.kv_set("paused", 1)
        self.evening()
        self.store.kv_set("paused", 0)
        self.tg.fail = True
        with self.assertRaises(RuntimeError):
            self.evening()
        self.tg.fail = False
        self.restart()
        self.evening()
        self.assertEqual(self.runner.maybe_deliver(), 0)
        self.assertFalse(self.tg.messages)
        self.runner.handle_message({"chat":{"id":1}, "text":"/delivery received"})
        self.evening()
        self.assertEqual(len(self.tg.messages), 1)
        self.assertEqual(len(self.store.sent_since(1)), 2)

    def test_empty_evening_never_sends_and_urgent_has_priority(self):
        self.evening()
        self.assertFalse(self.tg.messages)
        self.case()
        self.add("New release", verdict=judged(10))
        self.assertEqual(self.runner.maybe_deliver(), 1)
        self.assertIn("New release", self.tg.messages[0][1])
        self.assertFalse(self.tg.messages[0][2]["silent"])

    def test_case_hourly_spacing_and_daily_quota_survive_restart(self):
        self.store.kv_set("next_ordinary_check", 9999999999)
        self.case()
        self.assertEqual(self.runner.maybe_deliver(), 1)
        self.restart()
        self.case("Build a local LLM evaluator")
        self.assertEqual(self.runner.maybe_deliver(), 0)
        self.runner.cfg["ideas_per_day"] = 1
        self.store.db.execute("UPDATE sends SET ts=?", ((datetime.now(timezone.utc)-timedelta(hours=2)).isoformat(),))
        self.store.db.commit()
        self.assertEqual(self.runner.maybe_deliver(), 0)

    def test_auto_case_requires_current_approval_and_never_uses_archive_or_stale_copy(self):
        self.store.kv_set("next_ordinary_check", 9999999999)
        self.case(hours_ago=90)
        self.add("Build AI workflows", source="tools", verdict=judged(7, verdict="skip"))
        self.assertEqual(self.runner.maybe_deliver(), 0)
        self.evening()
        self.assertFalse(self.tg.messages)

    def test_case_does_not_consume_due_ordinary_check(self):
        self.case()
        self.add("Routine publication", verdict=judged(8))
        self.assertEqual(self.runner.maybe_deliver(), 1)
        self.assertEqual(self.runner.maybe_deliver(), 1)
        self.assertIn("Routine publication", self.tg.messages[-1][1])
