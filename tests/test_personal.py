import unittest
from unittest.mock import patch
from newsbot import llm
from test_editorial import StoreCase

class EditorContract(StoreCase):
    def test_tunnel_pins_model_and_reserves_attempts_before_transport(self):
        with patch.dict("os.environ", {"AITUNNEL_API_KEY": "unit", "LLM_PROVIDER":"aitunnel"}, clear=True):
            editor = llm.configured_editor(self.store, "profile", {"editor_daily_calls":1})
        self.assertEqual(editor.resolve_model(), "deepseek-v4.1-flash")
        with patch("urllib.request.urlopen", side_effect=OSError("offline")) as transport:
            with self.assertRaises(llm.LLMError):
                editor._chat([{"role":"user","content":"test"}])
            with self.assertRaises(llm.LLMError):
                editor._chat([{"role":"user","content":"next"}])
            self.assertEqual(transport.call_count, 1)
        self.assertEqual(editor.usage_today()["attempts"], 1)

class PersonalProfile(StoreCase):
    def test_owner_can_change_priorities_and_undo(self):
        from newsbot.runner import Runner
        from test_audit import Transport
        from newsbot import preferences
        self.store.kv_set("chat_id",1)
        tg = Transport()
        runner = Runner(tg,self.store,[],{})
        msg = lambda text: runner.handle_message({"chat":{"id":1}, "text":text})
        msg("Меньше новостей про инвестиции. Про изменение лимитов моих подписок присылай сразу.")
        rules = preferences.rules(self.store)
        self.assertEqual(preferences.priority(rules, {"title":"Codex usage limits changed"}), "urgent")
        self.assertEqual(preferences.priority(rules, {"title":"AI funding round"}), "less")
        msg("/undo")
        self.assertEqual(preferences.rules(self.store), [])

class Prices(StoreCase):
    def test_baseline_then_comparable_price_change_once(self):
        from newsbot import pricing
        source = {"name":"cursor_prices","url":"https://cursor.com/pricing","product":"Cursor","plans":["Plus"]}
        observed = pricing.observations(source, "<h2>Plus</h2><b>$8</b><span>/month</span>")
        self.assertEqual(pricing.changes(self.store,source,observed), [])
        later = pricing.observations(source, "<h2>Plus</h2><b>$9</b><span>/month</span>")
        items = pricing.changes(self.store,source,later)
        self.assertIn("$8 → $9", items[0]["title"])
        self.assertEqual(pricing.changes(self.store,source,later), [])

class DigestContract(StoreCase):
    def test_digest_sends_a_separate_card_and_vote_row_for_each_story(self):
        from newsbot.runner import Runner
        from test_audit import Transport
        from test_editorial import judged, CFG
        self.store.kv_set("chat_id", 1)
        self.store.kv_set("bootstrap_done", "yes")
        for title in ("Cursor workflows", "MCP context compression"):
            self.add(title, verdict=judged(8,title))
        tg = Transport()
        runner = Runner(tg,self.store,[],dict(CFG,digest_mode=True,digest_items=5))
        self.assertEqual(runner.maybe_deliver(),0)
        self.assertEqual(runner.send_digest(),2)
        self.assertEqual(len(tg.messages),2)
        self.assertEqual([m[2]["silent"] for m in tg.messages], [False, True])
        for _, text, options in tg.messages:
            self.assertTrue(text.startswith("<b>"))
            votes, save = options["keyboard"]["inline_keyboard"]
            self.assertEqual(len(votes), 3)
            self.assertEqual(save[0]["text"], "Напишу пост")
            self.assertIn("\n\n", text)
        self.assertNotEqual(tg.messages[0][2]["keyboard"], tg.messages[1][2]["keyboard"])
        self.assertEqual(runner.send_digest(),0)

class AuthorSources(StoreCase):
    def test_follow_unfollow_persists_and_controls_collection(self):
        from newsbot.runner import Runner
        from test_audit import Transport
        self.store.kv_set("chat_id",1)
        def runner(): return Runner(Transport(),self.store,[],{})
        r = runner()
        r.handle_message({"chat":{"id":1},"text":"/follow simonwillison.net"})
        self.assertIn("simonwillison.net", [s.get("handle") for s in runner().sources])
        r.handle_message({"chat":{"id":1},"text":"/unfollow simonwillison.net"})
        self.assertEqual(runner().sources,[])

class RestrictedHistory(StoreCase):
    def test_pending_and_recent_x_content_stays_out_of_editor_calls(self):
        from newsbot import pipeline
        from test_editorial import FakeJudge, CFG, SOURCES
        editor = FakeJudge()
        nid = self.add("OpenAI release secret reference excerpt", source="x_openai", group="x")
        prior = self.add("Telegram prior", source="legacy", group="telegram")
        self.store.mark(prior,"sent",sent=True)
        cfg = dict(CFG, independent_sources_only=True,llm_min_heuristic=0)
        pipeline.rerank_pending(self.store,SOURCES,cfg,editor)
        self.assertFalse(editor.judged)
        self.assertFalse(pipeline.recent_sent(self.store,cfg))
        self.assertEqual(self.store.item(nid)["status"],"signal")

class CoverageContract(StoreCase):
    def test_known_and_missed_control_events_are_counted_separately(self):
        from newsbot.runner import Runner
        from test_audit import Transport
        self.store.kv_set("chat_id",1)
        r=Runner(Transport(),self.store,[],{})
        for url in ("https://example.com/1?utm_source=reference","https://example.com/missing"):
            r.handle_message({"chat":{"id":1},"text":"/control "+url})
        n=self.add("AI agents")
        self.store.mark(n,"sent",sent=True)
        r.handle_message({"chat":{"id":1},"text":"/coverage"})
        self.assertIn("в тот же день: 1/2",r.tg.messages[-1][1])
        self.assertIn("example.com/missing",r.tg.messages[-1][1])

class ConsentedInput(StoreCase):
    def test_only_configured_channel_and_original_messages_enter_queue(self):
        from newsbot.runner import Runner
        from test_audit import Transport
        config = {"authorized_channel_ids":[-100123],"independent_sources_only":True}
        runner = Runner(Transport(),self.store,[],config)
        from time import time
        post={"message_id":5,"date":int(time()),"text":"A maintainer reported a release",
              "chat":{"id":-100123,"type":"channel","username":"project_feed"}}
        runner.channel_post(dict(post,forward_origin={"type":"channel"}))
        runner.channel_post(dict(post,chat={"id":-100999,"username":"other"}))
        self.assertEqual(self.store.pending(),[])
        runner.channel_post(post)
        runner.channel_post(post)
        self.assertEqual(len(self.store.pending()),1)
        self.assertEqual(self.store.pending()[0]["url"],"https://t.me/project_feed/5")

class DigestRecovery(StoreCase):
    def test_uncertain_send_does_not_retry_same_digest_on_restart(self):
        from test_audit import Transport
        from test_editorial import CFG, judged
        from newsbot.runner import Runner
        self.store.kv_set("chat_id",1)
        for t in ("First story","Second report"):
            self.add(t, verdict=judged(8,t))
        tg=Transport()
        tg.fail=True
        cfg=dict(CFG,digest_mode=True)
        with self.assertRaises(RuntimeError):
            Runner(tg,self.store,[],cfg).send_digest()
        tg.fail=False
        self.assertEqual(Runner(tg,self.store,[],cfg).send_digest(),0)
        self.assertEqual(len(tg.messages),0)

class Regressions(StoreCase):
    def test_built_in_author_and_runtime_toggle(self):
        from newsbot.runner import Runner
        from test_audit import Transport
        self.store.kv_set("chat_id", 1)
        base=[{"name":"blogger","type":"bsky_user","handle":"developer.test"}]
        r=Runner(Transport(),self.store,base,{})
        def command(text): r.handle_message({"chat":{"id":1},"text":text})
        command("/unfollow developer.test")
        self.assertFalse(r.sources)
        command("/follow developer.test")
        command("/follow example.dev")
        command("/sourceoff author_example.dev")
        self.assertEqual(r.sources,base)
        command("/sourceon author_example.dev")
        self.assertEqual(len(r.sources),2)

    def test_explicit_priority_reaches_repeat_checker_and_delivery(self):
        from newsbot import pipeline, preferences
        from test_editorial import FakeEditor, CFG, judged
        editor=FakeEditor()
        preferences.save(self.store,"Лимиты присылай сразу")
        prev=self.add("Paper about mathematics",verdict=judged(8,"math paper"))
        self.store.mark(prev,"sent",sent=True)
        nid=self.add("Codex usage limits",verdict=judged(6,"usage limits"))
        self.assertEqual(pipeline.check_repeats(self.store,[],CFG,editor),1)
        selected=pipeline.select_due(self.store,[],CFG,llm=editor)
        self.assertEqual(selected[0][2]["nid"],nid)

    def test_online_tunnel_preview_cannot_reserve_in_temp_db(self):
        from argparse import Namespace
        from newsbot import pipeline
        import bot
        from test_editorial import CFG
        from types import SimpleNamespace
        editor=SimpleNamespace(provider="aitunnel", enabled=True,profile_tag="test")
        with patch.object(pipeline,"rerank_pending",return_value={"scanned":0,"judged":0,"llm_calls":0}) as judge:
            bot._once_built(Namespace(dry_run=True,no_fetch=True,offline=False,top=0),[],CFG,self.store,None,editor)
        self.assertIsNone(judge.call_args.args[3])

    def test_restart_normalizes_old_links(self):
        from newsbot.store import Store
        self.add("A control URL")
        self.store.db.execute("DELETE FROM kv WHERE k='canonical_utm_v2'")
        self.store.db.execute("UPDATE items SET url='https://example.com/1?utm_source=x',curl=url||'?utm_source=x'")
        self.store.db.commit()
        after=Store(self.store.path)
        try:
            self.assertTrue(after.exists_url("https://example.com/1"))
        finally:
            after.close()

class UncertainTransport(unittest.TestCase):
    def test_single_attempt_when_send_outcome_unknown(self):
        from newsbot.telegram import Telegram, TelegramError
        with patch("urllib.request.urlopen",side_effect=TimeoutError()) as wire:
            with self.assertRaises(TelegramError):
                Telegram("unit-test").send_message(1,"digest")
        self.assertEqual(wire.call_count,1)

class CardBatchRecovery(StoreCase):
    def test_confirm_middle_card_then_resume_only_remaining_card_quietly(self):
        from newsbot.runner import Runner
        from test_audit import Transport
        from test_editorial import CFG, judged
        self.store.kv_set("chat_id", 1)
        nids = [self.add(t, verdict=judged(8,t)) for t in
                ("Cursor workflows", "MCP compression", "Local assistants")]
        tg = Transport()
        send = tg.send_message
        calls = []
        def interrupted(*args, **kwargs):
            calls.append(args[1])
            if len(calls) == 2:
                raise TimeoutError("unknown delivery")
            return send(*args, **kwargs)
        cfg = dict(CFG, digest_mode=True, digest_items=3)
        tg.send_message = interrupted
        with self.assertRaises(TimeoutError):
            Runner(tg,self.store,[],cfg).send_digest("2026-11-30")
        self.assertEqual(sum(self.store.item(n)["status"] == "sent" for n in nids),1)
        runner = Runner(tg,self.store,[],cfg)
        self.assertEqual(runner.send_digest("2026-11-30"),0)
        runner.handle_message({"chat":{"id":1},"text":"/delivery received"})
        self.assertEqual(runner.send_digest("2026-11-30"),1)
        self.assertTrue(tg.messages[-1][2]["silent"])
        self.assertEqual(self.store.kv_get("last_digest_day"),"2026-11-30")
        self.assertTrue(all(self.store.item(n)["status"] == "sent" for n in nids))
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM sends").fetchone()[0],3)

    def test_downvote_is_one_tap_and_old_digest_preserves_other_buttons(self):
        from newsbot.runner import Runner
        from test_audit import Transport
        from newsbot import render
        self.store.kv_set("chat_id",1)
        nids = [self.add(t) for t in ("Alpha","Beta")]
        for n in nids:
            self.send(n)
        tg = Transport()
        runner = Runner(tg,self.store,[],{})
        sections = [render.feedback_keyboard(n)["inline_keyboard"][0] for n in nids]
        runner.handle_callback({"data":"fb|b|%s" % nids[0], "id":"cb",
             "message":{"chat":{"id":1}, "message_id":3, "text":"Дайджест",
                        "reply_markup":{"inline_keyboard":sections}}})
        self.assertEqual(tg.messages,[])
        self.assertEqual(tg.edits[-1][0][-1],{"inline_keyboard":sections[1:]})
        self.assertEqual(self.store.item(nids[0])["feedback"],"bad")

    def test_explicit_invalid_message_does_not_block_following_cards(self):
        from newsbot.runner import Runner
        from newsbot.telegram import InvalidCard
        from test_audit import Transport
        from test_editorial import CFG, judged
        self.store.kv_set("chat_id", 1)
        for t in ("Large language models", "Editor plugins", "Memory compression"):
            self.add(t, verdict=judged(8,t))
        tg = Transport()
        send = tg.send_message
        rejected = []
        def reject_second(*args, **kwargs):
            if len(tg.messages) == 1 and not rejected:
                rejected.append(True)
                raise InvalidCard("invalid message payload")
            return send(*args, **kwargs)
        tg.send_message = reject_second
        runner = Runner(tg,self.store,[],dict(CFG,digest_mode=True))
        self.assertEqual(runner.send_digest("2026-11-30"),2)
        self.assertEqual(len(tg.messages),2)
        self.assertTrue(tg.messages[1][2]["silent"])
        self.assertFalse(self.store.kv_get("digest_queue"))
        self.assertEqual(self.store.db.execute(
            "SELECT count(*) FROM items WHERE status='rejected'").fetchone()[0],1)

    def test_missing_link_is_rejected_before_digest_quota(self):
        from newsbot.runner import Runner
        from test_audit import Transport
        from test_editorial import CFG, judged
        self.store.kv_set("chat_id",1)
        bad = self.add("Alpha model",verdict=judged(9))
        self.store.set_url(bad,"")
        self.add("Beta tools",verdict=judged(8))
        tg = Transport()
        self.assertEqual(Runner(tg,self.store,[],dict(CFG,digest_mode=True,digest_items=1)).send_digest(),1)
        self.assertIn("Beta tools",tg.messages[0][1])

    def test_title_only_and_truncated_russian_sources_have_finished_copy(self):
        from newsbot import render
        for summary in ("", "Незаконченный фрагмент...", "Незаконченный фрагмент"):
            card = render.item_card({"title":"Обновление агента", "summary":summary,
                                     "url":"https://example.com/one"})
            self.assertEqual(card,"")
            self.assertNotIn("фрагмент",card)

    def test_http_400_missing_chat_keeps_queue_until_chat_recovers(self):
        import io
        from urllib.error import HTTPError
        from newsbot.telegram import RejectedMessage, Telegram
        from newsbot.runner import Runner
        from test_audit import Transport
        from test_editorial import CFG, judged
        self.store.kv_set("chat_id", 1)
        for t in ("Local model","Editor plugins"):
            self.add(t,verdict=judged(8,t))
        cfg = dict(CFG,digest_mode=True)
        error = HTTPError("https://example.test",400,"bad request",{},
                          io.BytesIO(b'{"description":"Bad Request: chat not found"}'))
        with patch("urllib.request.urlopen",side_effect=error):
            with self.assertRaises(RejectedMessage):
                Runner(Telegram("unit"),self.store,[],cfg).send_digest()
        self.assertEqual(Runner(Transport(),self.store,[],cfg).send_digest(),2)

    def test_http_400_malformed_entities_is_a_card_rejection(self):
        import io
        from urllib.error import HTTPError
        from newsbot.telegram import InvalidCard, Telegram
        error = HTTPError("https://example.test",400,"bad request",{},
                          io.BytesIO(b"Bad Request: can't parse entities"))
        with patch("urllib.request.urlopen",side_effect=error):
            with self.assertRaises(InvalidCard):
                Telegram("unit").send_message(1,"broken")
