from newsbot import render, pipeline
from newsbot.runner import Runner
from test_editorial import CFG, StoreCase, judged
from test_audit import Transport


class Posts(StoreCase):
    def test_article_preserves_two_paragraphs_and_drops_private_editor_notes(self):
        self.add("A new compression format")
        row = self.store.pending()[0]
        copy = {"title_ru":"Агенты получили новый формат хранения памяти",
                "summary_ru":"Инструмент хранит историю проекта в одном файле.\n\nФайл можно открыть локально без подключения к сервису. Для Кирилла это сигнал присмотреться к памяти."}
        card = render.item_card(row, copy, breaking=True)
        self.assertIn("</b>\n\nИнструмент",card)
        self.assertIn("файле.\n\nФайл",card)
        self.assertNotIn("Кирилла",card)
        self.assertNotIn("Срочно ·",card)

    def test_untranslated_pending_or_reserved_item_waits_without_spending_delivery(self):
        nid = self.add("Release 2.0", summary="Now supports ten providers.")
        self.store.set_score(nid,9)
        cfg = dict(CFG,digest_mode=True)
        self.assertEqual(pipeline.select_due(self.store,[],cfg,digest=True), [])
        self.store.kv_set("chat_id",1)
        self.store.reserve_digest([self.store.item(nid)])
        tg = Transport()
        self.assertEqual(Runner(tg,self.store,[],cfg).send_digest(), 0)
        self.assertEqual(self.status(nid), "pending")
        self.assertFalse(tg.messages)
        self.assertFalse(self.store.kv_get("digest_queue"))

    def test_unverified_attribution_cannot_be_inferred_from_the_headline(self):
        card = render.item_card({"title":"Хакеры из страны X атаковали сервис",
                 "summary":"Компания изучает сбой. По версии издания, за атакой могли стоять хакеры из страны X.",
                 "url":"https://example.org/news"})
        self.assertNotIn("<b>Хакеры из страны X атаковали сервис", card)

    def test_uncertain_source_cannot_be_made_definite_by_model_or_legacy_copy(self):
        row = {"title":"Rumor: RSA encryption has been broken", "summary":"Attribution is unconfirmed.",
               "url":"https://example.org/research"}
        self.assertFalse(render.item_card(row, {"title_ru":"Шифрование RSA взломано",
                             "summary_ru":"Компания сообщает, что отчёт опубликуют завтра."}))

    def test_mixed_language_or_malformed_cached_copy_cannot_break_the_next_article(self):
        row = {"title":"New release для Mac", "url":"https://example.org/launch"}
        for summary in (["ab"], "This framework now supports integration with модели."):
            self.assertFalse(render.item_card(row, {"title_ru":"Вышло новое приложение", "summary_ru":summary}))

    def test_invalid_answer_is_retried_instead_of_cached(self):
        from newsbot.llm import DeepSeek, LLMError
        from unittest.mock import patch
        editor = DeepSeek(api_key="test", store=self.store, profile="пост")
        editor._resolved = "test"
        item = {"uid":"article:test", "title":"Announcement"}
        with patch.object(editor, "_chat", return_value=('{"score":8,"verdict":"send"}',10,4)):
            with self.assertRaisesRegex(LLMError, "incomplete publication copy"):
                editor.judge(item)
        self.assertIsNone(editor.cached(editor.profile_tag + "|article:test"))

    def test_brief_prioritizes_developer_guides_and_grounded_launch_copy(self):
        from newsbot.llm import DeepSeek
        brief = DeepSeek(store=self.store, profile="Фокус на агентах").system_prompt()
        self.assertIn("гайд", brief)
        self.assertIn("способ проверки", brief)
        self.assertIn("условия доступа", brief)
        self.assertNotIn("за последние двое суток", brief)
