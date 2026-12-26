"""One subject can yield several useful stories."""
from newsbot import pipeline
from test_editorial import FakeEditor, StoreCase, judged
from test_news_recall import CFG


class DistinctStories(StoreCase):
    def test_translated_headlines_can_still_share_a_specific_claim_in_both_summaries(self):
        original = self.add("AI model trained on a single laptop", summary="Solarfire powers Hazelhorse.")
        recap = self.add("Новую модель обучили на ноутбуке", summary="Hazelhorse использует Solarfire.")
        self.assertEqual(self.store.item(original)["story_id"], self.store.item(recap)["story_id"])

    def test_different_projects_share_product_names_and_incidental_words_in_body(self):
        memory = self.add("Harnessmem – One memory shared by Claude Code, Codex and other agents")
        self.send(memory)
        limits = self.add("Show HN: Allowance – Claude Code and Codex limits without touching credentials",
                          summary="One of the risks with my last project, which I shared here, was duplication.")
        group = self.store.item(limits)["story_id"]
        self.assertIsNone(self.store.story_stats(group)["sent_nid"])
        recap = self.add("Allowance: Track Codex and Claude Code limits locally")
        self.assertEqual(self.store.item(recap)["story_id"], group)

    def test_explicit_same_event_is_checked_even_if_method_was_not_recognised(self):
        event = "boris cherny claude code cloud sessions"
        self.send(self.add("Boris Cherny interview", verdict=judged(
            8, event, title_ru="Борис Черный рассказал об удалённых сессиях",
            summary_ru="Автор запускает задачи на серверах Anthropic.")))
        self.add("How Boris Cherny uses Claude Code", verdict=judged(
            7, event, title_ru="Рабочие приёмы разработчика", summary_ru="Автор запускает сессии в облаке."))
        editor = FakeEditor(duplicate_index=0)
        pipeline.check_repeats(self.store, [], CFG, editor)
        self.assertFalse(self.chosen_nids(cfg=CFG, llm=editor, digest=True))

    def test_followup_repeating_a_rendered_article_angle_stays_in_repeat_check(self):
        from newsbot import render
        from test_editorial import iso
        quote = "I run my projects in the cloud."
        method = "Борис Черный запускает проекты в облаке."
        prior = self.store.add_item(dict(uid="author", source="author", source_group="media",
            title="Interview with Boris Cherny", summary=quote, published=iso(1),
            url="https://author.test/interview", extra={"author_article": True}))
        verdict = judged(8, title_ru="Интервью с разработчиком", summary_ru="Автор обсудил работу над проектами.",
                         excerpts=[quote], angles=[dict(kind="experience", text=method, evidence=quote)])
        self.assertIn(method, render.item_card(self.store.item(prior), verdict))
        pipeline.set_verdict(self.store, prior, verdict)
        self.send(prior)
        self.add("How Boris Cherny uses Claude Code", verdict=judged(
            7, title_ru="Как разработчик работает с инструментом", summary_ru=method))
        editor = FakeEditor(duplicate_index=0)
        pipeline.check_repeats(self.store, [], CFG, editor)
        self.assertFalse(self.chosen_nids(cfg=CFG, llm=editor, digest=True))

    def test_retelling_of_method_already_shown_in_headline_is_not_a_new_workflow(self):
        event = "boris cherny claude code cloud sessions"
        method = "Борис Черный запускает Claude Code в облаке"
        self.send(self.add("Boris Cherny interview: Claude Code cloud sessions", verdict=judged(
            8, event, title_ru=method, summary_ru="Так разработчик проверяет сразу несколько проектов.")))
        later = self.add("How Boris Cherny uses Claude Code", verdict=judged(
            7, event, title_ru="Как разработчик работает с инструментом", summary_ru=method + "."))
        editor = FakeEditor(duplicate_index=0)
        pipeline.check_repeats(self.store, [], CFG, editor)
        self.assertFalse(self.chosen_nids(cfg=CFG, llm=editor, digest=True))
        self.assertEqual(self.status(later), "duplicate")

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


class PublicFeeds(StoreCase):
    def test_independent_public_feeds_keep_ai_cases_and_ignore_general_news(self):
        from unittest.mock import patch
        from newsbot import feeds, http
        from test_editorial import iso
        from test_source_expansion import SOURCES
        for name, title, description in (
                ("business_insider", "A former engineer bought a window cleaning franchise", "AI now takes bookings."),
                ("rozetked", "Алиса AI научилась управлять браузером", "Агент открывает нужное окно."),
                ("the_geek", "Codex получил сброс лимитов", "Пользователи сообщили о сбросе."),
                ("vals_ai", "Don’t max out Opus 5.6", "We compared high vs max effort and measured cost."),
                ("one_useful_thing", "An AI project at school", "A student built an app.")):
            with self.subTest(name=name):
                body = f"""<rss xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel>
                    <item><title>{title}</title><link>https://publisher.example/{name}</link>
                    <description>From a new article.</description><pubDate>{iso()}</pubDate>
                    <content:encoded>{description}</content:encoded></item>
                    <item><title>New phone colours</title><link>https://publisher.example/{name}/other</link>
                    <pubDate>{iso()}</pubDate></item></channel></rss>"""
                source = SOURCES[name]
                self.assertFalse(source.get("official"))
                with patch.object(feeds, "fetch", return_value=http.FetchResult(200, body.encode(), {})):
                    pipeline.collect(self.store, [source], CFG)
                    pipeline.collect(self.store, [source], CFG)
                rows = [r for r in self.store.pending() if r["source"] == name]
                self.assertEqual(len([r for r in rows if r["title"] == title]), 1)
                if name in ("business_insider", "rozetked", "the_geek"):
                    self.assertEqual(len(rows), 1)
                    self.assertFalse(rows[0]["extra"].get("author_article"))
                if name == "business_insider":
                    self.assertIn("AI now takes bookings", rows[0]["summary"])

    def collect_gallery(self, works):
        import json
        from html import escape
        from unittest.mock import patch
        from newsbot import feeds, http
        from test_editorial import iso
        from test_source_expansion import SOURCES
        source = SOURCES["openai_announcements"]
        now = iso(2)
        def entry(link, day, uid):
            return f"""<item><title>Astra – compete for OpenAI credits</title>
                <description>Submit at {link} by Jan 5.</description>
                <link>https://community.openai.com/t/astra/{uid}</link><pubDate>{day}</pubDate></item>"""
        host = "astra-games.ycombinator.com"
        feed = "<rss><channel>" + entry(host, now, 1) + entry(host, iso(16), 2) + entry(host+".invalid", now, 3) + "</channel></rss>"
        page = '<div data-page="' + escape(json.dumps(dict(props=dict(items=works, total=len(works))))) + '"></div>'
        def fetch(url, **kwargs):
            body = {source["url"]:feed, "https://astra-games.ycombinator.com/?sort=new":page}[url]
            return http.FetchResult(200, body.encode(), {})
        with patch.object(feeds, "fetch", side_effect=fetch) as wire:
            pipeline.collect(self.store, [source], CFG)
        self.assertEqual(wire.call_count, 2)
        row = next(r for r in self.store.pending() if r["url"].endswith("/1"))
        self.assertEqual(row["published"], now)
        return row

    def test_gallery_skips_invalid_unicode_without_losing_other_works_or_feed_items(self):
        row = self.collect_gallery([dict(title="Corrupt\ud800", url="https://games.test/bad"),
                                    dict(title="Broken", description="\udfff", url="https://games.test/bad2"),
                                    dict(title="Lunar racetrack", url="https://games.test/moon")])
        self.assertIn("Lunar racetrack", row["summary"])
        self.assertNotIn("Corrupt", row["summary"])
        self.assertNotIn("Broken", row["summary"])
        self.assertTrue(any(r["url"].endswith("/3") for r in self.store.pending()))

    def test_gallery_provides_real_examples_without_following_user_links_or_refreshing_the_contest(self):
        from newsbot import render
        row = self.collect_gallery([dict(title="Lunar racetrack", description="Race a rover on the Moon",
                                         url="https://games.test/moon"),
                                    dict(title="External post", url="https://x.com/1")])
        self.assertIn("Lunar racetrack", row["summary"])
        self.assertNotIn("External post", row["summary"])
        self.assertTrue(all("Lunar racetrack" not in r["summary"] for r in self.store.pending() if r != row))
        verdict = judged(6, post_score=8, rubric="story", verdict="send",
                         title_ru="Появились работы участников конкурса", summary_ru="Участник сделал лунную трассу.")
        pipeline.set_verdict(self.store, row["nid"], verdict)
        self.assertEqual(self.chosen_nids(cfg=CFG, ordinary=False, automatic=True), [row["nid"]])
        self.assertIn('href="https://astra-games.ycombinator.com/', render.item_card(row, verdict))

    def test_empty_markup_cannot_turn_a_prize_promotion_into_an_idea(self):
        row = self.collect_gallery([dict(title=title, description="Prize", url="https://games.test/work")
                                    for title in ("<b></b>", "&lt;i&gt;&lt;/i&gt;", "\u200b", "–")])
        pipeline.set_verdict(self.store, row["nid"], judged(
            8, post_score=9, rubric="story", title_ru="Анонсирован конкурс для участников",
            summary_ru="Организаторы обещают призы авторам лучших работ."))
        self.assertFalse(self.chosen_nids(cfg=CFG, automatic=True))
        self.assertNotIn("Галерея работ", row["summary"])


class WeeklyStories(StoreCase):
    def test_project_messaging_matches_english_and_russian_paraphrases(self):
        self.send(self.add("Claude adds cross-project messaging"))
        text = self.poll("Claude Code теперь может обмениваться сообщениями между проектами",
                         "Проекты Claude могут общаться друг с другом",
                         "В Claude добавили поиск между проектами",
                         "Codex adds cross-project messaging. Claude adds reminders.")
        self.assertIn("Вероятно доставлено · 2", text)
        self.assertIn("Недостаточно данных · 2", text)

    def test_cross_project_messaging_in_claude_is_probable_only_for_the_specific_feature(self):
        self.send(self.add("Anthropic Adds Cross-Project Messaging to Claude Apps in Beta"))
        self.send(self.add("How I use Claude Code for multiple projects"))
        text = self.poll("В Claude Code проектам разрешили общаться между собой",
                         "У Claude Code теперь больше проектов",
                         "В Codex проектам разрешили общаться между собой")
        self.assertIn("Доставлено по ссылке · 0 · Вероятно доставлено · 1", text)
        self.assertIn("вероятно №1", text)
        self.assertIn("Недостаточно данных · 2", text)

    def test_public_preview_counts_a_forwarded_post_once_and_survives_old_forwards(self):
        from datetime import datetime, timezone
        from newsbot import comparison
        self.send(self.add("Independent article"))
        message = {"text":"https://example.com/1",
                   "forward_origin":{"type":"channel", "chat":{"username":"sample"}, "message_id":1,
                                     "date":int(datetime.now(timezone.utc).timestamp())-3600}}
        comparison.forwarded(self.store, dict(message, has_protected_content=True), {})
        self.assertIn("Ссылок · 0", comparison.report(self.store))
        comparison.forwarded(self.store, message, {})
        self.assertIn("Ссылок · 1", comparison.report(self.store))
        text = self.poll('<a href="https://example.com/1">источник</a>', "Текст без ссылок")
        self.assertIn("Доставлено по ссылке · 1", text)
        self.assertIn("Недостаточно данных · 1", text)
        self.poll("Теперь без ссылки")
        comparison.forwarded(self.store, message, {})
        self.assertIn("Ссылок · 0", comparison.report(self.store))

    def test_edit_replaces_exact_links_topics_and_event_even_when_last_link_disappears(self):
        from newsbot import comparison
        self.send(self.add("Independent article"))
        self.send(self.add("Codex usage limits reset"))
        before = self.poll('Видео <a href="https://example.com/1">источник</a>')
        self.assertIn("Доставлено по ссылке · 1", before)
        self.assertIn("Видео · 1", before)
        after = self.poll('В Codex обнулили лимиты <a href="https://example.com/new">ссылка</a>')
        self.assertIn("Ссылок · 1 · найдено 0", after)
        self.assertIn("Доставлено по ссылке · 0 · Вероятно доставлено · 1", after)
        self.assertNotIn("Видео ·", after)
        linkless = self.poll("Другой пост без ссылки")
        self.assertIn("Ссылок · 0", linkless)
        self.assertIn("Недостаточно данных · 1", linkless)
        self.assertIn("Перешли", comparison.forwarded(self.store, {"text":"https://t.me/sample/1"}, {})[0])

    def poll(self, *posts):
        from unittest.mock import patch
        from newsbot import comparison, http
        from test_editorial import iso
        page = "".join(f'<div data-post="sample/{i}"><div class="tgme_widget_message_text">{body}</div>'
                       f'<time datetime="{iso(1)}"></time></div>' for i, body in enumerate(posts, 1))
        with patch.object(http, "fetch", return_value=http.FetchResult(200, page.encode(), {})):
            comparison.poll(self.store, {"comparison_channels":["sample"]})
        return comparison.report(self.store)

    def test_exact_and_possible_delivery_are_separate_and_posts_stay_out_of_news(self):
        self.add("OpenAI: Sound System Card", verdict=judged(2), status="rejected")
        self.send(self.add("Sound generation in ChatGPT and Codex"))
        self.send(self.add("OpenAI releases GPT-6.2 Cyber"))
        self.send(self.add("Introducing GPT-6.3"))
        pending = self.store.pending()
        text = self.poll('OpenAI добавила генерацию звука в ChatGPT и Codex. SecretMarker '
                         '<a href="https://example.com/1">источник</a>',
                         'OpenAI показали GPT-6.2 Cyber – SecretMarker',
                         'OpenAI показали GPT-6.4 Cyber',
                         'Просто обсуждаем ChatGPT',
                         'OpenAI показали GPT-6.2 Cyber. В Codex сбросили лимиты.')
        self.assertIn("Ссылок · 1 · найдено 1 · доставлено 0", text)
        self.assertIn("редактор пропустил", text)
        self.assertIn("Вероятно доставлено · 2", text)
        self.assertIn("№2", text)
        self.assertIn("№3", text)
        self.assertNotIn("№4", text)
        self.assertIn("Не найдено · 1", text)
        self.assertIn("Недостаточно данных · 1", text)
        self.assertIn("Неоднозначно · 1", text)
        self.assertNotIn("Медиана", text)
        self.assertNotIn("SecretMarker", text + "".join(self.store.db.iterdump()))
        self.assertEqual(self.store.pending(), pending)

    def test_weekly_distinguishes_sent_example_from_expiry_grouping_and_review(self):
        article = self.add("Claude Code и работа с агентами")
        self.send(article)
        self.add("Claude Code и работа с агентами", status="expired")
        self.add("Codex usage limits reset", status="stale")
        self.add("Anthropic updates Claude’s constitution", verdict=judged(4), status="rejected")
        self.send(self.add("Study: chatbots change medical advice under patient resistance"))
        self.send(self.add("Quoting Boris Cherny", summary="For Claude Code, we finished our six-month roadmap in weeks."))
        text = self.poll('Ссылка на интервью <a href="https://example.com/2">источник</a>',
                         "В Codex обнулили лимиты", "Anthropic обновила конституцию Claude",
                         "Чат-боты меняют медицинские советы, если пациент начинает спорить",
                         "Создатель Claude Code Борис Черный рассказал о сокращении сроков планирования")
        self.assertIn("в группе отправлена №1", text)
        self.assertIn("истёк срок публикации · без оценки", text)
        self.assertIn("редактор пропустил · 4/10", text)
        self.assertIn("Вероятно доставлено · 2", text)

    def test_new_product_and_version_survive_translation_but_different_actions_do_not(self):
        self.send(self.add("Asterion releases NightOwl-2.7"))
        self.send(self.add("How to prompt Claude Opus 5.6 according to its guide"))
        text = self.poll("Представили NightOwl 2.7", "Вышла NightOwl 2.8",
                         "Вышла Claude Opus 5.6", "Руководство по настройке Claude Opus 5.6")
        self.assertIn("Вероятно доставлено · 2", text)
        self.assertIn("Не найдено · 2", text)
        self.assertNotIn("NightOwl", "".join(r[0] for r in self.store.db.execute(
            "SELECT label FROM comparison_events")))

    def test_updated_post_and_old_checkpoint_do_not_leave_stale_event_data(self):
        from datetime import datetime, timedelta, timezone
        from unittest.mock import patch
        from newsbot import comparison
        self.send(self.add("Codex usage limits reset"))
        self.assertIn("Вероятно доставлено · 1", self.poll("Codex обновил лимиты – сброс уже идёт"))
        self.assertIn("Вероятно доставлено · 0", self.poll("Слух – Codex сбросит лимиты"))
        with patch.object(comparison, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.now(timezone.utc) + timedelta(days=8)
            comparison.prune(self.store)
        self.assertFalse(self.store.db.execute("SELECT * FROM comparison_events").fetchall())
