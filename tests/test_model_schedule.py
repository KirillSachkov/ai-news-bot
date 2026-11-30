import io
import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from newsbot import llm, pipeline, score
from test_editorial import CFG, FakeJudge, StoreCase, iso, judged

REPORT = ('Dario Amodei says Anthropic "delayed the pretraining of our next model by at least '
          'six weeks" until January to "improve" model weight security and its alignment (Deborah Sophia/Reuters)')
COPY = {"title_ru": "Anthropic перенесла обучение новой модели",
        "summary_ru": "Компания отложила старт обучения минимум на шесть недель."}


class NewsEditor(FakeJudge):
    def judge(self, item, group=None):
        super().judge(item, group)
        return judged(8, "Перенос обучения", **COPY)


class ModelSchedule(StoreCase):
    def test_fast_cycle_delivers_confirmed_delay_before_other_editorial_work(self):
        self.send(self.add("Older unrelated security update", verdict=judged(8)))
        ordinary = self.add("OpenAI launches open source agent", verdict=judged(8))
        self.add("OpenAI launches and releases open source GPT model")
        report = self.add(REPORT, source="techmeme")
        judge = NewsEditor()
        cfg = dict(CFG, digest_mode=True, llm_fast_max_per_cycle=1,
                   llm_repeat_checks_per_cycle=1, llm_delay_seconds=0, editor_pacing_burst=5)
        pipeline.rerank_pending(self.store, [], cfg, judge, fast=True)
        picks = self.select(cfg, llm=judge)
        self.assertEqual([(breaking, row["nid"]) for _, breaking, row in picks], [(True, report)])
        self.assertEqual(self.status(ordinary), "pending")

    def test_reserved_judgement_and_repeat_fit_inside_daily_limit(self):
        with patch.dict("os.environ", {"LLM_PROVIDER":"aitunnel"}):
            editor = llm.configured_editor(self.store, "", {"editor_daily_calls":6,
                "editor_pacing_burst":2, "editor_schedule_reserve":2})
        with patch.object(llm, "_now", return_value=datetime(2026, 11, 30, 22, tzinfo=timezone.utc)):
            for _ in range(4):
                editor.reserve_request([])
            with self.assertRaises(llm.LLMError):
                editor.reserve_request([])
            editor.reserve_request([], schedule_priority=True)
            editor.reserve_request([], schedule_priority=True)
            with self.assertRaises(llm.LLMError):
                editor.reserve_request([], schedule_priority=True)

    def test_fast_reports_survive_a_score_page_filled_by_older_items(self):
        older = self.add("OpenAI ships a major new agent")
        self.store.set_score(older, 20)
        report = self.add("OpenAI postpones training of its next model", verdict=judged(8, **COPY))
        self.assertEqual(self.chosen_nids(cfg=dict(CFG, digest_mode=True, pending_scan_limit=1)), [report])

    def test_only_attributed_concrete_timetable_changes_get_the_extra_priority(self):
        cases = [
            ("OpenAI postpones training of its next model", "media", True),
            ("Google перенесла релиз модели Gemini", "ru", True),
            ("Anthropic delays next-generation AI model training by six weeks, citing safety - Investing.com", "aggregator", True),
            ("OpenAI delays GPT-7 release until May", "media", True),
            ("GPT-7 release was delayed until May", "media", True),
            ("Anthropic's next model launch is delayed until May", "media", True),
            ("OpenAI delays model release notes", "media", False),
            ("Google pauses model training course for cloud customers", "media", False),
            ("Startup pauses model training after switching to Google Cloud", "media", False),
            ("Model launch was delayed after switching to Google Cloud", "media", False),
            ("Anthropic delays the release of Claude Opus 5", "media", True),
            ("Anthropic postpones release of Claude Sonnet 5 until June", "media", True),
            ("Google postpones launch of Gemini Pro until June", "media", True),
            ("Google postpones launch of Gemini 3 Pro until June", "media", True),
            ("Anthropic postpones release of Claude Sonnet 5 training course", "media", False),
            (REPORT, "community", False),
            ("Anthropic may delay release of next model", "media", False),
            ("OpenAI postpones training of its next model", "aggregator", False),
            ("Rumor: OpenAI halts new model training", "media", False),
            ("Anthropic denies it postponed Claude release", "media", False),
            ("Anthropic delays conference after new model release", "media", False),
            ("Anthropic pauses employee training ahead of model launch", "media", False),
        ]
        for title, group, expected in cases:
            with self.subTest(title=title):
                self.assertEqual(score.model_schedule_report({"title":title, "source_group":group,
                                 "source":"gnews_ai_en" if group == "aggregator" else "test"}), expected)

    def test_google_news_report_uses_both_reserved_calls_in_a_live_fast_cycle(self):
        config_path = Path(__file__).resolve().parents[1] / "sources.json"
        sources = json.loads(config_path.read_text())["sources"]
        source = next(source for source in sources if source["name"] == "gnews_ai_en")
        self.assertEqual(source["tier"], "fast")
        self.send(self.add("Earlier unrelated event", verdict=judged(8)))
        report = self.add("Anthropic delays next-generation AI model training by six weeks, citing safety - Investing.com",
                          source=source["name"], group=source["group"])
        cfg = dict(CFG, digest_mode=True, editor_daily_calls=6, editor_schedule_reserve=2,
                   editor_pacing_burst=2, llm_delay_seconds=0)
        with patch.dict("os.environ", {"AITUNNEL_API_KEY": "test", "LLM_PROVIDER": "aitunnel"}):
            editor = llm.configured_editor(self.store, "", cfg)
        def response(content):
            return io.BytesIO(json.dumps({"choices": [{"message": {"content": json.dumps(content)}}]}).encode())
        with patch.object(llm, "_now", return_value=datetime(2026, 11, 30, 22, tzinfo=timezone.utc)):
            for _ in range(4):
                editor.reserve_request([])
            answers = [response(judged(8, **COPY)), response({"duplicate_of": None})]
            with patch("urllib.request.urlopen", side_effect=answers) as transport:
                pipeline.rerank_pending(self.store, sources, cfg, editor, fast=True)
            self.assertEqual(transport.call_count, 2)
            picks = pipeline.select_due(self.store, sources, cfg, llm=editor)
            self.assertEqual([(breaking, row["nid"]) for _, breaking, row in picks], [(True, report)])

    def test_official_schedule_announcement_upgrades_an_unsent_community_tip(self):
        sources = [{"name": "hn_new", "type": "hn_front_page", "group": "community"},
                   {"name": "openai_news", "type": "rss", "group": "ai_lab", "official": True}]
        report = "OpenAI delays model release until May"
        def fetch(source, **kwargs):
            official = source.get("official")
            return [{"uid": source["name"] + str(i), "url": "https://example.org/news/%d" % i,
                     "title": report if official else ["A note about progress", "Conference invitation"][i], "published": iso(),
                     "summary": "The company confirmed the delay." if official else ""} for i in range(2)], None, {}
        cfg = dict(CFG, digest_mode=True, llm_fast_max_per_cycle=1, llm_delay_seconds=0)
        with patch.object(pipeline, "fetch_source", side_effect=fetch):
            pipeline.collect(self.store, sources[:1], cfg)
            tip, delivered = self.store.pending()
            self.send(delivered["nid"])
            self.store.mark(tip["nid"], "rejected")
            pipeline.set_verdict(self.store, tip["nid"], judged(2))
            pipeline.collect(self.store, sources[1:], cfg)
        judge = NewsEditor()
        pipeline.rerank_pending(self.store, sources, cfg, judge, fast=True)
        picks = pipeline.select_due(self.store, sources, cfg, llm=judge)
        self.assertEqual([(urgent, row["nid"], row["source"]) for _, urgent, row in picks],
                         [(True, tip["nid"], "openai_news")])
        self.assertEqual(self.store.item(delivered["nid"])["source"], "hn_new")
