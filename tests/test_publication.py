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
