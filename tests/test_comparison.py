from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from newsbot import http, preferences
from newsbot.runner import Runner
from test_editorial import StoreCase, judged, iso
from test_audit import Transport


class Comparison(StoreCase):
    def setUp(self):
        super().setUp()
        self.tg = Transport()
        self.store.kv_set("chat_id", 1)
        self.store.kv_set("bootstrap_done", 1)
        self.runner = Runner(self.tg, self.store, [], {"comparison_channels":["sample"], "owner_channel":"myblog"},
                             verbose=False)

    def message(self, text, **kw):
        self.runner.handle_message({"chat":{"id":1}, "text":text, **kw})
        return self.tg.messages[-1][1]

    def test_forwarded_caption_compares_exact_link_and_never_becomes_a_preference(self):
        self.add("New AI agent tool", verdict=judged(4), status="rejected")
        post = {"forward_origin":{"type":"channel", "chat":{"username":"sample"}, "message_id":12,
                                  "date":int(datetime.now(timezone.utc).timestamp())-70},
                "caption":"Больше инвестиций", "caption_entities":[{"type":"text_link",
                        "url":"https://example.com/1?utm_source=sample"}]}
        for _ in range(2):
            self.assertIn("редактор", self.message("", **post))
        self.assertIn("https://t.me/sample/12", self.message("/weekly"))
        self.assertIn("Ссылок · 1", self.message("/weekly"))
        self.message("/pause", forward_origin=post["forward_origin"])
        self.assertFalse(self.runner.is_paused())
        self.assertFalse(preferences.rules(self.store))
        self.assertFalse(self.store.pending())

    def test_public_links_only_compared_by_time_with_owner_reported_separately(self):
        from newsbot import comparison
        nid = self.add("AI coding", verdict=judged(8))
        with patch("newsbot.store.utc_now", return_value=iso(2)):
            self.send(nid)
        def preview(url, **kw):
            name = url.rsplit("/", 1)[-1]
            page = f'''<div class="tgme_widget_message " data-post="{name}/23">
            <div class="tgme_widget_message_text js-message_text">Private prose
            <a href="https://example.com/1?utm_campaign=x">link</a></div>
            <time datetime="{iso(1)}"></time></div></section>'''
            return http.FetchResult(200, page.encode(), {})
        with patch.object(http, "fetch", side_effect=preview):
            for _ in range(2):
                comparison.poll(self.store, self.runner.cfg)
        text = self.message("/weekly")
        self.assertIn("доставлено 1 · раньше 1", text)
        self.assertIn("Свой канал · ссылок 1 · доставлено до поста 1", text)
        self.assertIn("Медиана опережения · 60 мин", text)
        self.assertNotIn("Private prose", text)
        self.assertFalse(self.store.pending())
        self.assertFalse(preferences.rules(self.store))
        self.assertFalse(self.store.source_health())

    def test_link_feedback_is_explicit_and_undoable(self):
        self.add("AI coding agents", source="author")
        self.message("https://example.com/1")
        self.assertFalse(preferences.rules(self.store))
        keyboard = self.tg.messages[-1][2]["keyboard"]["inline_keyboard"]
        data = keyboard[0][0]["callback_data"]
        for chat in (2,1,1):
            self.runner.handle_callback({"data":data, "id":"a", "message":{"chat":{"id":chat}}})
        rules = preferences.rules(self.store)
        self.assertEqual(len(rules),1)
        self.assertEqual(preferences.priority(rules, {"title":"Agent context"}), "more")
        self.message("/undo")
        self.assertFalse(preferences.rules(self.store))

    def test_weekly_summary_pause_and_uncertain_send_do_not_duplicate(self):
        self.store.kv_set("comparison_updated", iso())
        self.store.kv_set("weekly_due", iso(2))
        self.message("/pause")
        self.runner.weekly_report()
        self.assertEqual(len(self.tg.messages), 1)
        self.message("/resume")
        self.tg.fail = True
        with self.assertRaises(RuntimeError):
            self.runner.weekly_report()
        self.tg.fail = False
        Runner(self.tg, self.store, [], self.runner.cfg, verbose=False).weekly_report()
        self.assertEqual(len(self.tg.messages), 2)
        self.assertIn("Сверка за 7 дней", self.message("/weekly"))

    def test_failed_comparison_shows_issue_without_touching_source_health(self):
        from newsbot import comparison
        with patch.object(http, "fetch", return_value=http.FetchResult(429, b"", {})):
            comparison.poll(self.store, self.runner.cfg)
        self.assertIn("Не удалось проверить", self.message("/weekly"))
        self.assertFalse(self.store.source_health())

    def test_posts_without_links_affect_only_weekly_topic_counts(self):
        from newsbot import comparison
        self.send(self.add("AI coding agents"))
        def preview(url, **kw):
            name = url.rsplit("/", 1)[-1]
            page = f'''<div class="tgme_widget_message " data-post="{name}/7">
                <div class="tgme_widget_message_text js-message_text">Агенты для видео. Частный текст</div>
                <time datetime="{iso(1)}"></time></div></section>'''
            return http.FetchResult(200, page.encode(), {})
        with patch.object(http, "fetch", side_effect=preview):
            for _ in range(2):
                comparison.poll(self.store, self.runner.cfg)
        text = self.message("/weekly")
        self.assertIn("Агенты · 1 · 1 · 1 · 1", text)
        self.assertIn("Видео · 1 · 1 · 1 · 0", text)
        self.assertNotIn("Частный текст", "".join(self.store.db.iterdump()))
        self.assertFalse(preferences.rules(self.store))
        self.assertFalse(self.store.pending())
        self.assertTrue(all(len(m[1].encode("utf-16-le")) <= 8192 for m in self.tg.messages))

    def test_post_link_uses_local_index_only_and_unknown_post_requests_a_forward(self):
        self.add("AI coding agents", status="expired")
        self.message("https://example.com/1", forward_origin={"type":"channel", "chat":{"username":"sample"},
                       "message_id":12, "date":int(datetime.now(timezone.utc).timestamp())-60})
        with patch.object(http, "fetch", side_effect=AssertionError("unexpected network")):
            self.assertIn("истекло ожидание", self.message("https://t.me/sample/12?single"))
            self.assertIn("Перешли", self.message("https://t.me/other/888"))
        self.assertFalse(preferences.rules(self.store))

    def test_long_report_splits_at_complete_lines(self):
        from newsbot import comparison
        for index in range(120):
            comparison.record(self.store, "channel_%d" % index, 1, iso(1),
                              ["https://example.org/%d" % index], "reference")
        self.message("/weekly")
        self.assertGreater(len(self.tg.messages), 1)
        for _, body, _ in self.tg.messages:
            self.assertLessEqual(len(body.encode("utf-16-le")), 8192)
            self.assertEqual(body.count("<a "), body.count("</a>"))

    def test_ready_timestamp_does_not_hide_final_status(self):
        nid = self.add("AI coding agents", verdict=judged(8))
        self.store.record_ready([self.store.item(nid)])
        for status, expected in (("expired", "истекло ожидание"), ("duplicate", "повтором"),
                                 ("digest_sending", "ждёт подтверждения")):
            self.store.mark(nid, status)
            self.assertIn(expected, self.message("https://example.com/1"))

    def test_old_forwards_diagnosed_without_retention_when_polling_disabled(self):
        self.runner.cfg = {}
        self.add("AI coding agents", status="expired")
        stamp = int(datetime.now(timezone.utc).timestamp()) - 9 * 86400
        origin = {"type":"channel", "chat":{"username":"sample"}, "message_id":21, "date":stamp}
        self.assertIn("истекло ожидание", self.message("https://example.com/1", forward_origin=origin))
        self.assertIn("Перешли", self.message("https://t.me/sample/21"))
        with self.store.db:
            self.store.db.execute("INSERT INTO comparison_links VALUES (?,?,?,?,?)",
                                  ("sample", 22, iso(170), "https://example.com/1", "forward"))
        self.runner.weekly_report()
        self.assertFalse(self.store.db.execute("SELECT * FROM comparison_links").fetchall())

    def test_partial_poll_and_manual_forward_do_not_skip_missing_page(self):
        from newsbot import comparison
        cfg = {"comparison_channels":["sample"]}
        def preview(numbers):
            posts = [f'<div data-post="sample/{n}"><time datetime="{iso(1)}"></time></div>'
                     for n in numbers]
            return http.FetchResult(200, "".join(posts).encode(), {})
        first = preview(range(11, 21))
        results = [first, http.FetchResult(429, b"", {}), first, preview([10]), first]
        with patch.object(http, "fetch", side_effect=results) as fetch:
            comparison.poll(self.store, cfg)
            self.assertIn("Не удалось проверить", self.message("/weekly"))
            comparison.record(self.store, "sample", 21, iso(), ["https://example.org"], "forward")
            comparison.poll(self.store, cfg)
            self.assertIn("своего канала 12", self.message("/weekly"))
            comparison.poll(self.store, cfg)
            self.assertEqual(fetch.call_count, 5)
