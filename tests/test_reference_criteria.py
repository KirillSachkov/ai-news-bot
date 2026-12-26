"""Fresh reports and editorial decisions from independent feeds."""
import io
import json
from unittest.mock import patch

from newsbot import feeds, http, llm, pipeline, render
from test_editorial import FakeEditor, StoreCase, iso, judged
from test_news_recall import CFG
from test_source_expansion import SOURCES


class BorderlineEditor(FakeEditor):
    def __init__(self, duplicate_index=None):
        super().__init__(duplicate_index)
        self.judged = []

    def judge(self, item, group=None):
        self.judged.append(item["title"])
        return judged(6, post_score=5, rubric="industry", summary_ru="")


class AccessNews(StoreCase):
    title = "OpenAI восстановила лимиты Codex и пообещала повторить сброс в выходные"
    summary = "Пользователи получат дополнительный объём работы с ИИ-агентом."
    sources = [SOURCES["the_geek"]]

    def collect(self, title=None, summary=None, host="the-geek.ru", age=1, path="reset"):
        body = f"""<rss><channel><item><title>{title or self.title}</title>
            <link>https://{host}/news/{path}</link><pubDate>{iso(age)}</pubDate>
            <description>{self.summary if summary is None else summary}</description>
            </item></channel></rss>"""
        with patch.object(feeds, "fetch", return_value=http.FetchResult(200, body.encode(), {})):
            pipeline.collect(self.store, self.sources, CFG)
        return next(r["nid"] for r in self.store.pending() if r["source"] == self.sources[0]["name"])

    def test_limit_reset_survives_borderline_skip_and_becomes_an_urgent_card(self):
        nid = self.collect(age=11)
        editor = BorderlineEditor()
        pipeline.rerank_pending(self.store, self.sources, CFG, editor, fast=True)
        (_, breaking, row), = self.select(llm=editor, cfg=CFG, ordinary=False, automatic=True)
        self.assertEqual((row["nid"], breaking), (nid, True))
        card = render.item_card(row, pipeline.get_verdict(self.store, nid))
        self.assertIn("Codex", card)
        self.assertIn("the-geek.ru", card)
        self.assertNotIn("ежедневно", card)

    def test_reset_in_another_product_takes_the_first_slot_and_requires_a_repeat_check(self):
        self.send(self.add("A previous unrelated report"))
        nid = self.collect("Anthropic resets Claude Code usage limits",
                           "Subscribers get a fresh quota for the holidays.")
        self.add("New AI model benchmark OpenAI Gemini ChatGPT benchmark for developers")
        cfg = dict(CFG, llm_fast_max_per_cycle=1, pending_scan_limit=1)
        editor = BorderlineEditor(duplicate_index=0)
        pipeline.rerank_pending(self.store, self.sources, cfg, editor, fast=True)
        self.assertEqual(editor.calls, 1)
        self.assertFalse(self.select(llm=editor, cfg=cfg, automatic=True))
        self.assertEqual(self.status(nid), "duplicate")

    def test_an_earlier_limit_cut_is_distinct_from_the_reset(self):
        self.send(self.add("OpenAI урезала лимиты Codex"))
        nid = self.collect("OpenAI сбросила лимиты Codex")
        editor = BorderlineEditor()
        pipeline.rerank_pending(self.store, self.sources, CFG, editor)
        self.assertEqual(self.chosen_nids(llm=editor, cfg=CFG, automatic=True), [nid])

    def test_short_lived_reset_beats_generic_feature_and_reaches_transport_once(self):
        from newsbot.runner import Runner
        from test_audit import Transport
        self.store.kv_set("chat_id", 1)
        self.store.kv_set("bootstrap_done", "yes")
        self.add("OpenAI adds a ChatGPT feature for Claude and Gemini developers")
        nid = self.collect()
        editor = BorderlineEditor()
        pipeline.rerank_pending(self.store, self.sources, dict(CFG, llm_fast_max_per_cycle=1), editor, fast=True)
        transport = Transport()
        runner = Runner(transport, self.store, self.sources, CFG, editor, verbose=False)
        self.store.kv_set("paused", 1)
        self.assertEqual(runner.maybe_deliver(), 0)
        self.store.kv_set("paused", 0)
        self.assertEqual(runner.maybe_deliver(), 1)
        self.assertEqual(runner.maybe_deliver(), 0)
        self.assertEqual(self.status(nid), "sent")
        (_, text, options), = transport.messages
        self.assertIn("Codex", text)
        self.assertFalse(options["silent"])

    def test_mass_quota_change_gets_early_assessment_and_needs_editor_copy(self):
        for title in ("Anthropic doubles Claude usage for Pro and Max subscribers until January",
                      "OpenAI урезала лимиты для Codex на тарифе Plus",
                      "Google raised Gemini usage limits for paid users"):
            with self.subTest(title=title):
                nid = self.add(title)
                rival = self.add("New AI model benchmark OpenAI Gemini ChatGPT benchmark for developers")
                editor = BorderlineEditor()
                cfg = dict(CFG, llm_fast_max_per_cycle=1)
                pipeline.rerank_pending(self.store, [], cfg, editor, fast=True)
                self.assertEqual(editor.judged, [title])
                self.assertFalse(self.select(llm=editor, cfg=cfg, ordinary=False, automatic=True))
                editor.profile_tag = "updated"
                approved = judged(8, profile_tag=editor.profile_tag, title_ru="Компания изменила лимиты",
                                  summary_ru=("На подписках доступно вдвое больше работы." if "doubles" in title
                                              else "Правило затрагивает платные подписки."))
                with patch.object(editor, "judge", return_value=approved):
                    pipeline.rerank_pending(self.store, [], cfg, editor, fast=True)
                self.assertEqual(self.chosen_nids(llm=editor, cfg=cfg, ordinary=False, automatic=True), [nid])
                for i in (nid, rival):
                    self.store.mark(i, "rejected")

    def test_repeated_headline_alone_cannot_replace_the_editor(self):
        self.collect(summary=self.title)
        editor = BorderlineEditor()
        pipeline.rerank_pending(self.store, self.sources, CFG, editor)
        self.assertFalse(self.select(llm=editor, cfg=CFG, automatic=True))

    def test_a_clear_rejection_cannot_be_promoted_by_a_template(self):
        self.collect()
        editor = BorderlineEditor()
        with patch.object(editor, "judge", return_value=judged(2)):
            pipeline.rerank_pending(self.store, self.sources, CFG, editor)
        self.assertFalse(self.select(llm=editor, cfg=CFG, automatic=True))

    def test_denials_recollections_and_anecdotes_cannot_confirm_a_mass_reset(self):
        for i, summary in enumerate((
            "Редакция опровергла сообщение о сбросе лимитов.",
            "По неподтверждённым данным, пользователям сбросили лимиты Codex.",
            "Месяц назад всем пользователям сбросили лимиты Codex. Вспоминаем эту акцию.",
            "Читатель рассказал, что ему одному сбросили лимиты Codex.",
            "Всем пользователям сбросили лимиты Claude.",
            "Пользователи требуют, чтобы им сбросили лимиты.",
            "Пользователям сбросили лимиты только в США на тарифе Pro.",
        )):
            with self.subTest(summary=summary):
                self.collect("OpenAI сбросила лимиты Codex", summary, path=str(i))
                editor = BorderlineEditor()
                pipeline.rerank_pending(self.store, self.sources, CFG, editor)
                self.assertFalse(self.select(llm=editor, cfg=CFG, automatic=True))

    def test_recent_time_marker_in_the_summary_still_supports_a_reset(self):
        nid = self.collect("OpenAI сбросила лимиты Codex",
                           "Полчаса назад пользователям сбросили лимиты Codex.")
        editor = BorderlineEditor()
        pipeline.rerank_pending(self.store, self.sources, CFG, editor)
        self.assertEqual(self.chosen_nids(llm=editor, cfg=CFG, ordinary=False, automatic=True), [nid])

    def test_relative_reset_time_counts_against_freshness_at_judgment_and_delivery(self):
        from datetime import datetime, timedelta, timezone
        nid = self.collect("OpenAI сбросила лимиты Codex", "9 часов назад пользователям сбросили лимиты Codex.", age=2)
        editor = BorderlineEditor()
        pipeline.rerank_pending(self.store, self.sources, CFG, editor)
        self.assertEqual(self.chosen_nids(llm=editor, cfg=CFG, automatic=True), [nid])
        later = datetime.now(timezone.utc) + timedelta(hours=2)
        with patch.object(pipeline, "datetime", wraps=datetime) as clock:
            clock.now.return_value = later
            self.assertFalse(self.select(llm=editor, cfg=CFG, automatic=True))
        self.collect("Anthropic resets Claude limits", "9 hours ago limits were reset for everyone.",
                     age=10, path="old")
        pipeline.rerank_pending(self.store, self.sources, CFG, editor)
        self.assertEqual(editor.judged, ["OpenAI сбросила лимиты Codex"])

    def test_time_of_the_previous_exhaustion_does_not_expire_a_new_reset(self):
        nid = self.collect("OpenAI сбросила лимиты Codex",
                           "24 часа назад пользователи исчерпали недельную квоту. "
                           "Только что OpenAI сбросила лимиты Codex для всех пользователей.")
        editor = BorderlineEditor()
        approved = judged(8, title_ru="OpenAI сбросила лимиты Codex",
                          summary_ru="Сброс затронул всех пользователей.")
        with patch.object(editor, "judge", return_value=approved):
            pipeline.rerank_pending(self.store, self.sources, CFG, editor)
        self.assertEqual(self.chosen_nids(llm=editor, cfg=CFG, ordinary=False, automatic=True), [nid])

    def test_elapsed_time_after_the_reset_also_counts_against_freshness(self):
        self.collect("OpenAI resets Codex usage limits", "Limits were reset for everyone 9 hours ago.", age=10)
        editor = BorderlineEditor()
        pipeline.rerank_pending(self.store, self.sources, CFG, editor)
        self.assertFalse(editor.judged)

    def test_a_second_reset_for_the_same_plan_is_not_silently_discarded(self):
        title = "OpenAI сбросила лимиты Codex для тарифа Pro"
        self.send(self.add(title, source="the_geek", group="ru"))
        nid = self.collect(title, "Второй сброс за выходные. Пользователям обнулили лимиты Codex.")
        editor = BorderlineEditor()
        approved = judged(8, title_ru="OpenAI снова сбросила лимиты Codex для Pro",
                          summary_ru="За выходные это уже второй сброс.")
        with patch.object(editor, "judge", return_value=approved):
            pipeline.rerank_pending(self.store, self.sources, CFG, editor)
        self.assertEqual(editor.calls, 1)
        self.assertEqual(self.chosen_nids(llm=editor, cfg=CFG, automatic=True), [nid])

    def test_editor_can_still_reject_a_repeat_on_the_same_plan(self):
        title = "OpenAI сбросила лимиты Codex для тарифа Pro"
        self.send(self.add(title, source="the_geek", group="ru"))
        nid = self.collect(title, "Это второй сброс за выходные. Пользователям снова обнулили лимиты Codex.")
        editor = BorderlineEditor(duplicate_index=0)
        approved = judged(8, title_ru="Лимиты Codex на тарифе Pro",
                          summary_ru="У подписчиков снова доступна полная квота.")
        with patch.object(editor, "judge", return_value=approved):
            pipeline.rerank_pending(self.store, self.sources, CFG, editor)
        self.assertEqual(editor.calls, 1)
        self.assertFalse(self.select(llm=editor, cfg=CFG, automatic=True))
        self.assertEqual(self.status(nid), "duplicate")

    def test_explicit_everyone_scope_survives_a_borderline_skip(self):
        self.collect("OpenAI сбросила лимиты Codex для всех пользователей",
                     "Всем пользователям уже сбросили лимиты Codex.")
        self.collect("Anthropic resets Claude usage limits for everyone",
                     "All subscribers get a fresh quota.", path="another")
        editor = BorderlineEditor()
        for _ in range(2):
            pipeline.rerank_pending(self.store, self.sources, CFG, editor)
        self.assertEqual(len(self.select(llm=editor, cfg=CFG, digest=True)), 2)

    def test_two_paraphrases_of_the_same_reset_only_take_one_place(self):
        self.collect("OpenAI сбросила лимиты Codex")
        self.collect("OpenAI обнулила лимиты Codex", path="second")
        editor = BorderlineEditor()
        for _ in range(2):
            pipeline.rerank_pending(self.store, self.sources, CFG, editor)
        self.assertEqual(len(self.select(llm=editor, cfg=CFG, digest=True)), 1)

    def test_second_reset_in_body_reaches_semantic_check_even_with_a_similar_headline(self):
        self.send(self.add(self.title, source="the_geek", group="ru", summary=self.summary))
        nid = self.collect("OpenAI обнулила лимиты Codex для всех пользователей",
                           "Это второй сброс за выходные. Пользователям снова обнулили лимиты Codex.")
        editor = BorderlineEditor()
        approved = judged(8, "openai resets codex usage limits again",
                          title_ru="OpenAI снова сбросила лимиты Codex",
                          summary_ru="За выходные это уже второй сброс.")
        with patch.object(editor, "judge", return_value=approved):
            pipeline.rerank_pending(self.store, self.sources, CFG, editor)
        self.assertEqual(editor.calls, 1)
        self.assertEqual(self.chosen_nids(llm=editor, cfg=CFG, automatic=True), [nid])

    def test_explicit_second_reset_is_checked_separately_from_the_first(self):
        self.send(self.add("OpenAI сбросила лимиты Codex"))
        nid = self.collect("OpenAI снова сбросила лимиты Codex")
        editor = BorderlineEditor()
        pipeline.rerank_pending(self.store, self.sources, CFG, editor)
        self.assertEqual(editor.calls, 1)
        self.assertEqual(self.chosen_nids(llm=editor, cfg=CFG, automatic=True), [nid])

    def test_lookalike_host_cannot_supply_a_template(self):
        self.collect(host="the-geek.ru.example.org")
        editor = BorderlineEditor()
        pipeline.rerank_pending(self.store, self.sources, CFG, editor)
        self.assertFalse(self.select(llm=editor, cfg=CFG, automatic=True))

    def test_official_reset_without_evidence_cannot_use_access_announcement(self):
        from test_editorial import FakeJudge
        self.sources = [SOURCES["openai_news"]]
        self.collect("OpenAI resets Codex usage limits", "", "openai.com")
        editor = FakeJudge(error="editor budget exhausted")
        pipeline.rerank_pending(self.store, self.sources, CFG, editor)
        self.assertFalse(pipeline.select_due(self.store, self.sources, CFG, llm=editor, automatic=True))

    def test_official_reset_waits_for_the_repeat_check(self):
        from newsbot.llm import LLMError
        self.sources = [SOURCES["openai_news"]]
        self.send(self.add("Unrelated news"))
        nid = self.collect("OpenAI resets Codex usage limits", "Usage limits have been reset for every account.",
                           "openai.com")
        editor = BorderlineEditor()
        with patch.object(editor, "same_story", side_effect=LLMError("editor budget exhausted")):
            pipeline.rerank_pending(self.store, self.sources, CFG, editor)
        self.assertFalse(pipeline.select_due(self.store, self.sources, CFG, llm=editor, automatic=True))
        pipeline.check_repeats(self.store, self.sources, CFG, editor)
        (_, urgent, row), = pipeline.select_due(self.store, self.sources, CFG, llm=editor, automatic=True)
        self.assertEqual((row["nid"], urgent), (nid, True))

    def test_digest_preference_applies_to_plain_english_limits(self):
        from newsbot import preferences
        self.collect("OpenAI resets Codex limits", "Limits were reset for every account.")
        editor = BorderlineEditor()
        pipeline.rerank_pending(self.store, self.sources, CFG, editor)
        preferences.save(self.store, "Лимиты только в дайджест")
        self.assertFalse(self.select(llm=editor, cfg=CFG, automatic=True))
        self.assertTrue(self.select(llm=editor, cfg=CFG, digest=True))

    def test_priority_does_not_override_settings_or_budgets(self):
        from newsbot import preferences
        self.collect()
        editor = BorderlineEditor()
        pipeline.rerank_pending(self.store, self.sources, CFG, editor)
        cfg = dict(CFG, breaking_max_per_day=0, max_per_day=0)
        self.assertFalse(self.select(llm=editor, cfg=cfg, automatic=True))
        preferences.save(self.store, "Лимиты только в дайджест")
        self.assertFalse(self.select(llm=editor, cfg=CFG, automatic=True))

    def test_personal_timers_plans_rumours_and_howtos_are_not_urgent(self):
        for title in ("How to reset Codex limits", "OpenAI may reset Codex usage limits",
                      "My Claude Code limits reset tomorrow", "OpenAI не сбросила лимиты Codex",
                      "OpenAI восстановила лимиты Codex?", "OpenAI resets Claude limits",
                      "Слух – OpenAI сбросила лимиты Codex", "OpenAI обещает сбросить лимиты Codex"):
            nid = self.add(title, verdict=judged(7, title_ru="Пользователь рассказал о лимитах"))
            self.assertFalse(self.select(cfg=CFG, automatic=True, ordinary=False), title)
            self.store.mark(nid, "rejected")


class ReferenceTopics(StoreCase):
    def test_independent_examples_reach_editor_ahead_of_generic_keyword_hits(self):
        for title in (
            "Malicious Agent Skills on Skills.sh Drop a Windows Stealer",
            "Роботы Figure научились мыть посуду друг у друга",
            "Blood – системный язык программирования от создателей OpenCode",
            "Anthropic updates Claude's constitution to add safeguards against misuse",
            "The creator of Claude explains how he uses Claude Code to make videos",
            "A streamer clones an indie game with Claude in 20 minutes",
            "Researchers found thousands of malicious skills in an AI agent marketplace",
            "OpenAI open-sources a kit for building talking AI pets on ESP32",
            "Figure robots learn to wash dishes together using AI",
            "Anthropic doubled usage limits for Claude subscribers over the holidays",
        ):
            with self.subTest(title=title):
                nid = self.add(title)
                rival = self.add("AI model OpenAI Gemini benchmark for developers")
                self.store.kv_set("editor_shortlist_turn", 0)
                editor = BorderlineEditor()
                pipeline.rerank_pending(self.store, [], dict(CFG, llm_fast_max_per_cycle=1,
                                        pending_scan_limit=1), editor, fast=True)
                self.assertEqual(editor.judged, [title])
                for i in (nid, rival):
                    self.store.mark(i, "rejected")

    def test_routine_builds_do_not_take_the_story_slot_for_an_incidental_mention(self):
        title = "Anthropic updates Claude's constitution"
        self.add(title)
        self.add("T3 Code Nightly 0.1.18-nightly.20261221", summary="Increased Codex usage limits shown in UI.")
        editor = BorderlineEditor()
        pipeline.rerank_pending(self.store, [], dict(CFG, llm_fast_max_per_cycle=1, pending_scan_limit=1), editor, fast=True)
        self.assertEqual(editor.judged, [title])


class AccessCopy(StoreCase):
    def response(self, data):
        body = {"choices": [{"message": {"content": json.dumps(data)}}]}
        return io.BytesIO(json.dumps(body).encode())

    def test_usage_allowance_cannot_be_reported_as_double_spending(self):
        editor = llm.DeepSeek(api_key="test", store=self.store, profile="Лимиты")
        self.store.kv_set("llm_model", "test")
        correct = judged(9, title_ru="На тарифе Pro изменились лимиты Claude",
                         summary_ru="На тарифе Pro теперь доступно вдвое больше работы с Claude.")
        for title in ("Anthropic doubles Claude usage for Pro", "Anthropic удвоила лимиты Claude для тарифа Pro"):
            item = dict(uid=title, source_group="media", title=title,
                        summary="Your usage goes twice as far on Pro.", url="https://example.org/news")
            for text in ("Anthropic удваивает расход квоты Claude на тарифе Pro.",
                         "Использование расходуется вдвое медленнее.",
                         "Расход токенов на тарифе Pro удвоился.",
                         "На тарифе Pro токены списываются вдвое быстрее.",
                         "Теперь квота заканчивается вдвое быстрее."):
                for field in ("summary_ru", "title_ru"):
                    answer = dict(correct, **{field: text})
                    with self.subTest(title=title, field=field, text=text), patch(
                            "urllib.request.urlopen", return_value=self.response(answer)):
                        with self.assertRaises(llm.LLMError):
                            editor.judge(item)
            with patch("urllib.request.urlopen", return_value=self.response(correct)):
                self.assertEqual(editor.judge(item)["summary_ru"], correct["summary_ru"])

    def test_discussion_headline_is_not_supplemented_by_claims_in_the_url_slug(self):
        editor = llm.DeepSeek(api_key="test", store=self.store, profile="Новости")
        self.store.kv_set("llm_model", "test")
        item = dict(uid="tip", source_group="community", source="hn_new", title="Streamer clones a game",
                    summary="", url="https://games.example/reaction-not-in-the-headline")
        with patch("urllib.request.urlopen", return_value=self.response(judged(4))) as wire:
            editor.judge(item)
        prompt = json.loads(wire.call_args.args[0].data)["messages"][1]["content"]
        self.assertIn("games.example", prompt)
        self.assertNotIn("reaction-not-in-the-headline", prompt)
