"""One subject can yield several useful stories."""
from newsbot import pipeline
from test_editorial import FakeEditor, StoreCase, judged
from test_news_recall import CFG


class DistinctStories(StoreCase):
    def test_product_only_seed_cannot_absorb_interview_or_gateway(self):
        seed = self.add("Как я внедрял Claude Code в двух дизайн-отделах")
        gateway = self.add("Connect Claude Code to other models through an API gateway")
        self.send(gateway)
        interview = self.add("Boris Cherny: Claude Code and the future of work | Lex Fridman Podcast")
        transcript = self.add("Lex Fridman Podcast: Boris Cherny on Claude Code")
        group = lambda nid: self.store.item(nid)["story_id"]
        self.assertEqual(len({group(seed), group(gateway), group(interview)}), 3)
        self.assertEqual(group(interview), group(transcript))
        self.assertIsNone(self.store.story_stats(group(interview))["sent_nid"])

    def test_instruction_and_personal_workflow_get_independent_repeat_checks(self):
        for title in (
            "Anthropic выпустила Claude Opus 5.6 и Sonnet 5.6. На праздники лимиты удвоят",
            "Anthropic’s “shadow company” of AI agents shows just how weird the future of work could get",
        ):
            self.send(self.add(title, verdict=judged(8, "anthropic claude code")))
        guide = self.add("How to prompt Claude Opus 5.6 according to Anthropic’s new guide",
                         verdict=judged(7, "anthropic claude opus 5.6 guide", title_ru="Опубликован гайд по настройке проверок",
                                        summary_ru="Правила проверок задаются в CLAUDE.md."))
        workflow = self.add("How Claude Code’s creator Boris Cherny changed the way he works with his own tool",
                            verdict=judged(7, "anthropic claude code workflow", title_ru="Борис Черный рассказал о рабочих приёмах",
                                           summary_ru="Разработчик запускает автономные сессии в облаке."))
        class RepeatEditor(FakeEditor):
            def same_story(self, item, verdict, recent):
                for i, other in enumerate(recent):
                    if ("Opus" in item["title"]) == ("Opus" in other["title"]):
                        return i
        editor = RepeatEditor()
        pipeline.check_repeats(self.store, [], CFG, editor)
        self.assertCountEqual(self.chosen_nids(cfg=CFG, llm=editor, digest=True), [guide, workflow])
        self.send(guide)
        repeated = self.add("Guide to prompting Claude Opus 5.6", verdict=judged(8, "guide opus", title_ru="Как настроить проверку результата"))
        pipeline.check_repeats(self.store, [], CFG, editor)
        self.assertNotIn(repeated, self.chosen_nids(cfg=CFG, llm=editor, digest=True))
        self.assertEqual(self.status(repeated), "duplicate")

    def test_shared_people_do_not_join_distinct_actions_and_sent_facts_still_count(self):
        earlier = self.add("Claude Code podcast with Boris Cherny",
                           verdict=judged(8, title_ru="Интервью с создателем инструмента",
                                          summary_ru="Борис Черный рассказал, как запускает облачные сессии."))
        self.send(earlier)
        later = self.add("How Boris Cherny uses Claude Code", verdict=judged(
            7, title_ru="Как разработчик работает с инструментом", summary_ru="Борис Черный запускает облачные сессии."))
        self.assertNotEqual(self.store.item(earlier)["story_id"], self.store.item(later)["story_id"])
        editor = FakeEditor(duplicate_index=0)
        pipeline.check_repeats(self.store, [], CFG, editor)
        self.assertFalse(self.chosen_nids(cfg=CFG, llm=editor, digest=True))
        self.assertEqual(self.status(later), "duplicate")

    def test_longer_retelling_shares_the_headline_claim_despite_extra_context(self):
        story = self.add('Claude Code creator Boris Cherny says the "software singularity" has arrived',
                         summary="He describes an internal shift in strategic planning horizons, summarising discussions at a conference in London.")
        self.send(story)
        second = self.add('Claude Code creator says "we are entering the software singularity" where software becomes faster to '
                          'build than to plan, signaling a general singularity (Boris Cherny)', summary="An account from the latest public speech about product development charts and revenue growth.")
        self.assertEqual(self.store.story_stats(self.store.item(second)["story_id"])["sent_nid"], story)


class StoryIdeas(StoreCase):
    def test_post_potential_can_earn_a_quiet_idea_but_never_an_extra_news_alert(self):
        import json
        from unittest.mock import patch
        from newsbot.llm import DeepSeek
        from newsbot import render, reader
        editor = DeepSeek(api_key="test", profile="x")
        editor._resolved = "fake"
        nid = self.add("A high school student built an AI stock assistant",
                       summary="The student checks each report against the original filing.")
        reply = dict(score=5, post_score=9, rubric="story", verdict="send",
                     title_ru="Школьник собрал биржевого помощника",
                     summary_ru="Автор сверил выводы ИИ с отчётами компаний.")
        with patch.object(editor, "_chat", return_value=(json.dumps(reply), 1, 1)):
            verdict = editor.judge(self.store.item(nid))
        pipeline.set_verdict(self.store, nid, verdict)
        self.assertEqual(verdict["rubric"], "story")
        self.assertIn("post_score", editor.system_prompt())
        self.assertFalse(self.select(cfg=CFG, llm=editor))
        self.assertFalse(self.select(cfg=dict(CFG, ideas_per_day=0), automatic=True, llm=editor))
        (_, urgent, row), = self.select(cfg=CFG, llm=editor, ordinary=False, automatic=True)
        self.assertFalse(urgent)
        self.assertTrue(row["_idea"])
        card = render.item_card(row, verdict)
        self.assertIn("Интересные истории", card)
        self.assertIn("9/10", card)
        self.assertNotIn("9/10", render.item_card(row, verdict, draft=True))
        self.assertIn("Интересные истории", reader.page(self.store, [], CFG, "feed")[0])

    def test_promos_do_not_gain_an_idea_or_news_slot_even_with_bad_editor_output(self):
        for title in ("Sponsored: student built AI chatbot", "Compete for $8.5k in OpenAI credits",
                      "Вакансия разработчика ИИ", "Скидка на ИИ-курс для школьников"):
            self.add(title, verdict=judged(8, post_score=10, rubric="story"))
        self.assertFalse(self.select(cfg=CFG, automatic=True))
        self.assertFalse(self.select(cfg=CFG, digest=True))

    def test_work_and_life_examples_reach_editor_amid_backlog(self):
        from test_editorial import FakeJudge
        for title, summary in (
                ("A student built an AI assistant for investors", ""),
                ("Why a former Amazon engineer bought a window cleaning franchise", "AI took over his favorite work."),
                ("Нейросети проверили на инсценировке ограбления", ""),
                ("OpenAI contest for 3D projects", "Gallery of working demos by contestants."),
                ("Яндекс добавил в Браузер ИИ-агента", ""),
                ("Don’t max out Opus 5.6", "We compared high vs max effort and measured cost."),
                ("Hottest AI safety job pays up to $688,000, field still can't hire fast enough", "")):
            with self.subTest(title=title):
                nid = self.add(title, summary=summary)
                rival = self.add("OpenAI Claude Gemini AI agent benchmark for developers")
                self.store.kv_set("editor_shortlist_turn", 0)
                editor = FakeJudge()
                pipeline.rerank_pending(self.store, [], dict(CFG, pending_scan_limit=1,
                                        llm_fast_max_per_cycle=1), editor, fast=True)
                self.assertEqual(list(editor.judged), [title])
                for i in (nid, rival):
                    self.store.mark(i, "rejected")

    def test_browser_task_beats_podcast_platform_dispute_but_not_urgent_report(self):
        from test_editorial import FakeJudge
        from test_model_schedule import REPORT
        browser = "Яндекс добавил в Браузер ИИ-агента"
        self.add(browser)
        self.add("AI podcast platform accuses Anthropic of data scraping")
        alert = self.add(REPORT)
        cfg = dict(CFG, llm_fast_max_per_cycle=1)
        editor = FakeJudge()
        pipeline.rerank_pending(self.store, [], cfg, editor, fast=True)
        self.assertEqual(list(editor.judged), [REPORT])
        self.store.mark(alert, "rejected")
        self.store.kv_set("editor_shortlist_turn", 0)
        pipeline.rerank_pending(self.store, [], cfg, editor, fast=True)
        self.assertEqual(list(editor.judged), [REPORT, browser])

    def test_story_idea_waits_for_current_repeat_check_and_cannot_borrow_urgent_preference(self):
        from newsbot import preferences
        self.send(self.add("Unrelated previously sent news"))
        nid = self.add("Подросток запустил проект с ИИ-агентом",
                       verdict=judged(6, post_score=9, rubric="story", verdict="send"))
        self.assertFalse(self.select(cfg=CFG, automatic=True))
        pipeline.check_repeats(self.store, [], CFG, FakeEditor())
        self.assertEqual(self.chosen_nids(cfg=CFG, automatic=True), [nid])
        preferences.save(self.store, "Агенты сразу")
        self.assertFalse(self.select(cfg=CFG, automatic=True, ordinary=False, digest=True))
        self.assertFalse(self.select(cfg=dict(CFG, ideas_per_day=0), automatic=True))

    def test_ordinary_reporting_on_jobs_prices_and_security_is_not_an_ad(self):
        for title in ("State-sponsored attack disrupted an AI service",
                      "У производителя серверов ввели конкурсное производство",
                      "В России сократились вакансии для разработчиков",
                      "Как изменится скидка на подписку после запуска новых моделей",
                      "Security contest uncovers flaws in a browser"):
            nid = self.add(title, verdict=judged(8, title_ru="Опубликованы результаты исследования"))
            self.assertEqual(self.chosen_nids(cfg=CFG), [nid], title)
            self.store.mark(nid, "rejected")
