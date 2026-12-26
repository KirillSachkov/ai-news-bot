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
