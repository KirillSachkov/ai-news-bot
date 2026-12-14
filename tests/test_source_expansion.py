"""Public listings, feeds and APIs through the configured collector, without network."""
import json
from pathlib import Path
from unittest.mock import patch

from newsbot import feeds, http, pipeline
from test_editorial import CFG, StoreCase, iso

SOURCES = {s["name"]: s for s in json.loads(
    (Path(__file__).resolve().parents[1] / "sources.json").read_text())["sources"]}


class SourceExpansion(StoreCase):
    def collect(self, name, body):
        with patch.object(feeds, "fetch", return_value=http.FetchResult(200, body.encode(), {})):
            return pipeline.collect(self.store, [SOURCES[name]], CFG)

    def test_direct_listing_replaces_tip_and_is_not_an_independent_rss_vote(self):
        url = "https://openai.com/index/introducing-gpt-6-3-astra/"
        stamp = iso()
        self.store.add_item(dict(uid="hn:11", source="hn_new", source_group="community",
                                 title="GPT-6.3 Astra", url=url, published=stamp))
        body = f"""<a href="/index/introducing-gpt-6-3-astra/">
          <div><div>Introducing GPT‑6.3 Astra</div><p><span>Product</span>
          <time dateTime="{stamp}">Dec 11, 2026</time></p></div></a>
          <a href="https://example.com/index/fake/">Fake<time datetime="{stamp}"></time></a>
          <a href="/index/undated/">Undated</a>"""
        stats = self.collect("openai_listing", body)
        self.assertEqual((stats["fetched"], stats["seen"]), (1, 1))
        row, = self.store.pending()
        self.assertEqual((row["source"], row["published"], row["title"]),
                         ("openai_listing", stamp, "Introducing GPT‑6.3 Astra"))
        self.assertTrue(pipeline.confirmed(row, SOURCES[row["source"]], CFG))
        self.collect("openai_news", f"""<rss><channel><item><title>Introducing GPT‑6.3 Astra</title>
            <link>{url}</link><pubDate>{stamp}</pubDate></item></channel></rss>""")
        self.assertEqual(self.store.story_stats(row["story_id"])["sources"], 2)
        self.assertEqual(self.collect("openai_listing", "<html>please wait</html>")["failed"], 1)

    def test_calendar_dates_are_never_replaced_by_collection_time(self):
        fixtures = [
            ("anthropic_news", """<li data-listing-row="123"><time>Dec 10, 2025</time>
              <a href="/news/risk-report-updates"><h3>Risk report</h3></a></li>""",
             "Risk report", "https://www.anthropic.com/news/risk-report-updates"),
            ("anthropic_engineering", """<article><header><time>Dec 10, 2025</time></header>
              <h3><a href="/research/migrating-api-to-rust">Migrating to Rust</a></h3></article>""",
             "Migrating to Rust", "https://www.anthropic.com/research/migrating-api-to-rust"),
            ("uber_engineering", """<div data-testid="newsroom-article-feed-card">
              <div><a href="https://www.uber.com/us/en/blog/failovers/">Failovers</a></div>
              <div>December 10, 2025</div></div>""", "Failovers", "https://www.uber.com/us/en/blog/failovers/"),
        ]
        for name, body, title, url in fixtures:
            with self.subTest(source=name):
                with patch.object(feeds, "fetch", return_value=http.FetchResult(200, body.encode(), {})):
                    items, error, _ = pipeline.fetch_source(SOURCES[name])
                self.assertIsNone(error)
                item, = items
                self.assertEqual((item["title"], item["url"], item["published"]),
                                 (title, url, "2025-12-10T00:00:00+00:00"))
                self.assertEqual(item["extra"]["date_precision"], "day")
                self.assertEqual(self.collect(name, body)["old"], 1)
        self.assertEqual(self.store.pending(), [])

    def test_public_demos_and_original_org_projects_keep_creation_dates_and_stable_links(self):
        for name, project, url in [
            ("hf_spaces", dict(id="org/demo", createdAt=iso(5), likes=42, sdk="gradio"),
             "https://huggingface.co/spaces/org/demo"),
            ("github_openai", dict(full_name="openai/example", created_at=iso(5), stargazers_count=7),
             "https://github.com/openai/example"),
            ("github_facebookresearch", dict(full_name="facebookresearch/ArtRL", created_at=iso(5)),
             "https://github.com/facebookresearch/ArtRL"),
        ]:
            with self.subTest(source=name):
                body = json.dumps([dict(project, private=True), dict(project, fork=True),
                                   dict(project, archived=True), {}, dict(project, private=False)])
                stats = self.collect(name, body)
                self.assertEqual((stats["fetched"], stats["new"]), (1, 1))
                row = next(r for r in self.store.pending() if r["url"] == url)
                self.assertEqual(row["published"], project.get("createdAt") or project.get("created_at"))
                self.assertEqual(row["extra"]["max_age_hours"], 48)
                self.assertEqual(self.collect(name, body)["seen"], 1)
                self.assertEqual(self.collect(name, '{"error": "quota"}')["failed"], 1)

    def test_only_direct_official_channels_can_confirm_changes(self):
        for name, host in [("claude_articles", "claude.com"), ("claude_changelog", "claude.com"),
                           ("gemini_app", "blog.google"), ("openai_cookbook", "github.com"),
                           ("anthropic_skills", "github.com")]:
            with self.subTest(source=name):
                url = "https://%s/%s" % (host, name)
                body = f"""<rss><channel><item><title>Increased usage limits for subscribers</title>
                    <link>{url}</link><pubDate>{iso()}</pubDate></item></channel></rss>"""
                self.assertEqual(self.collect(name, body)["new"], 1)
                row = next(r for r in self.store.pending() if r["url"] == url)
                self.assertEqual(pipeline.confirmed(row, SOURCES[name], CFG), host != "github.com")

    def test_engineering_and_author_backlog_only_goes_to_the_archive(self):
        from newsbot import reader
        for name in ("alena_blog", "semianalysis", "meta_engineering", "spotify_engineering"):
            with self.subTest(source=name):
                body = f"""<rss><channel><item><title>Building better agents with tools</title>
                    <link>https://example.com/{name}</link><pubDate>{iso(240)}</pubDate>
                    </item></channel></rss>"""
                self.assertEqual(self.collect(name, body)["old"], 1)
                text, _ = reader.page(self.store, list(SOURCES.values()), CFG, "archive")
                self.assertIn(name, text)
        self.assertEqual(self.store.pending(), [])

    def test_listing_does_not_turn_partial_inline_headline_into_release(self):
        body = f"""<a href="/index/guide/"><div>Introducing <em>GPT‑6.3 Astra</em> tutorial</div>
            <p><span>Product</span><time dateTime="{iso()}">Today</time></p></a>"""
        self.collect("openai_listing", body)
        row, = self.store.pending()
        self.assertEqual(row["title"], "Introducing GPT‑6.3 Astra tutorial")
        self.assertFalse(pipeline.confirmed(row, SOURCES[row["source"]], CFG))

    def test_anthropic_uses_the_entire_heading_around_a_nested_link(self):
        body = f"""<article><time datetime="{iso()}"></time>
            <h3>Introducing <a href="/news/guide">Claude Opus 5</a> tutorial</h3></article>
            <article><time datetime="{iso()}"></time>
            <h2><a href="/news/help">Introducing Claude Opus 6</a> tutorial</h2></article>"""
        self.collect("anthropic_news", body)
        rows = self.store.pending()
        self.assertEqual(sorted(row["title"] for row in rows),
                         ["Introducing Claude Opus 5 tutorial", "Introducing Claude Opus 6 tutorial"])
        for row in rows:
            self.assertFalse(pipeline.confirmed(row, SOURCES["anthropic_news"], CFG))

    def test_changelog_and_articles_count_as_one_publisher_group(self):
        for name in ("claude_articles", "claude_changelog"):
            self.collect(name, f"""<rss><channel><item><title>Introducing Claude Opus 5</title>
                <link>https://claude.com/{name}</link><pubDate>{iso()}</pubDate>
                </item></channel></rss>""")
        first, second = self.store.pending()
        self.assertEqual(first["story_id"], second["story_id"])
        self.assertEqual(pipeline.story_view(self.store, first["story_id"])["groups"], 1)
        stats = self.store.story_stats(first["story_id"])
        self.assertEqual((stats["sources"], stats["groups"]), (1, 1))

    def test_confirmed_announcement_wins_over_weaker_feed_in_either_order(self):
        for index, order in enumerate((("openai_news", "openai_listing"),
                                       ("openai_listing", "openai_news"))):
            url = f"https://openai.com/index/release-{index}/"
            stamp = iso()
            bodies = {
                "openai_news": f"""<rss><channel><item><title>What's new</title>
                    <link>{url}</link><pubDate>{stamp}</pubDate></item></channel></rss>""",
                "openai_listing": f"""<a href="/index/release-{index}/">Introducing GPT-6.{index}
                    <time datetime="{stamp}"></time></a>""",
            }
            for name in order:
                self.collect(name, bodies[name])
            row, = [r for r in self.store.pending() if r["url"] == url]
            self.assertTrue(pipeline.confirmed(row, SOURCES[row["source"]], CFG))
            self.assertEqual(row["title"], f"Introducing GPT-6.{index}")

    def test_product_and_lab_coverage_count_once(self):
        for lab, projects in (("anthropic_news", ["gh_claude_code", "claude_articles"]),
                              ("openai_news", ["codex_product", "codex_releases"])):
            title = "Introducing " + ("GPT-7" if lab == "openai_news" else "Claude Opus 5")
            for name in [lab] + projects:
                nid = self.add(title, source=name, group=SOURCES[name]["group"])
            story = pipeline.story_view(self.store, self.store.item(nid)["story_id"])
            self.assertEqual((story["groups"], story["sources"]), (1, 1))

    def test_unconfirmed_old_feed_cannot_block_a_fresh_listing(self):
        self.collect("openai_news", f"""<rss><channel><item><title>Introducing GPT-7</title>
            <link>https://openai.com/index/seven/</link><pubDate>{iso(7)}</pubDate>
            </item></channel></rss>""")
        self.assertEqual(len(self.store.pending()), 1)
        self.collect("openai_listing", f"""<a href="/index/seven/">Introducing GPT-7
            <time datetime="{iso()}"></time></a>""")
        row, = self.store.pending()
        self.assertTrue(pipeline.confirmed(row, SOURCES[row["source"]], CFG))

    def test_listing_preserves_compact_and_padded_calendar_dates(self):
        from newsbot.listings import Listing
        for stamp in ("20261212", " 2026-12-12 ", "2026-12-12T00:00:00Z"):
            body = f'<a href="/index/t/">Introducing GPT-7<time datetime="{stamp}"></time></a>'
            unknown = '<a href="/index/b/">B<time>Yesterday</time></a>'
            row, = Listing(SOURCES["openai_listing"]).parse((unknown + body).encode())
            self.assertEqual(row["extra"].get("date_precision"), None if "T" in stamp else "day")

    def test_meta_project_and_engineering_blog_are_one_publisher(self):
        for name in ("meta_engineering", "github_facebookresearch"):
            nid = self.add("Introducing Llama 5", source=name, group=SOURCES[name]["group"])
        story = pipeline.story_view(self.store, self.store.item(nid)["story_id"])
        self.assertEqual((story["groups"], story["sources"]), (1, 1))

    def test_calendar_only_xml_dates_keep_day_precision(self):
        for body in (b"<rss><channel><item><title>A</title><pubDate>2026-12-12</pubDate></item></channel></rss>",
                     b"<feed><entry><title>C</title><published>20261212</published></entry></feed>",
                     b"<feed><entry><title>B</title><published>2026-12-12</published></entry></feed>"):
            item, = feeds.parse_feed(body)
            self.assertEqual(item["extra"].get("date_precision"), "day")

    def test_fast_polling_includes_new_hn_posts_and_claude_dev(self):
        from newsbot.runner import Runner
        runner = Runner(None, self.store, list(SOURCES.values()), CFG)
        self.assertTrue({"hn_new", "claude_dev"} <= {s["name"] for s in runner.fast_sources()})

    def test_precise_rss_dates_restore_stale_and_refine_confirmed_listing_announcements(self):
        from datetime import datetime, timezone
        from test_editorial import FakeJudge
        cfg = dict(CFG, max_age_hours=12, lookback_hours=24, official_fallback=True)
        sources = [SOURCES["openai_listing"], SOURCES["openai_news"]]
        for hour in (16, 4):
            with self.subTest(hour=hour), patch.object(pipeline, "datetime", wraps=datetime) as clock:
                clock.now.return_value = datetime(2026, 12, 12, hour, 4, tzinfo=timezone.utc)
                path = f"/index/model-{hour}/"
                title = f"Introducing GPT-7.{hour}"
                stamp = f"2026-12-12T{hour:02d}:00:00+00:00"
                listing = f'<a href="{path}">{title}<time datetime="2026-12-12"></time></a>'
                with patch.object(feeds, "fetch", return_value=http.FetchResult(200, listing.encode(), {})):
                    pipeline.collect(self.store, sources[:1], cfg)
                row, = self.store.pending()
                nid = row["nid"]
                pipeline.rerank_pending(self.store, sources, cfg)
                self.assertEqual(self.status(nid), "stale" if hour == 16 else "pending")
                summary = "The new model is available today through the API."
                self.collect("openai_news", f"""<rss><channel><item><title>{title.replace('-', '‑')}</title>
                    <description>{summary}</description>
                    <link>https://openai.com{path}</link><pubDate>{stamp}</pubDate></item></channel></rss>""")
                corrected = self.store.item(nid)
                self.assertEqual(corrected["published"], stamp)
                self.assertEqual(corrected["summary"], summary)
                self.assertNotIn("date_precision", corrected["extra"])
                editor = FakeJudge(error="editor budget exhausted")
                pipeline.rerank_pending(self.store, sources, cfg, editor, fast=True)
                self.assertIn(title, editor.judged)
                self.assertEqual([
                    r["nid"] for _, _, r in pipeline.select_due(self.store, sources, cfg, llm=editor)], [nid])
                self.send(nid)

    def test_calendar_repoll_cannot_downgrade_precise_rss_or_reopen_a_reserved_release(self):
        from datetime import datetime, timezone
        clock = patch.object(pipeline, "datetime", wraps=datetime)
        clock.start().now.return_value = datetime(2026, 12, 12, 4, tzinfo=timezone.utc)
        self.addCleanup(clock.stop)
        stamp = "2026-12-12T03:30:00+00:00"
        path = "/index/release/"
        def rss(at):
            self.collect("openai_news", f"""<rss><channel><item><title>Introducing GPT-7</title>
                <link>https://openai.com{path}</link><pubDate>{at}</pubDate></item></channel></rss>""")
        rss(stamp)
        row, = self.store.pending()
        self.collect("openai_listing", f'<a href="{path}">Introducing GPT-7<time datetime="{stamp[:10]}"></time></a>')
        rss("2026-12-12T03:40:00+00:00")
        saved = self.store.item(row["nid"])
        self.assertEqual(saved["published"], stamp)
        self.assertNotIn("date_precision", saved["extra"])
        self.store.reserve_digest([saved])
        self.store.claim_digest_card()
        rss("2026-12-12T03:50:00+00:00")
        self.assertEqual(self.status(saved["nid"]), "digest_sending")
        self.assertEqual(self.store.pending(), [])

    def test_precise_rss_does_not_refresh_a_previous_calendar_day(self):
        from datetime import datetime, timezone
        with patch.object(pipeline, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 13, tzinfo=timezone.utc)
            listing = '<a href="/index/yesterday/">Introducing GPT-7<time datetime="2026-12-12"></time></a>'
            with patch.object(feeds, "fetch", return_value=http.FetchResult(200, listing.encode(), {})):
                pipeline.collect(self.store, [SOURCES["openai_listing"]], dict(CFG, lookback_hours=24))
            row, = self.store.pending()
            self.collect("openai_news", """<rss><channel><item><title>Introducing GPT-7</title>
                <link>https://openai.com/index/yesterday/</link><pubDate>2026-12-13T00:00:00Z</pubDate>
                </item></channel></rss>""")
            self.assertEqual(self.store.item(row["nid"])["published"], "2026-12-12T00:00:00+00:00")

    def test_refined_time_preserves_reviewed_evidence_and_unrelated_abstracts(self):
        from datetime import datetime, timezone
        from test_editorial import judged
        with patch.object(pipeline, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 12, 4, tzinfo=timezone.utc)
            for case in ("reviewed", "different-title", "existing"):
                path = f"/index/{case}/"
                self.collect("openai_listing", f'<a href="{path}">Introducing GPT-7<time datetime="2026-12-12"></time></a>')
                row = next(r for r in self.store.pending() if r["url"].endswith(path))
                if case == "reviewed":
                    pipeline.set_verdict(self.store, row["nid"], judged(8))
                if case == "existing":
                    self.store.db.execute("UPDATE items SET summary='Original' WHERE nid=?", (row["nid"],))
                    self.store.db.commit()
                model = "GPT-8" if case == "different-title" else "GPT-7"
                self.collect("openai_news", f"""<rss><channel><item><title>Introducing {model}</title>
                    <description>Fresh abstract</description><link>https://openai.com{path}</link>
                    <pubDate>2026-12-12T03:59:00Z</pubDate></item></channel></rss>""")
                corrected = self.store.item(row["nid"])
                self.assertEqual(corrected["summary"], "Original" if case == "existing" else "")
                self.assertEqual(corrected["published"], row["published"] if case == "different-title"
                                 else "2026-12-12T03:59:00+00:00")

    def test_deepseek_changelog_uses_dated_headings_only(self):
        body = """<h2 id="date-2026-12-14">Date: 2026-12-14<a href="#date">#</a></h2>
          <h3 id="new">DeepSeek-V4.1-Flash-1214 Update<a href="#new">#</a></h3>
          <p>DeepSeek-V9 Release</p><h3>Opening up the search API</h3>
          <h2>Date: 2026-10-17</h2><h3>DeepSeek-R1-1017 Update</h3>"""
        source = SOURCES["deepseek_updates"]
        self.assertEqual(source["tier"], "fast")
        with patch.object(feeds, "fetch", return_value=http.FetchResult(200, body.encode(), {})):
            items, error, _ = pipeline.fetch_source(source)
        self.assertIsNone(error)
        first, second = items
        self.assertEqual((first["published"], first["extra"]["date_precision"]),
                         ("2026-12-14T00:00:00+00:00", "day"))
        self.assertEqual(first["title"], "DeepSeek-V4.1-Flash-1214 Update")
        self.assertNotEqual(first["url"], second["url"])
        self.assertTrue(pipeline.confirmed(dict(second, published=iso()), source, CFG))
        self.assertTrue(pipeline.confirmed(dict(first, published=iso()), source, CFG))
        self.assertEqual(self.collect("deepseek_updates", "<html>error</html>")["failed"], 1)

    def test_partial_or_undated_changelog_cannot_confirm_a_model(self):
        for heading in ('<h3>DeepSeek-V9 <a href="/news">preview</a></h3>',
                        "<h3>DeepSeek-V9 <em>preview</em></h3>", "<h3>DeepSeek-V9",
                        "<h2>Roadmap</h2><h3>DeepSeek-V9</h3>"):
            with self.subTest(heading=heading):
                body = ("<h2>Date: 2026-12-14</h2>" + heading).encode()
                with patch.object(feeds, "fetch", return_value=http.FetchResult(200, body, {})):
                    items, error, _ = pipeline.fetch_source(SOURCES["deepseek_updates"])
                self.assertEqual(items, [])
                self.assertTrue(error)

    def test_new_hn_release_gets_publisher_context_once_without_changing_time(self):
        stamp = iso()
        url = "https://huggingface.co/Qwen/Qwen4-35B-A3B"
        hits = [{"title": "Qwen4-35B-A3B", "created_at": stamp,
                 "objectID": "1", "url": url}]
        card = b"---\nlicense: mit\n---\n# Qwen4-35B-A3B\nOpen weights with one million tokens."
        with patch.object(feeds, "fetch_json", return_value=({"hits": hits}, None)), \
                patch.object(http, "fetch", return_value=http.FetchResult(200, card, {})) as wire:
            for _ in range(2):
                pipeline.collect(self.store, [SOURCES["hn_new"]], CFG)
        row, = self.store.pending()
        self.assertIn("one million tokens", row["summary"])
        self.assertEqual(row["published"], stamp)
        self.assertEqual([call.args[0] for call in wire.call_args_list], [url + "/raw/main/README.md"])
        self.assertFalse(pipeline.confirmed(row, SOURCES["hn_new"], CFG))
