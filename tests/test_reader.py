from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from newsbot import http, pipeline
from newsbot.runner import Runner
from newsbot.store import Store
from test_audit import Transport
from test_editorial import StoreCase, iso, judged
from test_event_feed import LAB, LIVE, URL


class Reader(StoreCase):
    def setUp(self):
        super().setUp()
        self.store.kv_set("chat_id", 1)
        self.store.kv_set("bootstrap_done", "yes")
        self.sources = [LAB, {"name":"tools", "type":"rss", "group":"author",
                             "editorial_lane":"practical", "url":"https://tools.example/feed"}]
        self.cfg = dict(LIVE, independent_sources_only=True, learning=True, max_per_day=0,
                        breaking_max_per_day=0)
        self.restart()

    def restart(self):
        self.store.close()
        self.store = Store(self.store.path)
        self.tg = Transport()
        self.tg.edit_text = lambda chat, mid, text, **kw: self.tg.messages.append((chat, text, kw))
        self.runner = Runner(self.tg, self.store, self.sources, self.cfg, verbose=False)

    def command(self, text):
        self.runner.handle_message({"chat":{"id":1}, "text":text})
        return self.tg.messages[-1][1]

    def button(self, label):
        return next(b["callback_data"] for row in self.tg.messages[-1][2]["keyboard"]["inline_keyboard"]
                    for b in row if label in b["text"])

    def tap(self, data, chat=1):
        self.runner.handle_callback({"data":data, "id":"a", "message":{
            "message_id":12, "chat":{"id":chat}, "reply_markup":self.tg.messages[-1][2]["keyboard"]}})

    def test_silent_feed_pages_unjudged_events_without_spending_or_changing_queue(self):
        titles = ["Alpha", "Beta", "Gamma", "Delta", "Epsilon"]
        for title in titles:
            self.add(title)
        self.add("Forbidden", source="x_legacy")
        self.add("Reference", status="signal")
        self.add("OpenAI releases GPT-6.3 Astra")
        self.add("Introducing GPT-6.3 Astra")
        before = self.store.pending()
        self.command("/pause")
        first = self.command("/feed")
        self.assertIn("Astra", first)
        self.assertTrue(self.tg.messages[-1][2]["silent"])
        self.tap(self.button("Дальше"))
        pages = first + self.tg.messages[-1][1]
        for word in titles + ["Astra"]:
            self.assertEqual(pages.count(word), 1)
        self.assertNotIn("Forbidden", pages)
        self.assertNotIn("Reference", pages)
        self.assertEqual(before, self.store.pending())
        self.assertFalse(self.store.last_send_id())

    def collect(self, source, title, url, published):
        body = ("<rss><channel><item><title>%s</title><link>%s</link><pubDate>%s</pubDate>"
                "</item></channel></rss>" % (title, url, published)).encode()
        with patch("newsbot.feeds.fetch", return_value=http.FetchResult(200, body, {})):
            return pipeline.collect(self.store, [source], self.cfg)

    def test_old_practical_source_is_a_dated_idea_only(self):
        old = "2021-01-02T03:04:05+00:00"
        for _ in range(2):
            self.collect(self.sources[1], "How to eval agents", "https://tools.example/eval", old)
        self.collect(self.sources[1], "Future", "https://tools.example/later", iso(-24))
        self.assertFalse(self.store.pending())
        self.restart()
        text = self.command("/ideas")
        self.assertIn("02.01.2021", text)
        self.assertEqual(text.count("How to eval agents"), 1)
        self.assertIn("https://tools.example/eval", text)
        self.assertIn("Проверка", text)
        self.assertIn("ошиб", text)
        self.assertNotIn("Future", text)
        self.assertNotIn("eval agents", self.command("/feed"))
        self.assertEqual(self.runner.maybe_deliver(), 0)

    def test_save_is_strong_once_across_views_and_independent_of_rating(self):
        nid = self.add("New AI model", verdict=judged(8))
        self.send(nid)
        self.command("/last")
        self.tap(self.button("Полезно"))
        good = self.store.weights()["source"]["techcrunch_ai"][0]
        self.assertIn("Напишу пост", str(self.tg.edits[-1]))
        self.command("/feed")
        save = self.button("Напишу пост")
        self.tap(save, chat=9)
        self.assertEqual(self.store.weights()["source"]["techcrunch_ai"][0], good)
        self.tap(save)
        self.tap(save)
        self.restart()
        value, count = self.store.weights()["source"]["techcrunch_ai"]
        self.assertGreater(value, 2 * good)
        self.assertEqual(count, 2)
        self.assertEqual(self.store.item(nid)["feedback"], "good")
        self.assertEqual(self.command("/saved").count("New AI model"), 1)

    def test_save_idea_works_without_training(self):
        self.runner.cfg["learning"] = False
        self.collect(self.sources[1], "Local models", "https://tools.example/local", iso(500))
        self.command("/ideas")
        self.tap(self.button("Напишу пост"))
        self.restart()
        self.assertIn("Local models", self.command("/saved"))
        self.assertEqual(self.store.weights(), {})

    def test_my_topics_toggle_uses_rules_and_translated_titles(self):
        self.command("Больше новостей про агентов")
        self.add("AI agent tools")
        self.add("A formal proof", verdict=judged(8, title_ru="Опубликовано новое доказательство"))
        self.add("Unrelated publication")
        self.command("/feed")
        self.tap(self.button("Мои темы"))
        page = self.tg.messages[-1][1]
        self.assertIn("Опубликовано новое доказательство", page)
        self.assertIn("AI agent tools", page)
        self.assertNotIn("Unrelated", page)
        self.tap(self.button("Все новости"))
        self.assertIn("Unrelated", self.tg.messages[-1][1])

    def test_owner_controls_survive_restart(self):
        self.command("/help")
        self.tap(self.button("Настройки"))
        mute = self.button("2 ч")
        self.tap(mute, chat=2)
        self.assertFalse(self.runner.is_paused())
        self.tap(mute)
        self.assertTrue(self.runner.is_paused())
        self.command("/settings")
        self.tap(self.button("Возобновить"))
        self.assertFalse(self.runner.is_paused())
        self.command("/settings")
        self.tap(self.button("Срочные +"))
        self.tap(self.button("Пауза"))
        self.restart()
        self.assertEqual(self.runner.cfg["breaking_max_per_day"], 1)
        self.assertTrue(self.runner.is_paused())

    def test_event_clock_counts_first_official_evidence_once_and_readiness_before_quota(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        def stamp(seconds):
            return (now - timedelta(seconds=seconds)).isoformat()

        self.add("OpenAI releases GPT-6.3 Astra")
        with patch("newsbot.store.utc_now", return_value=stamp(600)):
            self.collect(LAB, "Introducing GPT-6.3 Astra", URL, stamp(720))
            self.collect(LAB, "Introducing GPT-6.4 Sol", URL+"sol", stamp(660))
        with patch("newsbot.store.utc_now", return_value=stamp(420)):
            self.collect(LAB, "Introducing GPT-6.3 Astra", URL, stamp(720))
            self.command("Про Sol только в дайджест")
            self.assertEqual(self.runner.maybe_deliver(), 0)
        self.restart()
        report = self.command("/coverage")
        self.assertIn("за 5 мин · 1/2", report)
        self.assertIn("подтверждение → готовность 180 с", report)
        self.assertIn("без готовой карточки 1", report)
        self.assertIn("готовы без доставки 1", report)
        self.command("/settings breaking_max_per_day 3")
        self.assertEqual(self.runner.maybe_deliver(), 1)
        self.assertIn("за 5 мин · 1/2", self.command("/status"))
        self.assertIn("готовы без доставки 0", self.command("/coverage"))

    def test_ideas_prioritize_ai_examples_over_routine_releases_and_unrelated_links(self):
        for i, title in enumerate(("Show HN: Sudoku", "Codex v2.3.4-alpha.5", "Build an MCP server")):
            self.collect(self.sources[1], title, "https://tools.example/%d" % i, iso(i+1))
        text = self.command("/ideas")
        self.assertIn("Build an MCP server", text)
        self.assertNotIn("Sudoku", text)
        self.assertNotIn("alpha", text)
        self.tap(self.button("Весь архив"))
        self.assertIn("Sudoku", self.tg.messages[-1][1])

    def test_coverage_counts_unique_stories_and_sightings_for_each_source(self):
        for suffix in ("a", "b"):
            self.collect(LAB, "Introducing GPT-6.3 Astra", URL+suffix, iso(0.5))
        self.collect(self.sources[1], "GPT-6.3 Astra", URL+"a", iso(0.5))
        self.command("/settings breaking_max_per_day 3")
        self.assertEqual(self.runner.maybe_deliver(), 1)
        text = self.command("/coverage")
        self.assertIn("openai_news · 1 · 1", text)
        self.assertIn("tools · 1 · 1", text)
        self.assertIn("за 5 мин · 1/1", text)

    def test_newly_discovered_old_project_keeps_both_dates_and_no_false_release(self):
        item = dict(uid="project", title="Agent project", url="https://github.com/acme/demo",
                    published="2018-01-02T00:00:00+00:00", extra={"discovery_kind":"project"})
        with patch.object(pipeline, "fetch_source", return_value=([item], None, {})):
            pipeline.collect(self.store, [self.sources[1]], self.cfg)
        text = self.command("/feed")
        self.assertIn("02.01.2018", text)
        self.assertIn("найдено", text)
        self.assertIn("нет замеров", self.command("/coverage"))

    def test_only_readiness_after_first_confirmation_counts(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        with patch("newsbot.store.utc_now", return_value=iso(1)):
            self.add("OpenAI releases GPT-6.3 Astra", verdict=judged(8))
            tip = self.add("Introducing GPT-6.4 Sol", source="hn_new", group="community", verdict=judged(8))
            self.store.set_url(tip, URL+"sol")
            self.send(self.add("OpenAI releases GPT-6.5", verdict=judged(8)))
            self.runner.maybe_deliver()
        with patch("newsbot.store.utc_now", return_value=(now - timedelta(seconds=1800)).isoformat()):
            self.collect(LAB, "Introducing GPT-6.3 Astra", URL, iso(1))
            self.collect(LAB, "Introducing GPT-6.4 Sol", URL+"sol", iso(1))
            self.collect(LAB, "Introducing GPT-6.5", URL+"next", iso(1))
        with patch("newsbot.store.utc_now", return_value=(now - timedelta(seconds=1620)).isoformat()):
            self.runner.maybe_deliver()
        report = self.command("/coverage")
        self.assertIn("за 5 мин · 2/2", report)
        self.assertIn("подтверждение → готовность 180 с (n=2)", report)
        self.assertIn("доставлены до подтверждения 1", report)

    def test_two_prices_at_one_url_keep_separate_bookmarks_and_coverage(self):
        from newsbot.pricing import changes
        source = dict(name="prices", product="Plans", url="https://example.com/prices")
        changes(self.store, source, {"One":"$5", "Two":"$10"})
        changes(self.store, source, {"One":"$6", "Two":"$11"})
        feed = self.command("/feed")
        self.assertIn("$6", feed)
        self.assertIn("$11", feed)
        self.tap(self.button("1 · Напишу"))
        self.assertIn("prices · 2 · 0 · 0 · 0 · 1", self.command("/coverage"))
        self.command("/feed")
        self.tap(self.button("2 · Напишу"))
        self.assertEqual(self.command("/saved").count("Plans"), 2)

    def test_resolved_link_and_idea_do_not_repeat_training_after_restart(self):
        nid = self.add("AI model", verdict=judged(8))
        self.store.set_url(nid, "https://news.google.com/articles/123")
        self.collect(self.sources[1], "AI model", "https://news.google.com/articles/123", iso())
        self.command("/ideas")
        idea = self.button("Напишу")
        self.command("/feed")
        save = self.button("Напишу")
        self.tap(save)
        weights = self.store.weights()
        original = "https://example.com/model"
        with patch("newsbot.http.google_news_url", return_value=original):
            pipeline.resolve_article_link(self.store, self.store.item(nid))
        self.collect(self.sources[1], "AI model", original, iso())
        self.restart()
        self.command("/ideas")
        self.tap(self.button("Напишу"))
        self.tap(save)
        self.tap(idea)
        self.assertEqual(self.store.weights(), weights)
        self.assertEqual(self.command("/saved").count("AI model"), 1)
        self.assertIn(original, self.command("/saved"))

    def test_resolved_link_returning_with_new_guid_does_not_retrain(self):
        from newsbot import reader
        redirect = "https://news.google.com/articles/123"
        first = self.add("AI model")
        self.store.set_url(first, redirect)
        reader.save(self.store, self.sources, self.cfg, first)
        weights = self.store.weights()
        self.store.set_url(first, "https://example.com/model")
        second = self.add("Another title")
        self.store.set_url(second, redirect)
        self.restart()
        reader.save(self.store, self.sources, self.cfg, second)
        self.assertEqual(self.store.weights(), weights)
        self.assertNotIn(redirect, self.command("/saved"))

    def test_ideas_suggest_specific_experiments(self):
        self.collect(self.sources[1], "OpenAI Cookbook: Audio diarization", "https://github.com/x/a", iso())
        self.collect(self.sources[1], "Rolling out AI agents at Uber", "https://tools.example/case", iso(2))
        text = self.command("/ideas")
        self.assertIn("говорящих", text)
        self.assertIn("внедрения", text)

    def test_owner_can_remove_and_restore_without_retraining(self):
        self.add("AI model")
        self.command("/feed")
        save = self.button("Напишу")
        self.tap(save)
        weights = self.store.weights()
        self.command("/saved")
        remove = self.button("Убрать")
        self.tap(remove, chat=9)
        self.assertIn("AI model", self.command("/saved"))
        self.tap(remove)
        self.restart()
        self.assertNotIn("AI model", self.command("/saved"))
        self.tap(save)
        self.assertIn("AI model", self.command("/saved"))
        self.assertEqual(self.store.weights(), weights)

    def test_recent_growth_is_browsable_even_after_first_discovery_ages_out(self):
        item = dict(uid="gh", title="Agent tool", url="https://github.com/acme/tool",
                    source="gh", published=iso(800), extra={"discovery_kind":"project", "points":10})
        source = dict(name="gh", type="github_rising")
        with patch("newsbot.store.utc_now", return_value=iso(100)):
            self.store.observed_item(item, source)
            self.store.add_item(item)
        self.store.observed_item(item, source, now=iso(2))
        self.store.observed_item(dict(item, extra={"discovery_kind":"project","points":45}), source)
        text = self.command("/feed")
        self.assertIn("Agent tool", text)
        self.assertIn("рост", text)

    def test_calendar_dates_never_invent_publication_times_or_second_delays(self):
        day = datetime.now(timezone.utc).date()
        item = dict(uid="day", title="Introducing GPT-6.3 Astra", url=URL,
                    published=day.isoformat()+"T00:00:00+00:00", extra={"date_precision":"day"})
        cfg = dict(self.cfg, max_age_hours=24)
        with patch.object(pipeline, "fetch_source", return_value=([item], None, {})):
            pipeline.collect(self.store, [dict(LAB, editorial_lane="practical")], cfg)
        for command in ("/feed", "/ideas"):
            text = self.command(command)
            self.assertIn(day.strftime("%d.%m.%Y"), text)
            self.assertNotIn("08:00", text)
        self.assertIn("публикация → подтверждение · нет данных", self.command("/coverage"))

    def test_only_ordinary_pushes_are_silent_by_default_and_sound_persists(self):
        self.command("/settings max_per_day 3")
        self.add("AI model", verdict=judged(8))
        self.assertEqual(self.runner.maybe_deliver(), 1)
        self.assertTrue(self.tg.messages[-1][2]["silent"])
        self.command("/settings")
        self.tap(self.button("Включить звук"))
        self.restart()
        self.store.kv_set("next_ordinary_check", 0)
        self.add("Developer tools", verdict=judged(8))
        self.assertEqual(self.runner.maybe_deliver(), 1)
        self.assertFalse(self.tg.messages[-1][2]["silent"])
        self.command("/settings")
        self.tap(self.button("Выключить звук"))
        self.command("/settings breaking_max_per_day 3")
        self.add("Cloud services", verdict=judged(10))
        self.assertEqual(self.runner.maybe_deliver(), 1)
        self.assertFalse(self.tg.messages[-1][2]["silent"])
