from unittest.mock import patch

from newsbot import pipeline
from test_editorial import CFG, FakeJudge, StoreCase, iso, judged

HN = {"name":"hn_new", "group":"community", "type":"hn_front_page"}
LAB = {"name":"openai_news", "group":"ai_lab", "type":"rss", "official":True,
       "url":"https://openai.com/news/rss.xml"}
MEDIA = {"name":"decoder", "group":"media", "type":"rss"}
URL = "https://openai.com/index/introducing-gpt-6-3-astra/"
LIVE = dict(CFG, ordinary_interval_seconds=600, official_fallback=True, llm_delay_seconds=0)


class EventFeed(StoreCase):
    def collect(self, source, title, url=URL, summary="", published=None):
        item = dict(uid=source["name"] + url, title=title, url=url, summary=summary,
                    published=iso() if published is None else published)
        with patch.object(pipeline, "fetch_source", return_value=([item], None, {})):
            pipeline.collect(self.store, [source], LIVE)

    def test_publisher_replaces_tip_and_shares_release_with_media_only(self):
        self.collect(HN, "GPT-6.3 Astra")
        tip = self.store.pending()[0]["nid"]
        pipeline.set_verdict(self.store, tip, judged(1))
        self.store.mark(tip, "rejected")
        self.collect(MEDIA, "OpenAI launches GPT-6.3 Astra with faster coding", "https://decoder.test/1")
        self.collect(LAB, "Introducing GPT‑6.3 Astra", summary="Our latest model is available today.")
        primary = self.store.item(tip)
        self.assertEqual(primary["source"], "openai_news")
        self.assertIsNone(pipeline.get_verdict(self.store, tip))
        self.assertEqual(len({r["story_id"] for r in self.store.pending()}), 1)
        for i, title in enumerate(("Introducing GPT-6.3 Astra Pro", "Introducing GPT-6.4 Astra",
                                   "How to use GPT-6.3 Astra", "Rumor: OpenAI launches GPT-6.3 Astra",
                                   "GPT-6.3 Astra outage", "GPT-6.3 Astra outage resolved")):
            self.collect(MEDIA, title, "https://decoder.test/next%d" % i)
        self.assertEqual(len({r["story_id"] for r in self.store.pending()}), 7)

    def test_exhausted_editor_still_delivers_primary_once_and_respects_settings(self):
        import json
        from pathlib import Path
        from newsbot.runner import Runner
        from test_audit import Transport
        cfg = json.loads((Path(__file__).resolve().parents[1] / "config.json").read_text())
        self.store.kv_set("bootstrap_done", "yes")
        self.store.kv_set("chat_id", 1)
        self.store.kv_set("next_ordinary_check", 9999999999)
        for i in range(2):
            self.send(self.add("Previous alert %s" % i), kind="breaking")
        self.collect(HN, "GPT-6.3 Astra")
        self.collect(LAB, "Introducing GPT‑6.3 Astra")
        self.collect(MEDIA, "OpenAI launches GPT-6.3 Astra", "https://decoder.test/1")
        judge = FakeJudge(error="editor budget exhausted")
        sources = [HN, LAB, MEDIA]
        pipeline.rerank_pending(self.store, sources, cfg, judge, fast=True)
        self.assertEqual(list(judge.judged), ["Introducing GPT‑6.3 Astra"])
        runner = Runner(Transport(), self.store, sources, cfg, judge)
        self.store.kv_set("paused", 1)
        self.assertEqual(runner.maybe_deliver(), 0)
        self.store.kv_set("paused", 0)
        self.store.kv_set("delivery_settings", '{"breaking_max_per_day":2}')
        self.assertEqual(Runner(Transport(), self.store, sources, cfg, judge).maybe_deliver(), 0)
        self.store.kv_set("delivery_settings", '{}')
        self.assertEqual(runner.maybe_deliver(), 1)
        text = runner.tg.messages[0][1]
        self.assertIn("GPT-6.3 Astra", text)
        self.assertIn(URL, text)
        self.assertIn("представ", text.lower())
        self.assertEqual(runner.maybe_deliver(), 0)

    def test_only_confirmed_changes_enter_fast_lane_without_editor(self):
        for i, title in enumerate(("Introducing GPT-6.2 Sol", "Introducing Claude Fable 5",
                                   "Introducing Claude Mythos 5", "Introducing GPT-6.2 Sol and GPT-6.3 Astra",
                                   "Codex: Increased usage limits for Plus subscribers",
                                   "GPT-6.3 Astra is now available to all users",
                                   "How to increase usage limits", "GPT-7 may be released",
                                   "Introducing GPT-6.4 next year", "Rumor: Introducing Claude Fable 6",
                                   "GPT-6.2 Sol outage resolved")):
            self.collect(LAB, title, URL + str(i))
        self.collect(LAB, "Introducing GPT-8", URL + "undated", published="")
        self.collect(LAB, "Introducing GPT-9", "https://openai.com.example.com/bad")
        self.collect(HN, "GPT-6.2 Sol", URL + "0")
        pipeline.rerank_pending(self.store, [LAB, HN], LIVE)
        picked = []
        while True:
            result = pipeline.select_due(self.store, [LAB, HN], dict(LIVE, breaking_max_per_hour=10,
                                         breaking_max_per_day=10), ordinary=False)
            if not result:
                break
            _, breaking, row = result[0]
            self.assertTrue(breaking)
            picked.append(row["url"])
            self.send(row["nid"], kind="breaking")
        self.assertCountEqual(picked, [URL + str(i) for i in range(6)])

    def test_practical_slots_cover_unique_stories_even_when_editor_skips_first(self):
        for i in range(3):
            self.add("OpenAI releases GPT-6.3 Astra", source="tools")
        self.add("Show HN: local CSV cleanup", source="tools")
        judge = FakeJudge()
        cfg = dict(LIVE, llm_min_heuristic=99, practical_min_heuristic=0, practical_llm_slots=2)
        pipeline.rerank_pending(self.store, [{"name":"tools", "editorial_lane":"practical"}], cfg, judge)
        self.assertCountEqual(judge.judged.elements(), ["OpenAI releases GPT-6.3 Astra",
                                                       "Show HN: local CSV cleanup"])

    def test_budget_exhausted_during_repeat_still_checks_known_repeats_and_preferences(self):
        from newsbot import preferences
        from newsbot.llm import LLMError
        self.send(self.add("Unrelated vendor acquired"))
        self.collect(LAB, "Introducing GPT-6.3 Astra")
        nid = self.store.pending()[0]["nid"]
        pipeline.set_verdict(self.store, nid, judged(8, title_ru="Представлена новая модель GPT-6.3 Astra",
                             summary_ru="Компания опубликовала анонс новой модели."))
        editor = FakeJudge()
        with patch.object(editor, "same_story", side_effect=LLMError("editor budget exhausted")):
            pipeline.rerank_pending(self.store, [LAB], LIVE, editor, fast=True)
        def alerts():
            return pipeline.select_due(self.store, [LAB], LIVE, llm=editor, ordinary=False, dry=True)
        self.assertEqual(len(alerts()), 1)
        preferences.save(self.store, "Про GPT только в дайджест")
        self.assertFalse(alerts())
        preferences.undo(self.store)
        pipeline.save_repeat_state(self.store, nid, self.store.last_send_id(), 1)
        self.assertFalse(alerts())

    def test_primary_announcement_survives_backlog_and_outranks_other_carrier(self):
        self.collect(LAB, "Introducing GPT-6.3 Astra")
        self.add("OpenAI launches GPT-6.3 Astra", verdict=judged(10))
        self.add("Fresh unrelated items")
        cfg = dict(LIVE, pending_scan_limit=1)
        editor = FakeJudge(error="editor budget exhausted")
        pipeline.rerank_pending(self.store, [LAB], cfg, editor, fast=True)
        self.assertEqual(list(editor.judged), ["Introducing GPT-6.3 Astra"])
        chosen = pipeline.select_due(self.store, [LAB], cfg, llm=editor, ordinary=False)
        self.assertEqual([row["url"] for _, _, row in chosen], [URL])

    def test_denied_retry_cannot_clear_a_failed_repeat_check_even_after_another_send(self):
        import io
        import urllib.error
        from newsbot import llm
        with patch.dict("os.environ", {"LLM_PROVIDER":"aitunnel", "AITUNNEL_API_KEY":"test"}, clear=True):
            editor = llm.configured_editor(self.store, "", dict(LIVE, editor_daily_calls=1, editor_pacing_burst=1))
        self.send(self.add("Unrelated vendor acquired"))
        self.collect(LAB, "Introducing GPT-6.3 Astra")
        nid = self.store.pending()[0]["nid"]
        pipeline.set_verdict(self.store, nid, judged(8, profile_tag=editor.profile_tag,
                             title_ru="Представлена новая модель GPT-6.3 Astra",
                             summary_ru="Компания опубликовала анонс новой модели."))
        failure = urllib.error.HTTPError("https://example.test", 503, "busy", {}, io.BytesIO(b"busy"))
        with patch("urllib.request.urlopen", side_effect=failure) as wire, patch.object(llm, "retry_sleep"):
            for attempt in range(3):
                if attempt == 2:
                    self.send(self.add("Another unrelated event"))
                pipeline.check_repeats(self.store, [LAB], LIVE, editor)
                self.assertFalse(pipeline.select_due(self.store, [LAB], LIVE, llm=editor, ordinary=False))
            self.assertEqual(wire.call_count, 1)
            self.assertFalse(pipeline.select_due(self.store, [LAB], LIVE, ordinary=False))
        with patch.object(editor, "same_story", return_value=None):
            pipeline.check_repeats(self.store, [LAB], LIVE, editor)
        self.assertEqual(len(pipeline.select_due(self.store, [LAB], LIVE, llm=editor, ordinary=False)), 1)

    def test_release_and_access_variants_do_not_repeat_without_editor(self):
        for i, title in enumerate(("Introducing GPT6", "OpenAI releases GPT-6",
                                   "GPT-5.4 is now available in ChatGPT", "GPT5.4 now available in ChatGPT",
                                   "GPT-5.4 now available in Codex")):
            self.collect(LAB, title, URL + str(i))
        self.assertEqual(len({r["story_id"] for r in self.store.pending()}), 3)
        editor = FakeJudge(error="editor budget exhausted")
        pipeline.rerank_pending(self.store, [LAB], LIVE, editor, fast=True)
        sent = []
        cfg = dict(LIVE, breaking_max_per_hour=10, breaking_max_per_day=10)
        while True:
            result = pipeline.select_due(self.store, [LAB], cfg, llm=editor, ordinary=False)
            if not result:
                break
            row = result[0][2]
            sent.append(row["story_id"])
            self.send(row["nid"], kind="breaking")
        self.assertEqual(len(sent), 3)

    def test_listing_preserves_qualified_bundles_and_size_boundaries(self):
        from newsbot import events
        def key(title):
            row = dict(title="Introducing " + title, url=URL, published=iso())
            copy = events.official_copy(row, LAB)
            self.assertTrue(copy, title)
            for name in ("GPT-7", "GPT-8"):
                if name in title:
                    self.assertIn(name, copy[0])
            return events.identity(row)
        with self.subTest("sizes"):
            self.assertNotEqual(key("Qwen 2 7B"), key("Qwen 27B"))
            self.assertEqual(key("Qwen 2 7B"), key("Qwen-2-7B"))
        with self.subTest("three"):
            self.assertNotEqual(key("GPT-6, GPT-7 and GPT-8"), key("GPT-6"))
            self.assertEqual(key("GPT-6, GPT-7, and GPT-8"), key("GPT-6, GPT-7 and GPT-8"))
        for tail in (" for developers", ": faster inference"):
            with self.subTest(tail):
                self.assertEqual(key("GPT-5.4 mini and nano" + tail), key("GPT-5.4 mini and nano"))
                self.assertEqual(key("GPT-5.4 mini and GPT-5.4 nano" + tail), key("GPT-5.4 mini and nano"))

    def test_listing_confirms_named_models_and_shorthand_bundles_without_summary(self):
        from newsbot import feeds, http, render
        from test_source_expansion import SOURCES
        source = SOURCES["openai_listing"]
        expected = ["Introducing GPT-5.4 mini and nano", "Introducing GPT-5.4 mini",
                    "Introducing GPT-6.2 Astra and Sol", "Introducing Gemini 4 Neon",
                    "Introducing Nano Banana 3 and a fresh new image experience",
                    "Introducing Claude Fable and Mythos 5.2"]
        titles = expected + ["Introducing GPT-5.4 mini and GPT-5.4 nano",
                             "Introducing GPT-6.2 Astra and Sol tutorial",
                             "Introducing GPT-6.2 Astra and upcoming plans",
                             "Introducing Claude Fable and Mythos 5.2 training course"]
        body = "".join(f'<a href="/index/test-{i}/"><div>{title}</div><p><span>Product</span>'
                       f'<time datetime="{iso()}">Today</time></p></a>' for i, title in enumerate(titles))
        with patch.object(feeds, "fetch", return_value=http.FetchResult(200, body.encode(), {})):
            pipeline.collect(self.store, [source], LIVE)
        editor = FakeJudge(error="editor budget exhausted")
        pipeline.rerank_pending(self.store, [source], LIVE, editor, fast=True)
        cfg = dict(LIVE, breaking_max_per_hour=10, breaking_max_per_day=10)
        cards = []
        while True:
            result = pipeline.select_due(self.store, [source], cfg, llm=editor, ordinary=False)
            if not result:
                break
            row = result[0][2]
            cards.append(render.item_card(row))
            self.send(row["nid"], kind="breaking")
        self.assertEqual(len(cards), len(expected))
        for name in ("GPT-5.4 nano", "GPT-6.2 Sol", "Gemini 4 Neon", "Nano Banana 3", "Claude Mythos 5.2"):
            self.assertTrue(any(name in card.split("</b>")[0] for card in cards), name)
        self.assertFalse(any("tutorial" in card or "plans" in card or "course" in card for card in cards))
