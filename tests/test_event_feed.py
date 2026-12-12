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
