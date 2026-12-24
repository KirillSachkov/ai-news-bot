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

    def test_fresh_launch_uses_reserved_assessment_and_repeat_ahead_of_other_alerts(self):
        import io
        import json
        from datetime import datetime, timezone
        from newsbot import llm
        from newsbot.runner import Runner
        from test_audit import Transport
        cfg = dict(LIVE, editor_daily_calls=6, editor_pacing_burst=2, editor_schedule_reserve=2,
                   llm_fast_max_per_cycle=1, llm_repeat_checks_per_cycle=1)
        self.store.kv_set("bootstrap_done", "yes")
        self.store.kv_set("chat_id", 1)
        self.store.kv_set("next_ordinary_check", 9999999999)
        self.send(self.add("Unrelated vendor acquired"))
        self.collect(LAB, "Introducing GPT‑6.3 Astra", published=iso(4/60),
                     summary="We’re introducing GPT‑6.3 Astra, our new flagship model for your hardest work.")
        self.collect(LAB, "GPT-6.2 is now available to all users", URL + "access")
        self.collect(MEDIA, "OpenAI launches GPT-6.3 Astra", "https://decoder.test/1")
        with patch.dict("os.environ", {"LLM_PROVIDER":"aitunnel", "AITUNNEL_API_KEY":"test"}, clear=True):
            editor = llm.configured_editor(self.store, "", cfg)
        def response(data):
            return io.BytesIO(json.dumps({"choices":[{"message":{"content":json.dumps(data)}}]}).encode())
        verdict = judged(8, title_ru="Представлена модель GPT-6.3 Astra",
                         summary_ru="OpenAI назвала новую модель своим флагманом.")
        with patch.object(llm, "_now", return_value=datetime(2026, 12, 1, 23, tzinfo=timezone.utc)):
            for _ in range(4):
                editor.reserve_request([])
            with patch("urllib.request.urlopen", side_effect=[response(verdict), response({"duplicate_of":None})]):
                pipeline.rerank_pending(self.store, [LAB, MEDIA], cfg, editor, fast=True)
            self.assertEqual(editor.usage_today()["attempts"], 6)
        runner = Runner(Transport(), self.store, [LAB, MEDIA], cfg, editor)
        self.assertEqual(runner.maybe_deliver(), 1)
        _, text, options = runner.tg.messages[0]
        self.assertIn("флагманом", text)
        self.assertIn("https://developers.openai.com/api/docs/guides/latest-model", text)
        self.assertIn(URL, text)
        self.assertFalse(options["silent"])

    def test_denied_judgement_and_repeat_are_not_provider_failures(self):
        from newsbot import render, llm
        self.send(self.add("Unrelated vendor acquired"))
        self.add("AI model update", verdict=judged(8))
        self.collect(LAB, "Introducing GPT‑6.3 Astra")
        editor = FakeJudge(error="editor budget exhausted")
        with patch.object(editor, "same_story", side_effect=llm.LLMError("editor budget exhausted")):
            result = pipeline.rerank_pending(self.store, [LAB], LIVE, editor, fast=True)
        self.assertEqual((result["llm_errors"], result["llm_calls"], result["repeat_checks"]), (0, 0, 0))
        status = render.status_text(self.store, LIVE, 1, sources=[LAB])
        self.assertNotIn("ошибка редактора", status)
        self.assertIn("лимит запросов", status)
        pipeline.rerank_pending(self.store, [LAB], LIVE, FakeJudge(error="HTTP 503"), fast=True)
        self.assertIn("ошибка редактора", render.status_text(self.store, LIVE, 1, sources=[LAB]))

    def test_practical_and_general_slots_surface_guides_and_specialized_launches(self):
        guide = "OpenAI Cookbook: GPT-6.3 prompting guide for coding agents"
        model = "Alibaba’s Qwen team unveils Qwen-SVG, an AI model that generates images, animation, text"
        self.add(guide, source="openai_cookbook", group="tools")
        self.add(model, source="the_decoder")
        self.add("GitHub releases new open source AI agent benchmark for OpenAI Claude Gemini GPT models",
                 source="tools", group="tools")
        self.add("Rumor: OpenAI unveils GPT-Video, a new model for video and image generation")
        sources = [{"name":name, "editorial_lane":"practical"} for name in ("openai_cookbook", "tools")]
        cfg = dict(LIVE, llm_fast_max_per_cycle=2, practical_llm_slots=1)
        judge = FakeJudge()
        pipeline.rerank_pending(self.store, sources, cfg, judge, fast=True)
        self.assertCountEqual(judge.judged.elements(), [guide, model])

    def test_prior_pacing_denial_does_not_skip_a_new_launch_assessment(self):
        self.add("OpenAI releases new coding agent")
        editor = FakeJudge(error="editor budget exhausted")
        pipeline.rerank_pending(self.store, [LAB], LIVE, editor, fast=True)
        self.collect(LAB, "Introducing GPT‑6.3 Astra")
        self.assertFalse(pipeline.select_due(self.store, [LAB], LIVE, llm=editor, ordinary=False))

    def test_dated_flash_reports_share_one_story_but_keep_other_builds_separate(self):
        titles = ["DeepSeek-v4.1-Flash-1214 is out", "DeepSeek-v4.1-Flash-1214",
                  "Вышла сверхбыстрая нейросеть DeepSeek V4.1 Flash-1214. Она бесплатная и пишет код как Claude Opus 5.5",
                  "DeepSeek releases DeepSeek-V4.1-Flash-1214, an MIT-licensed model that shows benchmark gains",
                  "DeepSeek-V4.1-Flash-1017", "DeepSeek-V4.1-Flash",
                  "Rumor: DeepSeek-V4.1-Flash-1214 is out", "DeepSeek-V4.1-Flash-1214 review"]
        for i, title in enumerate(titles):
            self.collect(MEDIA, title, "https://example.org/%d" % i)
        ids = {row["title"]: row["story_id"] for row in self.store.pending()}
        self.assertEqual(len({ids[t] for t in titles[:4]}), 1)
        self.assertEqual(len(set(ids.values())), 5)

    def test_publisher_link_gets_first_assessment_and_immediate_approved_alert(self):
        stamp = iso()[5:10].replace("-", "")
        title = f"DeepSeek-v4.1-Flash-{stamp} is out"
        url = f"https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash-{stamp}"
        self.send(self.add("Unrelated older news", verdict=judged(8)))
        self.collect(HN, title, url)
        self.collect(MEDIA, "OpenAI launches new open source Claude Gemini GPT coding agent")
        self.collect(HN, "DeepSeek-V5 is out", "https://huggingface.co/fake/DeepSeek-V5")
        cfg = dict(LIVE, llm_fast_max_per_cycle=1, editor_pacing_burst=5)
        class ReleaseEditor(FakeJudge):
            def judge(self, item, group=None):
                super().judge(item, group)
                return judged(8, title_ru=f"Вышла новая модель DeepSeek V4.1 Flash-{stamp}",
                              summary_ru="Разработчики опубликовали новую версию модели.")
        editor = ReleaseEditor()
        pipeline.rerank_pending(self.store, [HN, MEDIA], cfg, editor, fast=True)
        self.assertEqual(list(editor.judged), [title])
        picks = pipeline.select_due(self.store, [HN, MEDIA], cfg, llm=editor, ordinary=False)
        self.assertEqual([(breaking, row["url"]) for _, breaking, row in picks], [(True, url)])

    def test_market_roundups_wait_behind_product_news(self):
        story = "OpenAI releases new developer tools"
        self.collect(MEDIA, story)
        self.collect(dict(MEDIA, name="gnews_ai_en", group="aggregator"),
                     "OpenAI Anthropic Google Meta Nvidia Microsoft stocks to watch", "https://example.com/stock")
        editor = FakeJudge()
        pipeline.rerank_pending(self.store, [MEDIA], dict(LIVE, llm_fast_max_per_cycle=1), editor, fast=True)
        self.assertEqual(list(editor.judged), [story])

    def test_qwen_release_beats_backlog_but_tips_do_not_bypass_editor(self):
        title = "Alibaba Releases Qwen4-35B-A3B: Open-Weight MoE Model With 1M Context"
        self.collect(MEDIA, title, "https://example.com/qwen")
        self.collect(HN, "DeepSeek-V5 is out", "https://huggingface.co/other/DeepSeek-V5")
        self.collect(MEDIA, "Rumor: OpenAI launches GPT-7")
        cfg = dict(LIVE, llm_fast_max_per_cycle=1)
        editor = FakeJudge(error="editor budget exhausted")
        pipeline.rerank_pending(self.store, [MEDIA, HN], cfg, editor, fast=True)
        self.assertEqual(list(editor.judged), [title])
        self.assertFalse(pipeline.select_due(self.store, [MEDIA, HN], cfg, llm=editor, ordinary=False))

    def test_old_build_derivatives_and_parodies_cannot_displace_launch(self):
        from newsbot.events import identity, launch_report
        titles = ["DeepSeek-V4.1-Flash-1017 is out",
                  "Acme releases DeepSeek-V4.1-Flash-1214: a third-party quantization",
                  "April Fools: OpenAI launches GPT-7",
                  "OpenAI launches GPT-7: sources say release is speculative"]
        for title in titles:
            with self.subTest(title=title):
                item = dict(source_group="media", title=title, published="2026-12-14T12:06:02+00:00")
                self.assertFalse(launch_report(item))
                if "1017" not in title:
                    self.assertFalse(identity(item).startswith("release:"))

    def test_feature_reports_survive_queue_and_do_not_merge_with_unrelated_support_news(self):
        google = dict(MEDIA, name="gnews_ai_en", group="aggregator")
        self.collect(google, "OpenAI is dropping Intel Mac support for ChatGPT and Codex next month - 9to5Mac",
                     "https://news.google.com/1")
        with patch.object(pipeline.http, "google_news_url", return_value=None):
            self.collect(google, "OpenAI Adds a Sound Model to ChatGPT and Codex - The Defiant",
                         "https://news.google.com/2")
        title = "Sound Generation in ChatGPT and Codex"
        body = ('<meta property="article:published_time" content="%s">'
                '<p>Generate and layer realistic audio effects, ambience, instrumental music, and speech. '
                'ChatGPT and Codex can now tap into a model built specifically for sound generation.</p>') % iso()
        with patch.object(pipeline.http, "publisher_html", return_value=body):
            self.collect(dict(HN, type="hn_new"), title, "https://community.openai.com/t/sound-generation/1447015")
        self.assertEqual(len({r["story_id"] for r in self.store.pending()}), 3)
        self.collect(MEDIA, "Other news", "https://example.org/latest")
        cfg = dict(LIVE, pending_scan_limit=1, llm_fast_max_per_cycle=1, llm_fast_floor=14)
        judge = FakeJudge()
        with patch.object(judge, "judge", return_value=judged(3)) as assess:
            pipeline.rerank_pending(self.store, [google, HN, MEDIA], cfg, judge, fast=True)
        self.assertEqual(assess.call_args.args[0]["title"], title)
        chosen = pipeline.select_due(self.store, [google, HN, MEDIA], cfg, llm=judge)
        self.assertEqual([(urgent, r["title"]) for _, urgent, r in chosen], [(True, title)])

    def test_feature_uses_dated_article_and_reaches_transport_on_budget_denial(self):
        from newsbot.runner import Runner
        from test_audit import Transport
        self.store.kv_set("bootstrap_done", "yes")
        self.store.kv_set("chat_id", 1)
        self.send(self.add("Unrelated news"))
        source = dict(HN, type="hn_new")
        title = "Image editing in Gemini"
        body = ('<meta property="article:published_time" content="%s">'
                '<p>Gemini now supports image editing for all users in the app.</p>') % iso()
        with patch.object(pipeline.http, "publisher_html", return_value=body):
            self.collect(source, title, "https://blog.google/products/gemini/edit")
            judge = FakeJudge(error="editor budget exhausted")
            pipeline.rerank_pending(self.store, [source], LIVE, judge, fast=True)
            runner = Runner(Transport(), self.store, [source], LIVE, judge)
            self.assertEqual(runner.maybe_deliver(), 1)
            self.assertEqual(runner.maybe_deliver(), 0)

    def test_google_product_change_gets_article_before_assessment(self):
        source = dict(MEDIA, name="gnews_ai_en", group="aggregator")
        body = ('<meta property="article:published_time" content="%s">'
                '<p>Claude Code now lets developers run tasks on their phones.</p>') % iso()
        with patch.object(pipeline.http, "google_news_url", return_value="https://publisher.test/post"), \
                patch.object(pipeline.http, "publisher_html", return_value=body):
            self.collect(source, "Claude Code adds remote control", "https://news.google.com/rss/articles/xyz")
        self.assertIn("phones", self.store.pending()[0]["summary"])

    def test_feature_notice_requires_dated_evidence_and_respects_repeat_decisions(self):
        source = dict(HN, type="hn_new")
        judge = FakeJudge()
        judge.duplicate_index = 0
        self.send(self.add("Existing alert"))
        for i, (title, host, age) in enumerate([
                ("Sound generation in ChatGPT", "community.openai.com", 0),
                ("Video generation in ChatGPT", "community.openai.com.example.org", 0),
                ("Image generation in ChatGPT", "community.openai.com", 48),
                ("Rumor: ChatGPT adds web search", "community.openai.com", 0)]):
            body = ('<meta property="article:published_time" content="%s">'
                    '<p>ChatGPT now supports sound generation, video generation, image generation and web search.</p>') % iso(age)
            with patch.object(pipeline.http, "publisher_html", return_value=body):
                self.collect(source, title, "https://%s/post/%s" % (host, i))
        with patch.object(judge, "judge", return_value=judged(2)):
            for _ in range(4):
                pipeline.rerank_pending(self.store, [source], LIVE, judge, fast=True)
        self.assertEqual(judge.calls, 1)
        self.assertFalse(pipeline.select_due(self.store, [source], LIVE, llm=judge))

    def test_direct_forum_feed_replaces_tip_and_recovers_from_editor_timeout_once(self):
        import json
        from pathlib import Path
        sources = json.loads((Path(__file__).resolve().parents[1] / "sources.json").read_text())["sources"]
        forum = next(s for s in sources if s["name"] == "openai_announcements")
        self.assertEqual(forum["tier"], "fast")
        self.assertFalse(forum.get("official"))
        title = "Sound generation in ChatGPT and Codex"
        url = "https://community.openai.com/t/sound-generation/1447015"
        summary = "ChatGPT and Codex can now tap into a model built specifically for sound generation."
        self.collect(HN, title, url)
        self.collect(forum, title, url, summary)
        judge = FakeJudge(error="timeout")
        pipeline.rerank_pending(self.store, [forum], LIVE, judge, fast=True)
        self.collect(forum, title, url, summary)
        chosen = pipeline.select_due(self.store, [forum], LIVE, llm=judge)
        self.assertEqual([r["source"] for _, _, r in chosen], ["openai_announcements"])
        self.send(chosen[0][2]["nid"])
        self.collect(forum, "OpenAI adds sound generation in ChatGPT and Codex", url+"2", summary)
        judge = FakeJudge(error="editor budget exhausted")
        pipeline.rerank_pending(self.store, [forum], LIVE, judge, fast=True)
        self.assertFalse(pipeline.select_due(self.store, [forum], LIVE, llm=judge))

    def test_second_feature_keeps_fallback_after_google_redirect(self):
        source = dict(MEDIA, name="gnews_ai_en", group="aggregator")
        for i, feature in enumerate(("sound generation", "image editing")):
            body = ('<meta property="article:published_time" content="%s">'
                    '<p>ChatGPT now supports %s on the web.</p>') % (iso(), feature)
            with patch.object(pipeline.http, "google_news_url", return_value="https://openai.com/post%d" % i), \
                    patch.object(pipeline.http, "publisher_html", return_value=body):
                self.collect(source, "ChatGPT adds " + feature, "https://news.google.com/rss/articles/%d" % i)
        judge = FakeJudge()
        cfg = dict(LIVE, llm_fast_floor=0)
        with patch.object(judge, "judge", return_value=judged(2)):
            for _ in range(2):
                pipeline.rerank_pending(self.store, [source], cfg, judge, fast=True)
        self.assertCountEqual(
            [(row["url"], pipeline.get_verdict(self.store, row["nid"])["verdict"])
             for row in self.store.pending()],
            [("https://openai.com/post0", "send"), ("https://openai.com/post1", "send")])

    def test_direct_feed_recovers_rejected_thin_copy_without_reopening_sent_items(self):
        forum = dict(MEDIA, name="openai_announcements", group="forum")
        google = dict(MEDIA, name="gnews_ai_en", group="aggregator")
        for i, source in enumerate((HN, google)):
            url = "https://community.openai.com/t/feature/%d" % i
            title = "Image generation in ChatGPT"
            with patch.object(pipeline.http, "publisher_html", return_value=""):
                self.collect(source, title, url, "Read more at the link.")
            nid = next(r["nid"] for r in self.store.pending() if r["url"] == url)
            pipeline.set_verdict(self.store, nid, judged(2))
            self.store.mark(nid, "rejected")
            summary = "ChatGPT now supports image generation from the conversation."
            self.collect(forum, title, url, summary)
            self.assertEqual(self.store.item(nid)["source"], forum["name"])
            self.assertIsNone(pipeline.get_verdict(self.store, nid))
            self.send(nid)
            self.collect(forum, title, url, summary)
            self.assertEqual(self.store.item(nid)["status"], "sent")
