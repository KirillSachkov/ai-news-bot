import io
import json
import os
from datetime import datetime, timezone
from unittest.mock import patch

from newsbot import llm, pipeline
from newsbot.runner import Runner
from test_audit import Transport
from test_editorial import CFG, StoreCase, judged


class MonthlyBudget(StoreCase):
    def editor(self, **settings):
        with patch.dict(os.environ, {"AITUNNEL_API_KEY": "test", "LLM_PROVIDER": "aitunnel"}, clear=True):
            return llm.configured_editor(self.store, "", {"editor_monthly_rub": 300, **settings})

    def test_old_reported_cost_and_unknown_attempt_both_consume_monthly_allowance(self):
        editor = self.editor()
        with patch.object(llm, "_now", return_value=datetime(2026, 11, 30, 18, tzinfo=timezone.utc)):
            db = self.store.db
            db.execute("INSERT INTO editor_requests(id, day, tokens) VALUES (1,'2026-11-01',2000),(2,'2026-11-02',10000)")
            db.execute("INSERT INTO editor_charges VALUES (1,296.3)")
            db.commit()
            with self.assertRaises(llm.LLMError):
                editor.reserve_request([])
            usage = editor.usage_today()
            self.assertAlmostEqual(usage["month_cost_rub"], 296.3)
            self.assertAlmostEqual(usage["month_reserved_rub"], 3.6)
        with patch.object(llm, "_now", return_value=datetime(2026, 12, 1, tzinfo=timezone.utc)):
            editor.reserve_request([])
            self.assertEqual(editor.usage_today()["month_cost_rub"], 0)

    def test_missing_or_invalid_cost_keeps_entire_hold_even_when_tokens_are_known(self):
        editor = self.editor(editor_pacing_burst=10)
        before = 0
        for cost in (None, False, -1, float("nan"), float("inf"), 0):
            usage = {"prompt_tokens": 1, "completion_tokens": 1, "cost_rub": cost}
            body = {"usage": usage, "choices": [{"message": {"content": "ok"}}]}
            with patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(body).encode())):
                editor._chat([])
            balance = editor.usage_today()
            self.assertGreater(balance["month_reserved_rub"] - before, .23)
            self.assertEqual(balance["month_cost_rub"], 0)
            before = balance["month_reserved_rub"]

    def test_simultaneous_editors_cannot_both_spend_last_monthly_slot(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from newsbot.store import Store
        from copy import copy
        editor = self.editor(editor_monthly_rub=.3)
        second_store = Store(self.store.path)
        second = copy(editor)
        second.store = second_store
        barrier = Barrier(2)
        def reserve(client):
            barrier.wait()
            try:
                client.reserve_request([])
            except llm.LLMError:
                return False
            return True
        try:
            with ThreadPoolExecutor(2) as pool:
                self.assertCountEqual(pool.map(reserve, [editor, second]), [False, True])
        finally:
            second_store.close()

    def test_unpriced_models_and_direct_provider_cannot_spend_ruble_budget(self):
        for provider in ("aitunnel", "deepseek"):
            with patch.dict(os.environ, {"LLM_PROVIDER": provider, "AITUNNEL_MODEL": "unknown"}, clear=True):
                editor = llm.configured_editor(self.store, "", {"editor_monthly_rub": 300})
            with patch("urllib.request.urlopen") as wire, self.assertRaises(llm.LLMError):
                editor._chat([])
            wire.assert_not_called()


class LiveDelivery(StoreCase):
    def runner(self):
        self.store.kv_set("chat_id", 1)
        return Runner(Transport(), self.store, [], dict(CFG, digest_mode=True, ordinary_interval_seconds=600,
                      min_gap_minutes=10, max_per_day=8, send_delay_seconds=0), verbose=False)

    def test_empty_check_survives_restart_and_does_not_hold_a_breaking_story(self):
        runner = self.runner()
        with patch("newsbot.runner.time.time", return_value=2000):
            self.assertEqual(runner.maybe_deliver(), 0)
        self.add("Routine editor release", verdict=judged(8))
        runner = self.runner()
        with patch("newsbot.runner.time.time", return_value=2500):
            self.assertEqual(runner.maybe_deliver(), 0)
            self.add("Distinct critical outage", verdict=judged(10))
            self.assertEqual(runner.maybe_deliver(), 1)
        with patch("newsbot.runner.time.time", return_value=2600):
            self.assertEqual(runner.maybe_deliver(), 1)
        self.assertEqual([row["kind"] for row in self.store.sends_since("2000")], ["breaking", "news"])

    def test_unknown_ordinary_delivery_is_claimed_once_across_restart(self):
        runner = self.runner()
        self.add("Ordinary tool", verdict=judged(8))
        runner.tg.fail = True
        with self.assertRaises(RuntimeError):
            runner.maybe_deliver()
        self.assertEqual(self.runner().maybe_deliver(), 0)
        self.store.finish_digest(True)
        self.assertEqual([row["kind"] for row in self.store.sends_since("2000")], ["news"])

    def test_previous_digest_cards_and_manual_batch_share_eight_ordinary_slots(self):
        runner = self.runner()
        for number in range(7):
            self.send(self.add("Earlier issue %d" % number), kind="digest")
        self.add("New studio", verdict=judged(8, "studio"))
        self.add("Fresh processor", verdict=judged(8, "processor"))
        self.assertEqual(runner.send_digest(), 1)
        self.assertEqual(runner.send_digest(), 0)
        self.assertEqual(runner.maybe_deliver(), 0)

    def test_digest_only_rumour_waits_for_explicit_request(self):
        self.add("Rumor: new Google AI feature", verdict=judged(10))
        runner = self.runner()
        self.assertEqual(runner.maybe_deliver(), 0)
        runner.scheduled_digest()
        self.assertEqual(len(runner.tg.messages), 0)
        self.assertEqual(runner.send_digest(), 1)


class StoryBudget(StoreCase):
    def test_ready_copy_suppresses_another_carrier_but_allows_first_official_confirmation(self):
        from test_model_schedule import NewsEditor, COPY
        ready = self.add("Anthropic publishes enterprise update", verdict=judged(8, **COPY))
        other = self.add("Other outlet on Anthropic enterprise update", source="other")
        official = self.add("Anthropic confirms its enterprise update", source="company", group="ai_lab")
        story = self.store.item(ready)["story_id"]
        self.store.db.execute("UPDATE items SET story_id=? WHERE nid IN (?,?)", (story, other, official))
        self.store.db.commit()
        judge = NewsEditor()
        cfg = dict(CFG, ordinary_interval_seconds=600, llm_min_heuristic=0, llm_delay_seconds=0)
        pipeline.rerank_pending(self.store, [{"name":"company","official":True}], cfg, judge)
        self.assertEqual(list(judge.judged), ["Anthropic confirms its enterprise update"])
