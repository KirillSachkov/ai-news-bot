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
    "Bitcoin price prediction: next breakout": None,
    "How to prevent supply chain compromise": None,
    "A survey of elliptic curve cryptography": None,
    "A note on a theorem in number theory": None,
}


class ScienceNews(StoreCase):
    def test_qualified_event_across_sources(self):
        for title, expected in CASES.items():
            with self.subTest(title=title):
                self.assertEqual(score.event_topic({"title": title}), expected)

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
        self.add("Rumor: AI broke modern encryption", verdict=judged(10))
        preferences.save(self.store, "Про encryption присылай сразу")
        cfg = dict(CFG, digest_mode=True)
        self.assertEqual(self.select(cfg), [])

    def test_publisher_fallback_delivers_event_in_digest_only(self):
        nid = self.add(CIRG, source="cyberscoop", summary="There is no public evidence of a practical break.")
        self.add(CIRG, source="hn_crypto")
        self.store.kv_set("editor_unavailable_at", iso())
        sources = [{"name":"cyberscoop", "type":"rss", "editorial_fallback":True}]
        cfg = dict(CFG, digest_mode=True, official_fallback=True)
        pipeline.rerank_pending(self.store, sources, cfg)
        self.assertEqual(pipeline.select_due(self.store,sources,cfg,llm=FakeJudge()), [])
        picks = pipeline.select_due(self.store,sources,cfg,llm=FakeJudge(),digest=True)
        self.assertEqual([row["nid"] for _,_,row in picks], [nid])
        card = render.item_card(picks[0][2])
        self.assertIn("no public evidence", card)
        self.assertIn("example.com", card)
        self.assertNotIn("Новый материал", card)
        self.send(nid)
        self.assertEqual(pipeline.select_due(self.store,sources,cfg,llm=FakeJudge(),digest=True), [])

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
