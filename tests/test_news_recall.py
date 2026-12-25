"""Announcements and approved news that used to be lost between collection and delivery."""
import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from newsbot import events, feeds, http, pipeline, store as storage
from newsbot import score as scoring
from newsbot.publication import calendar_date
from test_editorial import FakeJudge, StoreCase, iso, judged
from test_source_expansion import SOURCES

CFG = json.loads((Path(__file__).resolve().parents[1] / "config.json").read_text())
CFG.update(politeness_delay_seconds=0, llm_delay_seconds=0)


class CalendarDates(StoreCase):
    def at(self, day, hour, minute=37):
        now = datetime(2026, 12, day, hour, minute, tzinfo=timezone.utc)
        for module in (pipeline, storage, scoring):
            clock = patch.object(module, "datetime", wraps=datetime)
            clock.start().now.return_value = now
            self.addCleanup(clock.stop)

    def collect(self, title="Introducing Claude Opus 5.6 and Claude Sonnet 5.6", day="Dec 21, 2026"):
        body = f"""<li data-listing-row="1"><time>{day}</time>
            <a href="/claude-opus-5-6-and-sonnet-5-6"><h3>{title}</h3></a></li>"""
        with patch.object(feeds, "fetch", return_value=http.FetchResult(200, body.encode(), {})):
            return pipeline.collect(self.store, [SOURCES["anthropic_news"]], CFG)

    def test_evening_announcement_is_judged_and_urgent(self):
        self.at(21, 19)
        self.collect()
        row, = self.store.pending()
        editor = FakeJudge()
        pipeline.rerank_pending(self.store, [SOURCES["anthropic_news"]], CFG, editor, fast=True)
        self.assertIn(row["title"], editor.judged)
        self.assertGreater(self.store.item(row["nid"])["score"], 3)
        pipeline.set_verdict(self.store, row["nid"], judged(
            8, title_ru="Вышли Claude Opus 5.6 и Sonnet 5.6", summary_ru="Anthropic открыла доступ к новым моделям."))
        (_, breaking, chosen), = pipeline.select_due(self.store, [SOURCES["anthropic_news"]], CFG, llm=editor)
        self.assertEqual((chosen["nid"], breaking), (row["nid"], True))

    def test_window_runs_from_discovery_and_polling_does_not_extend_it(self):
        self.at(21, 19)
        self.collect()
        row, = self.store.pending()
        self.at(22, 7)
        self.collect()
        self.assertFalse(pipeline.too_old_to_send(self.store.item(row["nid"]), CFG))
        self.at(22, 8)
        self.collect()
        self.assertTrue(pipeline.too_old_to_send(self.store.item(row["nid"]), CFG))

    def test_page_found_on_a_later_day_stays_old(self):
        self.at(22, 13)
        self.collect()
        self.assertEqual(self.store.pending(), [])

    def test_author_article_keeps_its_calendar_window(self):
        self.at(21, 19)
        item = dict(published="2026-12-21T00:00:00+00:00", extra=dict(date_precision="day", author_article=True))
        self.assertGreater(pipeline.item_age_hours(item), 19)


class PublisherDates(StoreCase):
    url = "https://www.reuters.com/technology/claude/"

    def prepared(self, page="", source="gnews_ai_en", url=None, title="Claude news", points=0, hours_ago=1):
        nid = self.add(title, source=source, hours_ago=hours_ago)
        row = dict(self.store.item(nid), url=url or self.url, extra={"points": points})
        with patch.object(http, "publisher_html", return_value=page):
            return pipeline.prepare_delivery(self.store, row, cfg=CFG)

    def sendable(self, **kwargs):
        return not pipeline.too_old_to_send(self.prepared(**kwargs), CFG)

    def test_unreadable_page_uses_feed_time_only_for_trusted_publishers(self):
        self.assertTrue(self.sendable())
        self.assertFalse(self.sendable(url="https://seo-farm.example/claude"))
        self.assertFalse(self.sendable(url="https://reuters.com.example/claude"))
        self.assertFalse(self.sendable(url="https://news.google.com/rss/articles/abc"))
        self.assertFalse(self.sendable(hours_ago=13))

    def test_exact_publisher_time_always_wins(self):
        page = '<meta property="article:published_time" content="2020-11-24T16:37:30-05:00">'
        self.assertFalse(self.sendable(page=page))
        self.assertFalse(self.sendable(page=page, source="hn_new", points=900))

    def test_calendar_date_confirms_or_refutes_the_feed(self):
        url = "https://cloud.google.com/blog/tokens"
        page = '<script type="application/ld+json">{"@type":"BlogPosting","url":"%s","datePublished":"%s"}</script>'
        self.assertTrue(self.sendable(url=url, page=page % (url, iso(1)[:10])))
        self.assertFalse(self.sendable(url=url, page=page % (url, "2026-01-02")))
        self.assertFalse(self.sendable(page=page % (self.url, "2026-01-02")))
        tomorrow = iso(-23)[:10]
        self.assertTrue(self.sendable(url=url, page=page % (url, tomorrow)))
        self.assertTrue(self.sendable(url=url + "/2025/", page=page % (url + "/2025", iso(1)[:10])))
        # A date without a zone is still a readable calendar date.
        self.assertEqual(str(calendar_date(page % (url, "2026-12-19T10:00:00"), url)), "2026-12-19")

    def test_unreadable_or_conflicting_dates_do_not_count_as_missing(self):
        meta = '<meta property="article:published_time" content="%s">'
        ld = '<script type="application/ld+json">{"@type":"NewsArticle","url":"%s","datePublished":%s}</script>'
        old, now = "2020-11-24T16:37:30-05:00", iso(1)
        for page in (meta % old + ld % (self.url, "null"), meta % old + ld % (self.url, '""'),
                     meta % "November 24, 2020", ld % (self.url.rstrip("/"), '"%s"' % old),
                     ld % (self.url, "null"), meta % now + ld % (self.url, '"2020-11-24"')):
            self.assertFalse(self.sendable(page=page), page)
            self.assertFalse(self.sendable(page=page, source="hn_new", points=900), page)
        # The exact time wins over a matching calendar day or an empty field.
        for extra in ('"%s"' % now[:10], "null"):
            row = self.prepared(page=meta % now + ld % (self.url, extra))
            self.assertEqual(row["original_published"][:16], now[:16])

    def test_time_zones_and_compact_stamps_are_not_conflicts(self):
        from newsbot.publication import original_date
        ld = '<script type="application/ld+json">{"@type":"NewsArticle","url":"%s","datePublished":"%s"}</script>'
        utc, local, day = "2026-12-25T01:00:00Z", "2026-12-24T20:00:00-05:00", "2026-12-24"
        for values in ((utc, local), (local, utc), (utc, day), (day, utc),
                       ("2026-12-25T01:00:00+0000",), ("2026-12-25T01:00:00.5Z",)):
            page = "".join(ld % (self.url, value) for value in values)
            self.assertEqual(original_date(page, self.url), "2026-12-25T01:00:00+00:00", values)

    def test_prominent_discussion_without_page_date(self):
        url = "https://huggingface.co/zai-org/GLM-5.4"
        hn = dict(source="hn_new", url=url, title="GLM-5.4 Weights Released")
        self.assertTrue(self.sendable(points=277, **hn))
        self.assertFalse(self.sendable(points=12, **hn))
        self.assertFalse(self.sendable(source="hn_new", url=url, points=277, title="The Singularity (1996)"))
        for path in ("2019/05/post", "ai-report-2024", "blog/2024", "20240512-x", "x?date=2024-01-02"):
            self.assertFalse(self.sendable(source="hn_new", url="https://a.example/" + path, points=277), path)
        year = datetime.now(timezone.utc).year
        self.assertTrue(self.sendable(source="hn_new", url="https://a.example/%d/12/since-2025" % year,
                                      points=277, title="Backdoor in anacron since Dec 2025"))
        self.assertFalse(self.sendable(source="gnews_ai_en", url="https://a.example/post", points=277))


class EditorBudget(StoreCase):
    def test_commit_feeds_reach_the_archive_only(self):
        for name in ("openai_cookbook", "gh_llamacpp"):
            source = SOURCES[name]
            body = f"""<feed><entry><id>{name}</id><title>Build an agent example</title>
                <link href="https://github.com/x/{name}/1"/><updated>{iso(1)}</updated></entry></feed>"""
            with patch.object(feeds, "fetch", return_value=http.FetchResult(200, body.encode(), {})):
                stats = pipeline.collect(self.store, [source], CFG)
            self.assertEqual(stats["new"], 0)
        self.assertEqual(self.store.pending(), [])
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM ideas").fetchone()[0], 2)

    def judge_one(self):
        editor = FakeJudge()
        sources = [SOURCES[n] for n in ("gnews_ai_en", "techmeme", "anthropic_skills")]
        pipeline.rerank_pending(self.store, sources, dict(CFG, llm_fast_max_per_cycle=1), editor, fast=True)
        return list(editor.judged)

    def history(self, google, other):
        for i in range(google + other):
            self.add("Judged %d" % i, source="gnews_ai_en" if i < google else "techmeme",
                     group="aggregator" if i < google else "media", verdict=judged(2), status="rejected")

    def rivals(self):
        self.add("OpenAI Anthropic Claude agent open source model benchmark", source="gnews_ai_en", group="aggregator")
        self.add("Bun compiler cuts Claude agent memory", source="techmeme")

    def test_google_news_yields_after_spending_its_share(self):
        self.history(8, 2)
        self.rivals()
        self.assertEqual(self.judge_one(), ["Bun compiler cuts Claude agent memory"])

    def test_google_news_yields_to_every_lane_and_to_another_carrier(self):
        self.history(10, 0)
        title = "OpenAI Anthropic Claude agent open source model benchmark"
        self.add(title, source="gnews_ai_en", group="aggregator", summary="Long summary")
        self.add("Agent skill for reviews", source="anthropic_skills", group="tools", hours_ago=9)
        for turn in range(3):
            with self.subTest(turn=turn):
                self.store.kv_set("editor_shortlist_turn", str(turn))
                self.assertEqual(self.judge_one(), ["Agent skill for reviews"])
                self.store.db.execute("DELETE FROM verdicts WHERE nid=(SELECT max(nid) FROM items)")
        self.store.db.execute("DELETE FROM items WHERE source='anthropic_skills'")
        carrier = self.add("Benchmark of open agents", source="techmeme")
        self.store.db.execute("UPDATE items SET story_id=(SELECT story_id FROM items WHERE title=?) WHERE nid=?",
                              (title, carrier))
        self.assertEqual(self.judge_one(), ["Benchmark of open agents"])

    def test_google_news_competes_normally_below_its_share(self):
        self.history(1, 9)
        self.rivals()
        self.assertEqual(self.judge_one(), ["OpenAI Anthropic Claude agent open source model benchmark"])

    def test_google_news_still_uses_an_idle_editor(self):
        self.history(10, 0)
        self.add("OpenAI Anthropic Claude agent open source model benchmark", source="gnews_ai_en", group="aggregator")
        self.assertEqual(len(self.judge_one()), 1)


class LaunchNames(StoreCase):
    def identity(self, title, group="media", url="https://example.com/a"):
        item = dict(title=title, source_group=group, url=url, published=iso())
        return events.identity(item), events.launch_report(item)

    def test_model_pair_is_one_launch_across_headlines(self):
        key = "bundle:claudeopus5.6+claudesonnet5.6"
        for title in ("Introducing Claude Opus 5.6 and Claude Sonnet 5.6",
                      'Anthropic releases Claude Opus 5.6 and Sonnet 5.6, calling them "much more intelligent" (Anthropic)',
                      "Anthropic launches Claude Opus 5.6 and Sonnet 5.6 at flat API prices, debuts Claude 3D Builds",
                      "Anthropic выпустили Opus 5.6 и Sonnet 5.6",
                      "Anthropic выпустила Claude Opus 5.6 и Sonnet 5.6. На праздники лимиты удвоят"):
            self.assertEqual(self.identity(title), (key, True), title)

    def test_new_names(self):
        for title, key in (
                ("OpenAI releases GPT-6.2 Cyber to select Daybreak customers", "gpt6.2cyber"),
                ("OpenAI launches GPT-Live-1.2, a voice model with native full-duplex video", "gptlive1.2"),
                ("OpenAI unveils GPT-Ada, an experimental AI model", "gptada"),
                ("Google launches Gemini Helium, a fast new AI model for everyday work", "geminihelium")):
            self.assertEqual(self.identity(title), ("release:" + key, True), title)

    def test_weights_are_separate_from_the_model_release(self):
        weights = self.identity("GLM-5.4 Weights Released", "community", "https://huggingface.co/zai-org/GLM-5.4")
        self.assertEqual(weights, ("release:glm5.4:weights", True))
        for title in ("GLM-5.4 open weights released", "Z.ai releases GLM-5.4 weights"):
            self.assertEqual(self.identity(title)[0], weights[0], title)
            item = dict(title=title, url="https://z.ai/blog/weights", published=iso())
            self.assertIsNone(events.official_copy(item, dict(official=True, type="rss", url="https://z.ai/rss")))
        self.assertNotEqual(weights[0], self.identity("Introducing GLM-5.4")[0])
        self.assertFalse(self.identity("GLM-5.4 Weights Released", "community", "https://huggingface.co/a/GLM-5.4")[1])

    def test_related_stories_do_not_become_launches(self):
        for title in ("Gemini Helium for cyber is Google's latest AI model for cyber defense",
                      "Introducing Claude Opus 5.6 and Sonnet 5.6 on GitHub Copilot",
                      "GitHub adds Claude Opus 5.6 and Sonnet 5.6 to Copilot",
                      "Claude Opus 5.6 and Sonnet 5.6 come with artifacts called 3D Builds",
                      "Anthropic may launch Claude Opus 5.6 and Sonnet 5.6",
                      "Introducing Opus 1.6 audio codec"):
            self.assertFalse(self.identity(title)[1], title)
            self.assertFalse(self.identity(title)[0].startswith(("release:", "bundle:")), title)
