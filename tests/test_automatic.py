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

    def test_digest_checks_original_publication_before_sending(self):
        old = self.add("Anthropic IPO", source="gnews_ai_en", verdict=judged(8))
        new = self.add("New AI model", source="gnews_ai_ru", verdict=judged(8))
        self.store.reserve_digest([self.store.item(old), self.store.item(new)], "today")
        now = datetime.now(timezone.utc).isoformat()
        pages = ['<script type="application/ld+json">{"@type":"NewsArticle","url":"https://example.com/1",'
                 '"datePublished":"2020-11-19T00:44:00Z","dateModified":"%s"}</script>' % now,
                 '<meta content="%s" property="article:published_time">' % now]
        with patch("newsbot.http.publisher_html", side_effect=pages):
            self.assertEqual(self.runner.send_reserved(), 1)
        self.assertIn("New AI model", self.tg.messages[0][1])
        self.assertEqual(self.store.item(old)["status"], "stale")

    def test_evening_skips_resubmitted_hn_article_and_unverified_news(self):
        self.add("Rackspace shuts down Spot", source="hn_new", verdict=judged(8))
        self.add("Unknown date", source="gnews_ai_en", verdict=judged(8))
        self.add("Show HN: Audio assistant", source="hn_show", verdict=judged(8))
        with patch("newsbot.http.publisher_html", side_effect=[
                '<meta property="article:published_time" content="2020-11-24T16:37:30-05:00">', ""]):
            self.evening()
        text = self.tg.messages[0][1]
        self.assertIn("Audio assistant", text)
        self.assertNotIn("Rackspace", text)
        self.assertNotIn("Unknown date", text)

    def test_recommended_story_cannot_supply_missing_publication_date(self):
        nid = self.add("Rackspace Spot", source="hn_new", verdict=judged(8))
        self.store.reserve_digest([self.store.item(nid)], kind="news")
        graph = [{"@type": "NewsArticle", "url": self.store.item(nid)["url"]},
                 {"@type": "NewsArticle", "url": "https://example.com/other",
                  "datePublished": datetime.now(timezone.utc).isoformat()}]
        page = '<script type="application/ld+json">%s</script>' % json.dumps({"@graph": graph})
        with patch("newsbot.http.publisher_html", return_value=page):
            self.assertEqual(self.runner.send_reserved(), 0)
        self.assertFalse(self.tg.messages)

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

    def test_explicit_invalid_roundup_retries_without_external_buttons(self):
        from newsbot.telegram import InvalidCard
        first = self.add("New workshop", verdict=judged(8))
        self.store.set_url(first, "https://example.com/" + "a"*500)
        self.add("Local models", verdict=judged(7))
        send = self.tg.send_message
        def transport(*args, **kwargs):
            if any("url" in b for row in kwargs["keyboard"]["inline_keyboard"] for b in row):
                raise InvalidCard("BUTTON_URL_INVALID")
            return send(*args, **kwargs)
        self.tg.send_message = transport
        self.evening()
        self.assertEqual(len(self.tg.messages), 1)
        self.assertIn("Local models", self.tg.messages[0][1])
        self.assertIn("https://example.com/", self.tg.messages[0][1])
        self.assertEqual(len(self.store.sent_since(1)), 2)

    def test_expanded_repeat_window_reaches_both_checks(self):
        from newsbot import pipeline, llm
        for n in range(65):
            self.send(self.add("Workshop number %d" % n), kind="news")
        recent = pipeline.recent_sent(self.store, self.cfg)
        with self.subTest("local"):
            self.assertEqual(len(recent), 65)
        editor = llm.DeepSeek(store=self.store, api_key="offline")
        with patch.object(editor, "_chat", return_value=('{"duplicate_of":61}', 1, 1)) as wire:
            sample = [{"title":"Topic %d" % i} for i in range(65)]
            self.assertEqual(editor.same_story({"title":"Other"}, {}, sample), 60)
            self.assertIn("65. Topic 64", wire.call_args.args[0][1]["content"])

    def test_idea_setting_cannot_exceed_four(self):
        self.runner.handle_message({"chat":{"id":1}, "text":"/settings ideas_per_day 12"})
        self.assertEqual(self.runner.cfg["ideas_per_day"], 4)

    def test_long_telegram_400_description_retries_as_compact_roundup(self):
        import io
        from urllib.error import HTTPError
        from newsbot.telegram import Telegram
        self.runner.tg = Telegram("offline")
        nid = self.add("New workshop", verdict=judged(8))
        self.store.set_url(nid, "https://example.com/" + "a"*500)
        detail = "inline keyboard button URL '" + "x"*500 + "' is invalid: Wrong HTTP URL"
        failure = HTTPError("https://example.com", 400, "", {}, io.BytesIO(
            json.dumps({"ok": False, "description": detail}).encode()))
        with patch("urllib.request.urlopen", side_effect=[failure, io.BytesIO(b'{"ok":true,"result":{}}')]) as wire:
            self.evening()
        self.assertEqual(wire.call_count, 2)
        self.assertEqual(len(self.store.sent_since(1)), 1)

    def test_publication_age_limits_all_new_and_previously_queued_cards(self):
        from test_editorial import iso
        for kind in ("discovery", "interest_growth"):
            nid = self.case("AI agents for " + kind, hours_ago=13)
            extra = dict(max_age_hours=48, freshness_basis=kind, freshness_at=iso())
            self.store.db.execute("UPDATE items SET extra=? WHERE nid=?", (json.dumps(extra), nid))
        self.store.db.commit()
        self.store.reserve_digest([self.store.item(nid)])
        self.restart()
        self.assertEqual(self.runner.send_digest(), 0)
        self.add("New model rollout", hours_ago=12.1, verdict=judged(10))
        self.add("GPT programming guide", hours_ago=13, verdict=judged(8))
        self.assertEqual(self.runner.maybe_deliver(), 0)
        self.evening()
        self.assertEqual(self.runner.send_digest(), 0)
        self.assertFalse(self.tg.messages)
        self.case("Audio diarization for AI agents", hours_ago=11.9)
        self.assertEqual(self.runner.maybe_deliver(), 1)

    def test_expired_selection_is_not_sent_by_legacy_transport(self):
        from newsbot import pipeline
        nid = self.add("New model rollout", hours_ago=13, verdict=judged(10))
        batch = [(10, True, self.store.item(nid))]
        self.assertEqual(pipeline.deliver(self.tg, self.store, 1, batch, self.cfg), 0)
        self.assertFalse(self.tg.messages)
