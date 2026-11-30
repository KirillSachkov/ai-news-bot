from datetime import datetime, timezone
from unittest.mock import patch

from newsbot import feeds, llm, pipeline, preferences, render, score
from test_editorial import CFG, FakeJudge, StoreCase, iso, judged

CIRG = "Cryptographers form review group in the midst of rumors over encryption discoveries"
CASES = {
    CIRG: "cryptography",
    "Cryptography Incident Review Group": "cryptography",
    "Mathematicians prove a decades-old conjecture": "mathematics",
    "Supply chain compromise forces vendor to revoke signing keys": "security",
    "Hackers breach US Air Force flagship Cloud One computing platform": "security",
    "Северокорейские хакеры заразили более 7600 репозиториев на GitHub": "security",
    "Bitcoin price prediction: next breakout": None,
    "How to protect customer data from ransomware": None,
    "How to prevent supply chain compromise": None,
    "Cryptography Incident Review Group Review Group": None,
    "A survey of elliptic curve cryptography": None,
    "Bitcoin price climbs after mathematical model predicts breakout": None,
    "A note on a theorem in number theory": None,
}


class ScienceNews(StoreCase):
    def test_qualified_event_across_sources(self):
        for title, expected in CASES.items():
            with self.subTest(title=title):
                self.assertEqual(score.event_topic({"title": title}), expected)

    def test_preprint_needs_a_claim_with_scope_and_how_it_was_checked(self):
        item = {"title":"The extended Riemann hypothesis for Dedekind zeta functions of totally real fields"}
        self.assertIsNone(score.event_topic(item))
        item["summary"] = "The paper proves that the zeros lie on the critical line. The proof is formalized in Lean 4."
        self.assertEqual(score.event_topic(item), "mathematics")

    def test_topic_query_preserves_identity_and_original_destination(self):
        payload = {"hits": [{"objectID": "456", "title": CIRG,
                             "url": "https://cirg.org/", "created_at": iso()}]}
        with patch.object(feeds, "fetch_json", return_value=(payload, None)) as fetch:
            rows, error = feeds.collect({"type":"hn_topic", "query":"data breach"})
        self.assertIsNone(error)
        self.assertIn("query=data+breach", fetch.call_args.args[0])
        self.assertEqual((rows[0]["uid"], rows[0]["url"]), ("hn:456", "https://cirg.org/"))

    def test_stories_compete_with_practical_work_and_votes_still_apply(self):
        event = self.add(CIRG)
        for n in range(8):
            self.add("OpenAI launches open source agent %d" % n, source="tools")
        judge = FakeJudge()
        cfg = dict(CFG, llm_max_per_cycle=2, llm_delay_seconds=0)
        pipeline.rerank_pending(self.store, [{"name":"tools", "editorial_lane":"practical"}], cfg, judge)
        self.assertIsNotNone(pipeline.get_verdict(self.store, event))
        preferences.save(self.store, "Меньше новостей про криптографию")
        self.assertEqual(preferences.priority(preferences.rules(self.store), {"title":CIRG}), "less")
        self.assertEqual(sum(judge.judged.values()), 2)

    def test_rumor_cannot_break_even_with_high_score_corroboration_or_urgent_rule(self):
        for title in ("Rumor: AI broke modern encryption", "AES encryption is broken", "RSA was broken"):
            self.add(title, verdict=judged(10))
        preferences.save(self.store, "Про encryption присылай сразу")
        cfg = dict(CFG, digest_mode=True)
        self.assertEqual(self.select(cfg), [])

    def test_publisher_fallback_delivers_event_in_digest_only(self):
        nid = self.add("Криптографы создали рабочую группу", source="cyberscoop", summary="Специалисты помогут раскрывать криптографические инциденты.")
        self.add(CIRG, source="hn_crypto")
        self.store.kv_set("editor_unavailable_at", iso())
        sources = [{"name":"cyberscoop", "type":"rss", "editorial_fallback":True}]
        cfg = dict(CFG, digest_mode=True, official_fallback=True)
        pipeline.rerank_pending(self.store, sources, cfg)
        self.assertEqual(pipeline.select_due(self.store,sources,cfg,llm=FakeJudge()), [])
        picks = pipeline.select_due(self.store,sources,cfg,llm=FakeJudge(),digest=True)
        self.assertEqual([row["nid"] for _,_,row in picks], [nid])
        card = render.item_card(picks[0][2])
        self.assertIn("Специалисты помогут", card)
        self.assertIn("example.com", card)
        self.assertNotIn("Новый материал", card)
        self.send(nid)
        self.assertEqual(pipeline.select_due(self.store,sources,cfg,llm=FakeJudge(),digest=True), [])

    def test_editor_flags_encryption_claims_in_both_directions_only(self):
        self.assertTrue(score.uncertain_event({"title":"RSA encryption has been broken"}))
        self.assertFalse(score.uncertain_event({"title":"vLLM releases speculative decoding for Qwen"}))

    def test_weak_or_truncated_publisher_abstract_cannot_qualify(self):
        self.add(CIRG, source="cyberscoop", summary="A forthcoming group initiative…")
        self.store.kv_set("editor_unavailable_at", iso())
        sources = [{"name":"cyberscoop", "type":"rss", "editorial_fallback":True}]
        cfg = dict(CFG, digest_mode=True, official_fallback=True)
        pipeline.rerank_pending(self.store, sources, cfg)
        self.assertEqual(pipeline.select_due(self.store,sources,cfg,llm=FakeJudge(),digest=True), [])

    def test_rss_upgrades_a_community_tip_and_reaches_a_competitive_digest(self):
        sources = [{"name":"hn_front","type":"hn_front_page","group":"community"},
                   {"name":"cyberscoop","type":"rss","group":"media","editorial_fallback":True}]
        def fetch(source, **kwargs):
            publisher = source["type"] == "rss"
            return [{"uid":source["name"]+"42", "source":source["name"], "title":"Криптографы создали рабочую группу" if publisher else CIRG,
                     "url":"https://example.org/investigation", "published":iso(),
                     "summary":"Группа будет изучать криптографические инциденты. Слухи о взломе пока не подтверждены." if publisher else ""}], None, {}
        cfg = dict(CFG, digest_mode=True, official_fallback=True, digest_items=2)
        with patch.object(pipeline, "fetch_source", side_effect=fetch):
            stats = pipeline.collect(self.store, sources[:1], cfg)
            tip = self.store.pending()[0]
            pipeline.set_verdict(self.store, tip["nid"], judged(2))
            pipeline.select_due(self.store,sources,cfg,llm=FakeJudge())
            self.assertEqual(self.status(tip["nid"]), "rejected")
            later = pipeline.collect(self.store, sources[1:], cfg)
        self.assertEqual((stats["new"], later["seen"]), (1,1))
        self.store.kv_set("editor_unavailable_at", iso())
        for title in ("Anthropic updates Claude", "OpenAI increases limits", "Google publishes Gemini"):
            self.add(title, verdict=judged(9,title))
        pipeline.rerank_pending(self.store,sources,cfg)
        picks = pipeline.select_due(self.store,sources,cfg,llm=FakeJudge(),digest=True)
        self.assertEqual(len(picks), 2)
        chosen = next(row for _, _, row in picks if row["source"] == "cyberscoop")
        self.assertIn("пока не подтверждены", render.item_card(chosen))

    def test_hn_search_views_do_not_multiply_attention(self):
        sources = [{"name":name,"type":"hn_topic","group":"community"} for name in ("hn_proof","hn_hypothesis")]
        def fetch(*args, **kwargs):
            return [{"uid":"hn:1", "url":"https://example.org/proof", "title":"Mathematicians prove a conjecture",
                     "published":iso(), "summary":""}], None, {}
        with patch.object(pipeline,"fetch_source",side_effect=fetch):
            pipeline.collect(self.store,sources,CFG)
        story = self.store.pending()[0]["story_id"]
        self.assertEqual(pipeline.story_view(self.store,story)["sources"], 1)
        self.assertFalse(self.store.accelerating(story))

    def test_explicit_zero_repeat_budget_is_preserved_when_paced(self):
        sent = self.add("Prior story", verdict=judged(8))
        self.send(sent)
        self.add("Distinct candidate", verdict=judged(9))
        judge = FakeJudge()
        pipeline.rerank_pending(self.store, [], dict(CFG, editor_pacing_burst=2,
                                llm_repeat_checks_per_cycle=0), judge)
        self.assertEqual(judge.calls, 0)

    def test_paced_budget_retains_calls_for_later_in_day(self):
        with patch.dict("os.environ", {"AITUNNEL_API_KEY":"test"}, clear=True):
            editor = llm.configured_editor(self.store, "", {"editor_daily_calls":24, "editor_pacing_burst":2})
        with patch.object(llm, "_now", return_value=datetime(2026,11,1,0,5,tzinfo=timezone.utc)):
            for _ in range(2):
                editor.reserve_request([])
            with self.assertRaises(llm.LLMError):
                editor.reserve_request([])
        with patch.object(llm, "_now", return_value=datetime(2026,11,1,2,5,tzinfo=timezone.utc)):
            editor.reserve_request([])
