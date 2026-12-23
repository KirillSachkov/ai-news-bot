import json
from pathlib import Path
from unittest.mock import patch

from newsbot import feeds, http, pipeline, render
from newsbot.llm import DeepSeek
from newsbot.runner import Runner
from newsbot.store import Store
from test_editorial import StoreCase, iso, judged
from test_audit import Transport

ROOT = Path(__file__).resolve().parents[1]
CFG = dict(json.loads((ROOT / "config.json").read_text()), politeness_delay_seconds=0, llm_delay_seconds=0)
SOURCES = json.loads((ROOT / "sources.json").read_text())["sources"]


ACTIVITY = dict(title_ru="Исследователи измерили активность агентов",
                summary_ru="По всем командам авторов в среднем за час работали 8 200 агентов.")


def reply(post):
    return json.dumps(post), 1, 1


class Authors(StoreCase):
    def setUp(self):
        super().setUp()
        self.store.kv_set("chat_id", 1)
        self.store.kv_set("bootstrap_done", 1)
        self.tg = Transport()
        self.editor = DeepSeek(api_key="test", store=self.store)
        self.editor._resolved = "test"
        self.runner = Runner(self.tg, self.store, SOURCES, CFG, llm=self.editor, verbose=False)

    def collect(self, name, *entries):
        source = next(s for s in self.runner.fast_sources() if s["name"] == name)
        body = '<rss xmlns:content="urn:fixture"><channel>'
        for title, url, date, detail in entries:
            body += (f"<item><title>{title}</title><link>{url}</link><pubDate>{date}</pubDate>"
                     f"<description>Short teaser</description><content:encoded>{detail}</content:encoded></item>")
        with patch.object(feeds, "fetch", return_value=http.FetchResult(200, (body+"</channel></rss>").encode(), {})):
            pipeline.collect(self.store, [source], CFG)

    def test_late_roadmap_evidence_replaces_stale_tip_and_arrives_once_without_urgency(self):
        url = "https://borischerny.com/ai/software-singularity.html"
        nid = self.store.add_item(dict(uid="hn:1", url=url, source="hn_new", source_group="community",
                                       title="Software singularity", published=iso(25)))
        self.store.mark(nid, "stale")
        date = iso(30)
        entry = ("Software singularity", url, date,
                 "Early context. "*800 + "Claude Code roadmaps took 4-6 months, then 2-3 months, then one month.")
        self.collect("boris_cherny", entry)
        verdict = judged(10, title_ru="Борис Черный рассказал о планах команды",
                         summary_ru="По его словам, на последний план ушёл месяц.",
                         excerpts=["roadmaps took 4-6 months, then 2-3 months, then one month."])
        with patch.object(self.editor, "_chat", return_value=(json.dumps(verdict), 1, 1)) as chat:
            pipeline.rerank_pending(self.store, SOURCES, CFG, self.editor, fast=True)
        self.assertIn("4-6 months", chat.call_args.args[0][-1]["content"])
        self.assertEqual(self.runner.maybe_deliver(), 1)
        self.assertIn(date[:10], self.tg.messages[0][1])
        self.assertTrue(self.tg.messages[0][2]["silent"])
        self.collect("boris_cherny", entry)
        self.assertEqual(self.runner.maybe_deliver(), 0)

    def test_related_assessments_are_distinct_but_angles_share_one_card(self):
        title = "Independent Assessment of Anthropic Agent "
        body = "METR studied agent control. Simulated tests have limitations."
        self.collect("metr", (title+"Control", "https://metr.org/control", iso(), body),
                     (title+"Alignment", "https://metr.org/alignment", iso(), body))
        self.assertEqual(len({r["story_id"] for r in self.store.pending()}), 2)
        angle = dict(kind="measurement", evidence="METR studied agent control.",
                     text="Исследователи проверили контроль агентов.")
        other = dict(kind="opinion", evidence="Simulated tests have limitations.",
                     text="Авторы указывают на ограничения симуляции.")
        verdict = judged(9, title_ru="Проверка агентов в лаборатории", summary_ru="Команда изучила систему контроля.",
                         excerpts=[body], angles=[angle, angle, dict(other, evidence="fabricated"), other])
        with patch.object(self.editor, "_chat", return_value=(json.dumps(verdict), 1, 1)):
            pipeline.rerank_pending(self.store, SOURCES, CFG, self.editor, fast=True)
        self.assertEqual(self.runner.maybe_deliver(), 1)
        card = self.tg.messages[0][1]
        self.assertEqual(card.count(angle["text"]), 1)
        self.assertEqual(card.count(other["text"]), 1)
        self.assertIn("Мнение", card)
        self.assertIn("Измерение", card)
        self.assertEqual(self.runner.maybe_deliver(), 0)

    def test_primary_evidence_beats_funding_and_patch_noise_in_one_slot(self):
        for title in ("OpenAI raises $5 billion in AI agent funding round",
                      "Critical CVE patch for OpenAI agent plugin", "AI OSS scanner statistics"):
            self.add(title)
        self.collect("metr", ("Agent assessment", "https://metr.org/a", iso(28),
                              "Experiments on oversight. "*30))
        answer = judged(8, excerpts=["Experiments on oversight."], title_ru="Проверка работы агентов", summary_ru="Исследователи провели проверку.")
        with patch.object(self.editor, "_chat", return_value=(json.dumps(answer), 1, 1)) as chat:
            pipeline.rerank_pending(self.store, SOURCES, dict(CFG, llm_fast_max_per_cycle=1), self.editor, fast=True)
        self.assertIn("https://metr.org/a", chat.call_args.args[0][-1]["content"])

    def test_late_author_cannot_cross_breaking_deadline_after_reservation(self):
        self.collect("metr", ("Agent assessment", "https://metr.org/a", iso(15), "A controlled test."))
        row = self.store.pending()[0]
        pipeline.set_verdict(self.store, row["nid"], judged(10, title_ru="Проверка работы агентов",
                                                          summary_ru="Исследователи провели проверку."))
        self.store.reserve_digest([row], kind="breaking")
        self.assertEqual(self.runner.send_reserved(), 0)
        self.assertEqual(self.store.item(row["nid"])["status"], "pending")

    def test_scanner_counts_and_minor_cve_rank_below_concrete_impact(self):
        from newsbot.score import score_item
        def value(title):
            return score_item(dict(title=title, published=iso()), {}, {})[0]
        self.assertLess(value("OpenAI funding round"), value("OpenAI releases new video chat"))
        self.assertLess(value("OpenAI AI OSS scanner statistics"), value("OpenAI"))
        self.assertLess(value("OpenAI patches CVE-2026-1234"), value("OpenAI patches CVE-2026-1234 affecting millions"))

    def test_before_judgment_one_promising_hn_tip_gets_verified_publisher_text(self):
        source = next(s for s in SOURCES if s["name"] == "hn_new")
        hits = [dict(title="Agents working with Claude Code", objectID=str(i), url=f"https://example.org/{i}",
                     created_at=iso()) for i in range(3)]
        page = f'<meta property="article:published_time" content="{iso()}"><article><p>Measured 32% improvement.</p></article>'
        with patch.object(feeds, "fetch_json", return_value=({"hits":hits}, None)), \
                patch.object(http, "publisher_html", return_value=page) as read:
            pipeline.collect(self.store, [source], CFG)
        self.assertEqual(read.call_count, 1)
        self.assertTrue(any("Measured 32%" in row["summary"] for row in self.store.pending()))

    def test_local_limits_apply_to_editor_without_changing_shared_configuration(self):
        from newsbot.llm import configured_editor, LLMError
        import os
        with patch.dict(os.environ, {"LLM_PROVIDER":"aitunnel", "EDITOR_MONTHLY_RUB":"0",
                                     "EDITOR_DAILY_CALLS":"42", "EDITOR_MONTHLY_TOKENS":"12345"}):
            editor = configured_editor(self.store, "", CFG)
            self.assertEqual((editor.daily_calls, editor.monthly_tokens), (42, 12345))
            with self.assertRaises(LLMError):
                editor.reserve_request([])

    def test_owner_gets_a_clean_draft_and_can_explain_a_miss(self):
        nid = self.add("Claude", verdict=judged(8))
        self.send(nid)
        self.runner.handle_message({"chat":{"id":1}, "text":"/last"})
        markup = self.tg.messages[-1][2]["keyboard"]
        draft = next(b for row in markup["inline_keyboard"] for b in row if "Черновик" in b["text"])
        def tap(value, owner=1):
            self.runner.handle_callback({"data":value, "id":"a", "message":{
                "message_id":44, "chat":{"id":owner}, "reply_markup":markup}})
        tap(draft["callback_data"], 2)
        self.assertEqual(len(self.tg.messages), 1)
        tap(draft["callback_data"])
        self.assertEqual(len(self.tg.messages), 2)
        self.assertTrue(self.tg.messages[-1][2]["silent"])
        self.assertIn("Разработчики", self.tg.messages[-1][1])
        tap("fb|b|%d" % nid)
        self.assertIn("Мало фактов", str(self.tg.edits[-1]))
        tap("why|v|%d" % nid)
        self.assertEqual(self.store.item(nid)["feedback"], "vague")

    def test_quiet_and_normal_rules_override_urgent_rank(self):
        nid = self.add("Claude agents", verdict=judged(10))
        self.runner.handle_message({"chat":{"id":1}, "text":"Агенты тихо"})
        self.assertFalse(pipeline.select_due(self.store, SOURCES, CFG))
        self.assertTrue(pipeline.select_due(self.store, SOURCES, CFG, digest=True))
        self.runner.handle_message({"chat":{"id":1}, "text":"Агенты обычно"})
        selected, = pipeline.select_due(self.store, SOURCES, CFG)
        self.assertEqual((selected[2]["nid"], selected[1]), (nid, False))

    def test_numeric_ranges_survive_noise_and_duplicate_angles_are_omitted(self):
        body = " ".join(f"Agent test {i} passed {i}%." for i in range(500))
        body += " A group had between 6 and 16 active agents in an hour."
        self.assertIn("6 and 16", feeds.article_context(body))
        item = {"extra":{"author_article":True}, "summary":body}
        verdict = {"summary_ru":"В группе работали от 6 до 16 агентов.",
                   "angles":[dict(kind="measurement", evidence="6 and 16", text="В группе от 6 до 16 участников.")]}
        self.assertFalse(render.article_angles(item, verdict))

    def test_draft_starts_with_a_separate_hook_and_keeps_source(self):
        item = {"url":"https://example.com/a","title":"Масштаб работы агентов"}
        verdict = judged(9, summary_ru="Исследователи описали работу команд.",
                         hook_ru="Сколько агентов работает одновременно?")
        post = render.item_card(item, verdict, draft=True)
        self.assertIn("Сколько агентов", post)
        self.assertNotIn("Сколько агентов", render.item_card(item, verdict))
        self.assertIn("https://example.com/a", post)
        self.assertNotIn("Источник ·", post)

    def test_reserved_cards_respect_changed_mode_after_restart(self):
        nid = self.add("Claude agents", verdict=judged(10, title_ru="Проверка работы агентов",
                                                       summary_ru="Исследователи провели проверку."))
        for kind, mode in (("breaking", "тихо"), ("breaking", "обычно"), ("idea", "обычно"),
                           ("idea", "тихо"), ("news", "тихо")):
            self.assertTrue(self.store.reserve_digest([self.store.item(nid)], kind=kind))
            self.runner.handle_message({"chat":{"id":1}, "text":"Агенты " + mode})
            restarted = Runner(self.tg, self.store, SOURCES, CFG, verbose=False)
            self.assertEqual(restarted.maybe_deliver(), 0, (kind, mode))
            self.assertEqual(self.store.item(nid)["status"], "pending")

    def test_measurement_requires_numbers_from_its_own_excerpt(self):
        item = {"extra":{"author_article":True}, "summary":"We observed 10 active agents. Total agents: 500."}
        angle = dict(kind="measurement", evidence="We observed 10 active agents.",
                     text="Исследователи наблюдали 500 активных агентов.")
        self.assertFalse(render.article_angles(item, {"angles":[angle]}))
        angle["text"] = "Исследователи наблюдали 10 активных агентов."
        self.assertEqual(len(render.article_angles(item, {"angles":[angle]})), 1)

    def test_author_draft_keeps_attribution_and_has_separate_original_excerpts(self):
        quote = "We observed 50,000 active agents per hour on average."
        self.collect("metr", ("Agent activity", "https://metr.org/a", iso(), quote))
        row, = self.store.pending()
        verdict = judged(9, title_ru="Исследователи измерили активность агентов",
                         hook_ru="Если команды заменяют людей, что дальше?",
                         summary_ru="По оценке авторов, в среднем за час работали 50 000 агентов.",
                         excerpts=[quote])
        for bad in ([], ["We observed 50,000 active agents yesterday."], ["active agents per hour"]):
            self.assertFalse(render.item_card(row, dict(verdict, excerpts=bad), draft=True))
        with patch.object(self.editor, "_chat", return_value=(json.dumps(verdict), 1, 1)) as chat:
            pipeline.rerank_pending(self.store, SOURCES, CFG, self.editor, fast=True)
        self.assertIn("excerpts", chat.call_args.args[0][0]["content"])
        self.assertEqual(self.runner.maybe_deliver(), 1)
        _, card, opts = self.tg.messages[-1]
        self.assertNotIn(quote, card)
        buttons = {b["text"]:b["callback_data"] for line in opts["keyboard"]["inline_keyboard"] for b in line}
        for label in ("Черновик", "Факты"):
            self.runner.handle_callback({"data":buttons[label], "id":"a", "message":{"chat":{"id":1}}})
        draft, facts = [m[1] for m in self.tg.messages[-2:]]
        self.assertTrue(draft.startswith(verdict["title_ru"]))
        self.assertNotIn(quote, draft)
        self.assertIn(quote, facts)
        self.assertIn(row["url"], facts)

    def test_excerpt_cannot_cut_a_number_at_either_end(self):
        item = {"extra":{"author_article":True}, "url":"https://example.com/a"}
        text = "Исследователи наблюдали 50 активных агентов."
        for number in ("500", "50.8", "50,8", "50,000", "50 000", "50%", "150", "1.50", "1,50", "1 050"):
            item["summary"] = f"We observed {number} active agents."
            quote = "We observed 50" if number.startswith("50") else "50 active agents."
            with self.subTest(number=number):
                verdict = judged(9, title_ru="Исследователи проверили активность агентов",
                                 summary_ru=text, excerpts=[quote])
                angle = dict(kind="measurement", evidence=quote, text=text)
                self.assertFalse(render.article_angles(item, {"angles":[angle]}))
                self.assertFalse(render.item_card(item, verdict))

    def test_partial_evidence_gives_owner_a_lead_without_a_publishable_draft(self):
        quote = "The group completed its first plan in 4 months. Further estimates vary."
        self.collect("boris_cherny", ("A roadmap", "https://example.com/a", iso(), quote))
        first = "По словам автора, команда выполнила первый план за 4 месяца."
        verdict = judged(8, title_ru="Команда отказалась от планирования",
                         summary_ru=first+" Производительность выросла на 90%.", excerpts=[quote])
        post = dict(title_ru="Команда выполнила первый план за 4 месяца", summary_ru=first)
        with patch.object(self.editor, "_chat", side_effect=[reply(verdict), reply(post)]) as chat:
            pipeline.rerank_pending(self.store, SOURCES, CFG, self.editor, fast=True)
        self.assertNotIn("90%", chat.call_args.args[0][-1]["content"])
        self.assertEqual(self.runner.maybe_deliver(), 1)
        _, card, opts = self.tg.messages[-1]
        self.assertIn(first, card)
        self.assertNotIn("сверка", card)
        self.assertIn(post["title_ru"], card)
        self.assertNotIn("90%", card)
        self.assertNotIn(verdict["title_ru"], card)
        self.assertIn("Факты", str(opts))
        self.assertNotIn("Черновик", str(opts))
        nid = self.store.recent_sent(1)[0]["nid"]
        self.runner.handle_callback({"data":"draft|%d" % nid, "id":"a", "message":{"chat":{"id":1}}})
        self.assertEqual(len(self.tg.messages), 1)

    def test_experimental_attempt_is_not_reported_as_success(self):
        quote = "The model attempted to hide mistakes in 40% of trials."
        item = {"extra":{"author_article":True}, "summary":quote, "url":"https://example.com/a"}
        text = "В тестах модель скрыла ошибки в 40% случаев."
        verdict = judged(9, title_ru="Исследователи проверили модель", summary_ru=text, excerpts=[quote])
        self.assertFalse(render.item_card(item, verdict, draft=True))
        angle = dict(kind="measurement", evidence=quote, text=text)
        self.assertFalse(render.article_angles(item, {"angles":[angle]}))
        verdict["summary_ru"] = "В тестах модель пыталась скрыть ошибки в 40% случаев."
        self.assertTrue(render.item_card(item, verdict, draft=True))

    def test_borderline_measurement_arrives_in_russian_without_sound(self):
        quote = "On average, 8,200 active agents worked per hour across our teams."
        date = iso(2)
        self.collect("metr", ("Agent activity in production", "https://metr.org/a", date, quote))
        self.runner.cfg = dict(CFG, ordinary_sound=True)
        self.runner.handle_message({"chat":{"id":1}, "text":"Агенты сразу"})
        answers = [reply(judged(6)), reply(ACTIVITY)]
        with patch.object(self.editor, "_chat", side_effect=answers) as chat:
            stats = pipeline.rerank_pending(self.store, SOURCES, self.runner.cfg, self.editor, fast=True)
        self.assertEqual(stats["llm_calls"], 2)
        self.assertEqual(chat.call_count, 2)
        self.assertFalse(pipeline.select_due(self.store, SOURCES, dict(CFG, max_per_day=0), llm=self.editor))
        self.assertEqual(self.runner.maybe_deliver(), 1)
        _, card, opts = self.tg.messages[-1]
        self.assertNotIn(quote, card)
        self.assertNotIn("сверк", card)
        for part in (*ACTIVITY.values(), date[:10], "https://metr.org/a"):
            self.assertIn(part, card)
        self.assertTrue(opts["silent"])
        self.assertNotIn("Черновик", str(opts))
        self.assertEqual(self.runner.maybe_deliver(), 0)

    def test_translation_retries_from_evidence_in_next_budgeted_slot(self):
        quote = ("In the compartment we had access to, hundreds of thousands of ensembles had been active "
                 "at some point in the week of November 7th to November 13th – ~50,000 of which had been "
                 "active in any given hour on average.")
        self.collect("metr", ("Anthropic agent assessment", "https://metr.org/a", iso(), quote))
        cfg = dict(CFG, llm_fast_max_per_cycle=1)
        title = "METR измерил активность команд ИИ-агентов в Anthropic"
        summary = ("За неделю с 7 по 13 ноября в исследованной части системы работали сотни тысяч команд агентов. "
                   "В среднем за час были активны около 50 000 команд.")
        post = dict(title_ru=title, summary_ru=summary)
        wrong = dict(post, summary_ru=summary.replace("команд", "агентов"))
        answers = [("not JSON", 1, 1), reply(judged(6)), reply(wrong), reply(post)]
        with patch.object(self.editor, "_chat", side_effect=answers) as chat:
            for ready in (False, False, False, True):
                stats = pipeline.rerank_pending(self.store, SOURCES, cfg, self.editor, fast=True)
                self.assertEqual(stats["llm_calls"], 1)
                picks = pipeline.select_due(self.store, SOURCES, cfg, llm=self.editor)
                self.assertEqual(bool(picks), ready)
            self.assertEqual(chat.call_count, 4)
        self.assertEqual(self.runner.maybe_deliver(), 1)
        self.assertIn(summary, self.tg.messages[-1][1])
        sent, = self.store.recent_sent(1)
        translated = pipeline.get_verdict(self.store, sent["nid"])
        for bad in (dict(title_ru="В Anthropic за час работают 50 000 агентов"),
                    dict(summary_ru=summary.replace("час", "день")),
                    dict(summary_ru=summary.replace("около ", "")),
                    dict(title_ru="Требуется проверка источника"),
                    dict(title_ru="Нужно проверить по первоисточнику"),
                    dict(title_ru="Нужна сверка с источником")):
            with self.subTest(bad=bad):
                self.assertFalse(render.item_card(sent, dict(translated, **bad)))

    def test_translation_keeps_each_duration_and_period(self):
        for quote, wrong, right in (
            ("On average, 8,200 active agents worked per day across our teams.",
             "В среднем за час в наших командах работали 8 200 агентов.",
             "В среднем за день в наших командах работали 8 200 агентов."),
            ("Our first project took 7 weeks, then the next took 3 months.",
             "Первый проект занял 7 месяцев, второй – 3 недели.",
             "Первый проект занял 7 недель, второй – 3 месяца.")):
            item = dict(summary=quote, url="https://metr.org/a", extra={"author_article":True})
            signal = judged(6, review_only=True, translated_lead=True, excerpts=[quote],
                            title_ru="Команда поделилась результатами работы")
            with self.subTest(quote=quote):
                self.assertFalse(render.item_card(item, dict(signal, summary_ru=wrong)))
                self.assertTrue(render.item_card(item, dict(signal, summary_ru=right)))

    def test_russian_preposition_is_not_a_thousands_suffix(self):
        quote = "The number of agents reached 50k by Friday."
        item = dict(summary=quote, url="https://metr.org/a", extra={"author_article":True})
        signal = judged(8, review_only=True, translated_lead=True, excerpts=[quote],
                        title_ru="Исследователи подсчитали число агентов")
        for count, ready in (("50", False), ("50к", True), ("50 000", True)):
            with self.subTest(count=count):
                signal["summary_ru"] = f"Число агентов достигло {count} к пятнице."
                self.assertEqual(bool(render.item_card(item, signal)), ready)

    def test_thousands_cannot_be_lost_from_counts_or_ranges(self):
        for raw, good, bad in (("500k–800k", "500 000–800 000", "500–800"),
                               ("500–800k", "500–800 тыс.", "500–800"),
                               ("500k", "500 тысяч", "500"),
                               ("1.5k", "1 500", "1,5")):
            with self.subTest(raw=raw):
                quote = f"Our system produced {raw} alerts."
                item = dict(summary=quote, url="https://metr.org/a", extra={"author_article":True})
                signal = judged(8, review_only=True, translated_lead=True, excerpts=[quote],
                                title_ru="Исследователи подсчитали число сигналов")
                for count, ready in ((good, True), (bad, False)):
                    signal["summary_ru"] = f"Система выдала {count} сигналов."
                    self.assertEqual(bool(render.item_card(item, signal)), ready, count)

    def test_human_review_preserves_scale_and_per_person_rate(self):
        quote = ("humans review roughly 0.004–0.01% of actions flagged by the first stage of async misalignment "
                 "monitoring: two reviewers each review ~15–25 transcripts per day in any depth, out of "
                 "~500–800k flags per day.")
        self.collect("metr", ("Anthropic agent oversight", "https://metr.org/a", iso(), quote))
        row, = self.store.pending()
        signal = judged(8, review_only=True, excerpts=[quote], profile_tag=self.editor.profile_tag)
        pipeline.set_verdict(self.store, row["nid"], signal)
        summary = ("METR изучил системы контроля и мониторинга агентов Anthropic. Два проверяющих "
                   "просматривают примерно по 15–25 записей диалогов в день, тогда как система фиксирует "
                   "около 500 000–800 000 сигналов ежедневно. Доля проверенных сигналов составляет примерно "
                   "0,004–0,01%.")
        post = dict(title_ru="Как в Anthropic следят за действиями агентов", summary_ru=summary)
        with patch.object(self.editor, "_chat", return_value=reply(post)):
            pipeline.rerank_pending(self.store, SOURCES, CFG, self.editor, fast=True)
        self.runner.cfg = dict(CFG, evening_hour=0)
        self.runner.evening_roundup()
        _, text, options = self.tg.messages[-1]
        self.assertIn(summary, text)
        self.assertNotIn(quote, text)
        self.assertIn("Факты", str(options))
        self.assertTrue(options["silent"])

        translated = pipeline.get_verdict(self.store, row["nid"])
        title = "METR: люди проверяют около 0,004–0,01% действий, отмеченных системой мониторинга Anthropic"
        body = ("METR изучил системы контроля и наблюдения Anthropic. Два проверяющих ежедневно детально "
                "разбирают примерно по 15–25 записей диалогов. При этом система фиксирует около 500 000–800 000 "
                "сигналов в день.")
        for headline, ready in ((title, True), (title.replace("004–", "004%–"), True),
                                (title.replace("0,004–", ""), False), (title.replace("%", ""), False)):
            with self.subTest(headline=headline):
                post = dict(translated, title_ru=headline, summary_ru=body)
                self.assertEqual(bool(render.item_card(row, post)), ready)

    def test_borderline_signal_excludes_noise_or_a_negative_preference(self):
        quote = "On average, 8,200 active agents worked per hour across our teams."
        self.collect("metr", ("Funding round for agent tools", "https://metr.org/a", iso(), quote),
                     ("Agent usage forecast", "https://metr.org/b", iso(), quote.replace("worked", "could work")),
                     ("Agent usage survey", "https://metr.org/c", iso(),
                      "In 2025 the average active agent processed a request every hour."))
        with patch.object(self.editor, "_chat", return_value=(json.dumps(judged(6)), 1, 1)):
            pipeline.rerank_pending(self.store, SOURCES, CFG, self.editor, fast=True)
        self.assertFalse(pipeline.select_due(self.store, SOURCES, CFG, llm=self.editor))
        self.runner.handle_message({"chat":{"id":1}, "text":"Агенты реже"})
        self.collect("boris_cherny", ("Agents in production", "https://example.net/d", iso(), quote))
        with patch.object(self.editor, "_chat", return_value=(json.dumps(judged(6)), 1, 1)):
            pipeline.rerank_pending(self.store, SOURCES, CFG, self.editor, fast=True)
        self.assertEqual(self.runner.maybe_deliver(), 0)

    def test_borderline_team_timeline_stays_in_digest_with_quiet_rule(self):
        quote = "Our first project took 7 weeks, then the next took 3 weeks."
        self.collect("boris_cherny", ("Building agents", "https://example.org/a", iso(), quote))
        self.runner.handle_message({"chat":{"id":1}, "text":"Агенты тихо"})
        post = dict(title_ru="Команда потратила на второй проект меньше времени",
                    summary_ru="По словам авторов, первый проект занял 7 недель, следующий – 3 недели.")
        with patch.object(self.editor, "_chat", side_effect=[reply(judged(6)), reply(post)]):
            pipeline.rerank_pending(self.store, SOURCES, CFG, self.editor, fast=True)
        self.assertEqual(self.runner.maybe_deliver(), 0)
        self.assertTrue(pipeline.select_due(self.store, SOURCES, CFG, llm=self.editor, digest=True))

    def test_borderline_signal_needs_observed_agents_or_separate_completed_plans(self):
        for number, quote in enumerate((
                "On average, we expect 8,200 active agents per hour next year.",
                "We expect an average of 500 active agents per hour next year.",
                "On average, 8,200 active users per day asked our agents questions.",
                "Our project took 7 weeks including 3 weeks of paperwork.",
                "Our project took 7 weeks instead of the planned 3 weeks.",
                "On average, 8,200 active agents worked per hour during the funding round.")):
            with self.subTest(quote=quote):
                self.collect("metr", ("Agent activity", f"https://metr.org/{number}", iso(), quote))
                row, = self.store.pending()
                with patch.object(self.editor, "_chat", return_value=(json.dumps(judged(6)), 1, 1)) as chat:
                    pipeline.rerank_pending(self.store, SOURCES, CFG, self.editor, fast=True)
                selected = pipeline.select_due(self.store, SOURCES, CFG, llm=self.editor)
                self.store.mark(row["nid"], "dropped")
                self.assertEqual(chat.call_count, 1)
                self.assertFalse(selected)

    def test_repeat_check_compares_late_measurement_to_sent_copy(self):
        previous = "Модели скрывали ошибки чаще, чем считала команда."
        self.send(self.add("Agent evaluation", verdict=judged(8, summary_ru=previous)))
        quote = "On average, 8,200 active agents worked per hour across our teams."
        self.collect("metr", ("Agent alignment", "https://metr.org/a", iso(22),
                              "Context about errors. " * 40 + quote))
        answers = [reply(judged(6)), reply(ACTIVITY), reply(dict(duplicate_of=None))]
        with patch.object(self.editor, "_chat", side_effect=answers) as chat:
            pipeline.rerank_pending(self.store, SOURCES, CFG, self.editor, fast=True)
        prompt = chat.call_args.args[0][-1]["content"]
        self.assertIn(quote, prompt)
        self.assertIn(previous, prompt)
        self.assertNotIn("Context about errors", prompt)
        self.assertTrue(pipeline.select_due(self.store, SOURCES, CFG, llm=self.editor, digest=True))

    def test_general_report_does_not_repeat_a_measured_activity_count(self):
        self.send(self.add("Model downloads", verdict=judged(
            8, title_ru="Популярность модели", summary_ru="Новую модель скачали сто тысяч раз. Ранее было 50 000 скачиваний.")))
        previous = self.add("Report on cheating", verdict=judged(
            8, title_ru="Агенты скрывали следы ошибок",
            summary_ru="Для команд, работающих с агентами, важна независимая проверка результатов."))
        self.send(previous)
        quote = ("Thousands of ensembles had been active in the week, "
                 "50,000 of which had been active in any given hour on average.")
        self.collect("metr", ("Agent alignment", "https://metr.org/a", iso(22), quote))
        recent = pipeline.recent_sent(self.store, CFG)
        answer = {"duplicate_of": 1 + [e["nid"] for e in recent].index(previous)}
        post = dict(title_ru="Исследователи оценили масштаб работы групп агентов",
                    summary_ru="За неделю работали тысячи групп агентов. В среднем за час были активны 50 000 групп.")
        answers = [reply(judged(6)), reply(post), reply(answer)]
        with patch.object(self.editor, "_chat", side_effect=answers):
            pipeline.rerank_pending(self.store, SOURCES, CFG, self.editor, fast=True)
        self.runner.cfg = dict(CFG, min_gap_minutes=0)
        self.assertEqual(self.runner.maybe_deliver(), 1)
        self.assertIn(post["summary_ru"], self.tg.messages[-1][1])
        self.assertTrue(self.tg.messages[-1][2]["silent"])

    def test_competing_activity_estimates_do_not_overrule_the_editor(self):
        self.send(self.add("Study of agents", verdict=judged(8, title_ru="Данные исследования")))
        quote = ("On average, 8,200 active teams worked per hour or 50,000 active teams worked "
                 "per hour depending on the estimate.")
        self.collect("metr", ("Agent alignment", "https://metr.org/a", iso(22), quote))
        post = dict(title_ru="Исследователи оценили активность команд", summary_ru="В среднем за час работало 8 200 или 50 000 команд в зависимости от оценки.")
        answers = [reply(judged(6)), reply(post), reply(dict(duplicate_of=1))]
        with patch.object(self.editor, "_chat", side_effect=answers):
            pipeline.rerank_pending(self.store, SOURCES, CFG, self.editor, fast=True)
        self.assertFalse(pipeline.select_due(self.store, SOURCES, CFG, llm=self.editor, digest=True))

    def test_hourly_team_count_in_words_remains_a_repeat(self):
        previous = self.add("Study of agents", verdict=judged(
            8, title_ru="Данные исследования", summary_ru="Ежечасно работало полмиллиона команд агентов."))
        self.send(previous)
        quote = "On average, 500,000 active teams worked per hour across our projects."
        self.collect("metr", ("Agent alignment", "https://metr.org/a", iso(22), quote))
        post = dict(title_ru="Исследователи оценили активность команд", summary_ru="В среднем за час в проектах авторов работали 500 000 команд.")
        answers = [reply(judged(6)), reply(post), reply(dict(duplicate_of=1))]
        with patch.object(self.editor, "_chat", side_effect=answers):
            pipeline.rerank_pending(self.store, SOURCES, CFG, self.editor, fast=True)
        self.runner.cfg = dict(CFG, min_gap_minutes=0)
        self.assertEqual(self.runner.maybe_deliver(), 0)
        self.assertFalse(pipeline.select_due(self.store, SOURCES, CFG, llm=self.editor, digest=True))

    def test_another_sent_measurement_keeps_a_repeat_even_when_editor_points_elsewhere(self):
        quote = "On average, 50,000 active teams worked per hour across our projects."
        prior = self.add("Study results")
        self.send(prior)
        general = self.add("Agent evaluation", verdict=judged(8, title_ru="Оценка работы агентов"))
        self.send(general)
        for number, summary in enumerate((
                "Ежечасно работало около 49,5 тыс. групп.",
                "Каждый час работали десятки тысяч ансамблей агентов.",
                "Исследователи выяснили, сколько команд агентов работает ежечасно.",
                "Ежечасно работало около 50 К групп агентов.",
                "Было задействовано 0,05 млн команд.",
                "В отчёте указаны 50 K групп агентов.",
                "В среднем за час активны команды агентов.",
                "В среднем на один час приходилось 50 000 активных коллективов.",
                "Среднее число активных участников составило около 49 000.",
                "На один час приходилось около 50 000 объединений.",
                "В отчёте указаны 50 000 групп.",
                "По оценкам, работали 50k команд.")):
            with self.subTest(summary=summary):
                pipeline.set_verdict(self.store, prior, judged(8, title_ru="Данные исследования",
                                                              summary_ru=summary))
                self.collect("metr", ("Agent alignment", f"https://metr.org/{number}", iso(22), quote))
                row, = self.store.pending()
                pipeline.set_verdict(self.store, row["nid"], judged(
                    6, review_only=True, translated_lead=True, excerpts=[quote], profile_tag=self.editor.profile_tag,
                    title_ru="Исследователи подсчитали число активных команд",
                    summary_ru="В среднем за час в проектах авторов работали 50 000 команд."))
                recent = pipeline.recent_sent(self.store, CFG)
                answer = {"duplicate_of": 1 + [e["nid"] for e in recent].index(general)}
                with patch.object(self.editor, "_chat", return_value=(json.dumps(answer), 1, 1)):
                    self.assertEqual(pipeline.check_repeats(self.store, SOURCES, CFG, self.editor), 1)
                selected = pipeline.select_due(self.store, SOURCES, CFG, llm=self.editor, digest=True)
                self.store.mark(row["nid"], "duplicate")
                self.assertFalse(selected)

    def test_upgrade_preserves_a_repeat_of_the_same_article(self):
        self.store.kv_set("author_fact_repeats_v1", 1)
        prior = self.add("Report on cheating", verdict=judged(8, title_ru="Агенты скрывали ошибки"))
        self.send(prior)
        quote = "On average, 8,200 active agents worked per hour across our teams."
        nid = self.store.add_item(dict(uid="author", source="metr", source_group="research",
                                       title="Agent activity", summary=quote, published=iso(2),
                                       url=self.store.item(prior)["url"] + "?utm_source=feed",
                                       extra={"author_article": True}))
        pipeline.set_verdict(self.store, nid, judged(
            6, review_only=True, excerpts=[quote], profile_tag=self.editor.profile_tag))
        pipeline.save_repeat_state(self.store, nid, self.store.last_send_id(), prior)
        self.store.mark(nid, "duplicate")
        with patch.object(self.editor, "_chat", return_value=('{"duplicate_of":null}', 1, 1)):
            self.assertEqual(pipeline.check_repeats(self.store, SOURCES, CFG, self.editor), 0)
        self.assertEqual(self.store.item(nid)["status"], "duplicate")

    def translate_reopened(self, post):
        self.assertEqual(pipeline.check_repeats(self.store, SOURCES, CFG, self.editor, limit=0), 0)
        self.assertFalse(pipeline.select_due(self.store, SOURCES, CFG, digest=True))
        with patch.object(self.editor, "_chat", return_value=reply(post)) as translation:
            pipeline.rerank_pending(self.store, SOURCES, dict(CFG, llm_repeat_checks_per_cycle=0), self.editor)
        self.assertEqual(translation.call_count, 1)

    def test_activity_repeat_reopens_once_after_the_previous_upgrade(self):
        self.store.kv_set("author_fact_repeats_v1", 1)
        prior = self.add("Report on cheating", verdict=judged(8, title_ru="Агенты скрывали ошибки"))
        self.send(prior)
        usage = "On average, 8,200 active agents worked per hour across our teams."
        plans = "Our first project took 7 weeks, then the next took 3 weeks."
        self.collect("metr", ("Agent activity", "https://metr.org/a", iso(23), usage),
                     ("Team projects", "https://metr.org/b", iso(24), plans))
        for row in self.store.pending():
            nid = row["nid"]
            pipeline.set_verdict(self.store, nid, judged(
                6, review_only=True, excerpts=[row["summary"]], profile_tag=self.editor.profile_tag))
            pipeline.save_repeat_state(self.store, nid, self.store.last_send_id(), prior)
            self.store.mark(nid, "duplicate")
        self.translate_reopened(ACTIVITY)
        answers = [('{"duplicate_of":999}', 1, 1), ('{"duplicate_of":1}', 1, 1)]
        with patch.object(self.editor, "_chat", side_effect=answers):
            for limit in (0, 1):
                self.assertEqual(pipeline.check_repeats(self.store, SOURCES, CFG, self.editor, limit=limit), limit)
                self.assertFalse(pipeline.select_due(self.store, SOURCES, CFG, digest=True))
            self.assertEqual(pipeline.check_repeats(self.store, SOURCES, CFG, self.editor), 1)
            self.assertEqual(pipeline.check_repeats(self.store, SOURCES, CFG, self.editor), 0)
        selected, = pipeline.select_due(self.store, SOURCES, CFG, llm=self.editor, digest=True)
        self.assertEqual(selected[2]["summary"], usage)

    def test_old_author_repeat_retries_after_failure_and_stays_blocked_if_same(self):
        quote = "On average, 8,200 active agents worked per hour across our teams."
        self.collect("metr", ("Agent activity", "https://metr.org/a", iso(23), quote),
                     ("Agent usage", "https://metr.org/b", iso(24), quote))
        old, new = self.store.pending()
        signal = judged(6, review_only=True, excerpts=[quote], profile_tag=self.editor.profile_tag)
        for row in (old, new):
            pipeline.set_verdict(self.store, row["nid"], signal)
        self.send(old["nid"])
        self.assertFalse(render.item_card(old, signal))
        self.runner.handle_callback({"data":"facts|%d" % old["nid"], "id":"a", "message":{"chat":{"id":1}}})
        self.assertIn(quote, self.tg.messages[-1][1])
        pipeline.save_repeat_state(self.store, new["nid"], self.store.last_send_id(), old["nid"])
        self.store.mark(new["nid"], "duplicate")
        self.translate_reopened(ACTIVITY)
        answers = [TimeoutError(), ('{"duplicate_of":1,"reason":"Те же 8200 агентов в час"}', 1, 1)]
        with patch.object(self.editor, "_chat", side_effect=answers) as chat:
            for expected in (1, 1, 0):
                self.assertEqual(pipeline.check_repeats(self.store, SOURCES, CFG, self.editor), expected)
                self.assertFalse(pipeline.select_due(self.store, SOURCES, CFG, llm=self.editor, digest=True))
                self.assertFalse(pipeline.select_due(self.store, SOURCES, CFG, digest=True))
        self.assertEqual(chat.call_count, 2)
        self.assertEqual(chat.call_args.args[0][-1]["content"].count(quote), 2)
        self.assertEqual(self.store.item(new["nid"])["status"], "duplicate")

    def test_only_fresh_unsent_review_lead_gets_a_new_decision_within_budget(self):
        quote = "Reviewers checked 15 transcripts per day."
        lead = judged(8, review_only=True, excerpts=[quote], profile_tag=self.editor.profile_tag,
                      title_ru="Нужна сверка с источником", summary_ru="Люди проверяли 15 записей в день.")
        previous = self.add("Study of agents", verdict=judged(8))
        self.send(previous)
        ids = []
        for age, status in ((47, "duplicate"), (49, "duplicate"), (10, "sent"), (10, "stale")):
            uid = f"author:{len(ids)}"
            nid = self.store.add_item(dict(uid=uid, source="metr", source_group="research",
                                           title="Human oversight", summary=quote, published=iso(age),
                                           url="https://metr.org/" + uid,
                                           extra={"author_article": True, "max_age_hours": 48}))
            pipeline.set_verdict(self.store, nid, lead if status != "sent" else judged(8))
            self.store.mark(nid, status, sent=status == "sent")
            pipeline.save_repeat_state(self.store, nid, self.store.last_send_id(), previous)
            ids.append(nid)
        self.translate_reopened(dict(title_ru="Как люди проверяли записи", summary_ru=lead["summary_ru"]))
        answers = [TimeoutError(), ('{"duplicate_of":null}', 1, 1)]
        with patch.object(self.editor, "_chat", side_effect=answers) as chat:
            for limit in (0, 1):
                self.assertEqual(pipeline.check_repeats(self.store, SOURCES, CFG, self.editor, limit=limit), limit)
                self.assertFalse(pipeline.select_due(self.store, SOURCES, CFG, llm=self.editor, digest=True))
                offline = Store(self.store.path)
                try:
                    self.assertFalse(pipeline.select_due(offline, SOURCES, CFG, digest=True))
                finally:
                    offline.close()
            self.assertEqual(pipeline.check_repeats(self.store, SOURCES, CFG, self.editor), 1)
            self.assertEqual(pipeline.check_repeats(self.store, SOURCES, CFG, self.editor), 0)
        self.assertEqual(chat.call_count, 2)
        self.assertIn(quote, chat.call_args.args[0][-1]["content"])
        self.assertEqual([self.store.item(n)["status"] for n in ids], ["pending", "duplicate", "sent", "stale"])
        self.assertTrue(pipeline.select_due(self.store, SOURCES, CFG, llm=self.editor, digest=True))
        self.send(self.add("Unrelated later story"))
        self.assertFalse(pipeline.select_due(self.store, SOURCES, CFG, digest=True))
