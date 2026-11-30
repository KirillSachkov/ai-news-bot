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
    def test_digest_bundles_two_stories_and_preserves_individual_feedback(self):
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
        self.assertEqual(len(tg.messages),1)
        self.assertIn("MCP context", tg.messages[0][1])
        self.assertIn("Cursor", tg.messages[0][1])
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
