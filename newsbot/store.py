"""SQLite state: seen items, pending queue, delivery log, feedback and weights.

One file database, no server. Everything the bot must remember between runs
lives here: what has already been sent, what the source HTTP validators were,
how the operator rated past items, and the learned scoring adjustments.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    nid         INTEGER PRIMARY KEY AUTOINCREMENT,
    uid         TEXT UNIQUE NOT NULL,
    source      TEXT NOT NULL,
    source_group TEXT,
    title       TEXT NOT NULL,
    url         TEXT,
    summary     TEXT,
    published   TEXT,
    discovered  TEXT NOT NULL,
    score       REAL DEFAULT 0,
    status      TEXT DEFAULT 'pending',
    sent_at     TEXT,
    feedback    TEXT,
    feedback_at TEXT,
    extra       TEXT
);
CREATE INDEX IF NOT EXISTS idx_items_status ON items(status);
CREATE INDEX IF NOT EXISTS idx_items_discovered ON items(discovered);
CREATE INDEX IF NOT EXISTS idx_items_feedback ON items(feedback);

CREATE TABLE IF NOT EXISTS sources (
    name            TEXT PRIMARY KEY,
    group_name      TEXT,
    etag            TEXT,
    last_modified   TEXT,
    last_ok         TEXT,
    last_error      TEXT,
    fail_count      INTEGER DEFAULT 0,
    ok_count        INTEGER DEFAULT 0,
    last_item_seen  TEXT
);

CREATE TABLE IF NOT EXISTS sends (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      TEXT NOT NULL,
    nid     INTEGER,
    kind    TEXT
);
CREATE INDEX IF NOT EXISTS idx_sends_ts ON sends(ts);

CREATE TABLE IF NOT EXISTS kv (
    k TEXT PRIMARY KEY,
    v TEXT
);

CREATE TABLE IF NOT EXISTS weights (
    kind  TEXT NOT NULL,
    key   TEXT NOT NULL,
    value REAL NOT NULL DEFAULT 0,
    n     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (kind, key)
);

CREATE TABLE IF NOT EXISTS feedback_log (
    ts       TEXT NOT NULL,
    nid      INTEGER,
    source   TEXT,
    verdict  TEXT,
    keywords TEXT
);

CREATE TABLE IF NOT EXISTS route_state (
    route       TEXT PRIMARY KEY,
    blocked_until TEXT,
    last_ok     TEXT,
    fail_count  INTEGER DEFAULT 0,
    last_status TEXT
);

-- A "story" is one real-world event, carried by several outlets. Grouping the
-- carriers is what stops the same news arriving twice, and the number of
-- independent carriers is the cheapest honest measure of how big it is.
CREATE TABLE IF NOT EXISTS stories (
    story_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    signature  TEXT,
    entities   TEXT,
    first_seen TEXT NOT NULL,
    last_seen  TEXT NOT NULL,
    sent_nid   INTEGER,
    sent_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_stories_last_seen ON stories(last_seen);

CREATE TABLE IF NOT EXISTS story_items (
    story_id INTEGER NOT NULL,
    nid      INTEGER NOT NULL,
    source   TEXT,
    grp      TEXT,
    ts       TEXT NOT NULL,
    PRIMARY KEY (story_id, nid)
);
CREATE INDEX IF NOT EXISTS idx_story_items_nid ON story_items(nid);

CREATE TABLE IF NOT EXISTS confirmations (
    nid INTEGER PRIMARY KEY, source TEXT NOT NULL, published TEXT NOT NULL, observed TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_confirmation_time ON confirmations(observed);

CREATE TABLE IF NOT EXISTS article_redirects (
    curl TEXT PRIMARY KEY, nid INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS bookmarks (
    id INTEGER PRIMARY KEY, curl TEXT UNIQUE NOT NULL, snapshot TEXT NOT NULL, saved_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ideas (
    id INTEGER PRIMARY KEY, curl TEXT UNIQUE NOT NULL, source TEXT, source_group TEXT,
    title TEXT, url TEXT, published TEXT, discovered TEXT, summary TEXT, featured INTEGER
);
CREATE INDEX IF NOT EXISTS idx_ideas_featured ON ideas(featured,published);
CREATE INDEX IF NOT EXISTS idx_ideas_date ON ideas(published);

CREATE TABLE IF NOT EXISTS comparison_checkpoint (
    channel TEXT PRIMARY KEY, post INTEGER NOT NULL, stamp TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS comparison_events (
    channel TEXT NOT NULL, post INTEGER NOT NULL, stamp TEXT NOT NULL, label TEXT NOT NULL,
    PRIMARY KEY(channel,post)
);
CREATE TABLE IF NOT EXISTS comparison_topics (
    channel TEXT NOT NULL, post INTEGER NOT NULL, stamp TEXT NOT NULL, kind TEXT NOT NULL,
    topic TEXT NOT NULL, PRIMARY KEY(channel,post,topic)
);
CREATE TABLE IF NOT EXISTS comparison_links (
    channel TEXT NOT NULL, post INTEGER NOT NULL, stamp TEXT NOT NULL,
    url TEXT NOT NULL, kind TEXT NOT NULL, PRIMARY KEY(channel,post,url)
);
CREATE TABLE IF NOT EXISTS control_events (
    url TEXT PRIMARY KEY, day TEXT NOT NULL, reference TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sightings (
    nid INTEGER NOT NULL, source TEXT NOT NULL, ts TEXT NOT NULL,
    PRIMARY KEY(nid,source)
);
CREATE TABLE IF NOT EXISTS observations (
    uid TEXT NOT NULL, ts TEXT NOT NULL, points INTEGER NOT NULL,
    PRIMARY KEY (uid, ts)
);
CREATE TABLE IF NOT EXISTS collection_runs (
    id INTEGER PRIMARY KEY, started TEXT, finished TEXT, label TEXT, stats TEXT
);
"""

# Columns added after the first release; SQLite has no "ADD COLUMN IF NOT
# EXISTS", so they are applied one by one and duplicates are ignored.
FEED_TIME = "coalesce(CASE WHEN json_valid(extra) THEN json_extract(extra,'$.freshness_at') END, discovered)"
MIGRATIONS = (
    "CREATE INDEX IF NOT EXISTS idx_feed_time ON items(%s)" % FEED_TIME,
    "ALTER TABLE bookmarks ADD COLUMN hidden INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE items ADD COLUMN ready_at TEXT",
    "CREATE INDEX IF NOT EXISTS idx_items_url ON items(url)",
    "ALTER TABLE items ADD COLUMN curl TEXT",
    "ALTER TABLE items ADD COLUMN story_id INTEGER",
    "CREATE INDEX IF NOT EXISTS idx_items_curl ON items(curl)",
    "CREATE INDEX IF NOT EXISTS idx_items_story ON items(story_id)",
    "CREATE INDEX IF NOT EXISTS idx_items_published ON items(published)",
    "ALTER TABLE sources ADD COLUMN last_check TEXT",
    "ALTER TABLE sources ADD COLUMN newest TEXT",
    "ALTER TABLE sources ADD COLUMN fetched INTEGER DEFAULT 0",
    "ALTER TABLE sources ADD COLUMN new_items INTEGER DEFAULT 0",
    "ALTER TABLE sources ADD COLUMN seconds REAL DEFAULT 0",
    "ALTER TABLE sources ADD COLUMN retry_at TEXT",
)

_TRACKING_PARAMS = re.compile(
    r"^(utm_[a-z0-9_]+|fbclid|gclid|yclid|mc_cid|mc_eid|igshid|ref|ref_src|source|"
    r"cmpid|ocid|spm|si|s|t|at_medium|at_campaign)$",
    re.I,
)


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def decode_extra(row):
    """SQLite stores `extra` as JSON text; callers expect a dict."""
    if isinstance(row, dict) and isinstance(row.get("extra"), str):
        try:
            row["extra"] = json.loads(row["extra"])
        except ValueError:
            row["extra"] = {}
    return row


def queue_extra(item):
    from .score import story_pitch
    extra = dict(item.get("extra") or {})
    if story_pitch(item):
        extra["story_pitch"] = True
    return json.dumps(extra, ensure_ascii=False)


def outlet_name(source):
    if source == "github_facebookresearch":
        return "meta_engineering"
    if source in ("openai_listing", "openai_cookbook", "github_openai",
                  "codex_product", "codex_releases", "openai_status"):
        return "openai_news"
    if source in ("claude_articles", "claude_changelog", "claude_dev",
                  "anthropic_engineering", "anthropic_skills", "gh_claude_code",
                  "anthropic_status", "claude_prices"):
        return "anthropic_news"
    if source in ("gemini_app", "gemini_cli", "deepmind_blog"):
        return "google_ai_blog"
    # HN search queries, front page and Show HN are views of the same outlet.
    return "hacker_news" if source and source.startswith("hn_") else source


def outlet_group(source, group):
    # A lab's project, changelog and newsroom feeds carry one publisher vote.
    if outlet_name(source) == "meta_engineering":
        return "analysis"
    if outlet_name(source) in ("openai_news", "anthropic_news", "google_ai_blog"):
        return "ai_lab"
    return group


def canonical_url(url):
    """Normalize a URL so the same article from different routes collapses."""
    if not url:
        return ""
    url = url.strip()
    try:
        from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

        parts = urlsplit(url)
        scheme = (parts.scheme or "https").lower()
        netloc = parts.netloc.lower()
        if netloc.startswith("www."):
            netloc = netloc[4:]
        query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                 if not _TRACKING_PARAMS.match(k)]
        path = parts.path.rstrip("/") or "/"
        return urlunsplit((scheme, netloc, path, urlencode(query), ""))
    except Exception:
        return url


def publication_stamp(row):
    stamp = row["published"]
    if (row.get("extra") or {}).get("date_precision") == "day":
        return stamp[:10]
    return stamp


def bookmark_key(row):
    # A price page can report multiple distinct changes in one observation.
    if row.get("source_group") == "pricing" and row.get("nid"):
        return "price:%d" % row["nid"]
    return canonical_url(row["url"])


def title_key(title):
    """A stable key for cross-source duplicate detection."""
    text = (title or "").lower()
    text = re.sub(r"[^a-z0-9а-яё ]+", " ", text)
    words = [w for w in text.split() if len(w) > 2]
    words.sort()
    return hashlib.sha1(" ".join(words[:14]).encode("utf-8")).hexdigest()


# Words that survive translation: product names, labs, model ids, versions.
# A Russian headline about the same event keeps "Anthropic", "DeepSeek" and
# "Claude" verbatim, which is what lets a RU and an EN carrier of one story be
# recognised as the same story. Generic tech vocabulary is excluded, or every
# AI headline would match every other one.
_GENERIC_TOKENS = {
    "the", "and", "for", "with", "from", "that", "this", "his", "her", "its",
    "new", "now", "how", "why", "what", "who", "will", "can", "has", "have",
    "are", "was", "were", "been", "but", "not", "you", "your", "our", "all",
    "ai", "llm", "llms", "model", "models", "tech", "app", "apps", "data",
    "news", "says", "said", "report", "reports", "update", "updates", "via",
    "web", "api", "apis", "using", "used", "use", "more", "than", "into",
    "about", "after", "before", "over", "under", "out", "off", "get", "gets",
    "million", "billion", "company", "companies", "users", "user", "week",
    "day", "days", "year", "years", "time", "first", "best", "top", "how-to",
    # Action verbs and framing nouns. These appear in a large share of AI
    # headlines, so two items sharing only these share nothing at all - and
    # letting them count is what collapsed every story into one blob.
    "release", "releases", "released", "launch", "launches", "launched",
    "announce", "announces", "announced", "introduce", "introduces", "unveils",
    "adds", "brings", "builds", "makes", "made", "wants", "plans", "sets",
    "research", "researchers", "framework", "platform", "tool", "tools",
    "system", "systems", "team", "teams", "startup", "source", "open",
    "based", "free", "million", "版", "run", "runs", "show", "hits", "scores",
    "across", "their", "them", "они", "with", "without", "under", "above",
    "version", "support", "supports", "adding", "available", "general",
    "benchmark", "benchmarks", "training", "inference", "agent", "agents",
}

# Names so common in this feed that sharing them proves nothing: half the AI
# headlines of any given day mention OpenAI or Claude. Two items must share
# something rarer than these before they count as the same event - otherwise an
# encyclopedia entry on Anthropic merges with the day's Anthropic news.
_COMMON_ENTITIES = {
    "openai", "anthropic", "claude", "chatgpt", "gpt", "google", "deepmind",
    "microsoft", "meta", "nvidia", "apple", "amazon", "gemini", "copilot",
    "code", "claude-code", "codex", "opus", "sonnet", "haiku", "cursor", "deepseek",
    "llama", "mistral", "huggingface", "hugging", "face", "grok", "xai",
}

_TOKEN_RE = re.compile(r"[a-z][a-z0-9.\-]{2,}")
_VERSION_RE = re.compile(r"\b[a-z]{2,}[- ]?v?\d+(?:\.\d+)*\b")


def entity_tokens(*texts):
    """Latin-script names and version strings that identify a story."""
    blob = " ".join(t or "" for t in texts).lower()
    tokens = set()
    for match in _TOKEN_RE.findall(blob):
        token = match.strip(".-")
        if len(token) < 3 or token in _GENERIC_TOKENS:
            continue
        if token.isdigit():
            continue
        tokens.add(token)
    for match in _VERSION_RE.findall(blob):
        tokens.add(match.replace(" ", "-"))
    return tokens


class Store:
    def __init__(self, path):
        self.path = path
        directory = os.path.dirname(os.path.abspath(path))
        if directory:
            os.makedirs(directory, exist_ok=True)
        # check_same_thread=False: the fetch worker and the Telegram loop are
        # different threads. Writes are serialised by _lock; WAL keeps a reader
        # from blocking the writer, and the busy timeout absorbs the rest.
        self.db = sqlite3.connect(path, timeout=30, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        from .events import normalized_title
        self.db.create_function("normalized_title", 1, normalized_title, deterministic=True)
        self.db.create_function("outlet_group", 2, outlet_group, deterministic=True)
        self.db.create_function("outlet", 1, outlet_name, deterministic=True)
        self._lock = threading.RLock()
        try:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=NORMAL")
            self.db.execute("PRAGMA busy_timeout=30000")
        except sqlite3.Error:
            pass
        self.db.executescript(SCHEMA)
        for statement in MIGRATIONS:
            try:
                self.db.execute(statement)
            except sqlite3.OperationalError:
                pass  # column or index already present
        self.db.commit()
        if not self.kv_get("canonical_utm_v2"):
            with self.db:
                for row in self.db.execute("SELECT nid,url FROM items WHERE lower(curl) LIKE '%utm_%'"):
                    self.db.execute("UPDATE items SET curl=? WHERE nid=?", (canonical_url(row["url"]),row["nid"]))
                self.db.execute("INSERT OR REPLACE INTO kv VALUES ('canonical_utm_v2','1')")

    # ------------------------------------------------------------------ items
    def add_item(self, item, score_row=None):
        """Insert a fetched item. Returns nid if newly inserted, else None."""
        try:
            with self._lock:
                cursor = self.db.execute(
                    """INSERT OR IGNORE INTO items
                       (uid, source, source_group, title, url, curl, summary,
                        published, discovered, extra)
                       VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (
                        item["uid"], item["source"], item.get("source_group"),
                        item["title"], item.get("url"),
                        canonical_url(item.get("url")),
                        item.get("summary"), item.get("published"), utc_now(),
                        queue_extra(item),
                    ),
                )
                self.db.commit()
                return cursor.lastrowid if cursor.rowcount else None
        except sqlite3.Error:
            return None

    def set_score(self, nid, score):
        with self._lock:
            self.db.execute("UPDATE items SET score=? WHERE nid=?",
                            (round(score, 3), nid))
            self.db.commit()

    def set_url(self, nid, url):
        """Store a link that was resolved after the row was written.

        Aggregator feeds hand out redirect blobs that are resolved at send time;
        without persisting the result the buttons rebuilt later (after a rating)
        would point back at the opaque redirect.
        """
        with self._lock, self.db:
            row = self.item(nid)
            if not row:
                return
            self.db.execute("UPDATE items SET url=?, curl=? WHERE nid=?", (url, canonical_url(url), nid))
            old = bookmark_key(row)
            new = bookmark_key(dict(row, url=url))
            if old and new and old != new:
                self.db.execute("INSERT OR REPLACE INTO article_redirects VALUES (?,?)", (old, nid))
                self.db.execute("""
                    UPDATE OR IGNORE bookmarks SET curl=?,snapshot=json_set(snapshot,'$.url',?)
                    WHERE curl=?
                """, (new, url, old))
                # Both the redirect and the publisher URL may already be saved.
                self.db.execute("""UPDATE bookmarks SET hidden=0 WHERE curl=?
                                AND EXISTS(SELECT 1 FROM bookmarks WHERE curl=? AND hidden=0)""", (new, old))
                self.db.execute("UPDATE bookmarks SET hidden=1 WHERE curl=?", (old,))

    def exists(self, uid):
        row = self.db.execute("SELECT 1 FROM items WHERE uid=?", (uid,)).fetchone()
        return row is not None

    def observed_item(self, item, source, now=None):
        """Persist sampled interest; first discovery is not evidence of growth."""
        now = now or utc_now()
        stamp = datetime.fromisoformat(now)
        extra = dict(item.get("extra") or {})
        previous = self.db.execute("SELECT * FROM items WHERE uid=?", (item["uid"],)).fetchone()
        saved = decode_extra(dict(previous)) if previous else None
        old_extra = (saved or {}).get("extra") or {}
        if extra.get("discovery_kind") in ("project", "model"):
            extra["freshness_at"] = old_extra.get("freshness_at") or (saved or {}).get("discovered") or now
            extra["freshness_basis"] = old_extra.get("freshness_basis") or "discovery"
        if source.get("freshness_hours"):
            extra["max_age_hours"] = float(source["freshness_hours"])
        kind = source.get("type")
        if kind in ("hn_front_page", "hn_show", "hf_trending_models", "github_rising"):
            points = max(0, int(extra.get("points") or 0))
            cutoff = (stamp - timedelta(hours=24)).isoformat(timespec="seconds")
            base = self.db.execute(
                "SELECT * FROM observations WHERE uid=? AND ts>=? ORDER BY ts LIMIT 1",
                (item["uid"], cutoff)).fetchone()
            latest = self.db.execute(
                "SELECT ts FROM observations WHERE uid=? ORDER BY ts DESC LIMIT 1",
                (item["uid"],)).fetchone()
            if not latest or (stamp-datetime.fromisoformat(latest["ts"])).total_seconds() >= 900:
                self.db.execute("INSERT OR IGNORE INTO observations VALUES (?,?,?)",
                                (item["uid"], now, points))
            if base:
                hours = (stamp-datetime.fromisoformat(base["ts"])).total_seconds()/3600
                delta = points-base["points"]
                minimum = int(source.get("growth_min_delta", 5 if kind == "hf_trending_models" else 10 if kind.startswith("hn_") else 20))
                if hours >= 1 and delta >= minimum and delta >= max(1, base["points"])*0.2:
                    extra.update(growth_delta=delta, growth_hours=round(hours, 2),
                                 growth_per_hour=round(delta/hours, 2),
                                 max_age_hours=max(float(extra.get("max_age_hours", 0)),
                                                   float(source.get("growth_freshness_hours", 48))))
                    # Refresh at most once per news window; never resurrect sent,
                    # rejected or duplicate rows. A new event needs a new URL/UID.
                    last = old_extra.get("freshness_at")
                    signal_points = int(old_extra.get("growth_signal_points", base["points"]))
                    additional = points-signal_points
                    due = (not last or (stamp-datetime.fromisoformat(last)).total_seconds() >= 6*3600) and additional >= minimum
                    if due:
                        extra.update(freshness_at=now, freshness_basis="interest_growth", growth_signal_points=points)
                        if saved and saved["status"] in ("expired", "stale"):
                            self.db.execute("UPDATE items SET status='pending' WHERE nid=?",
                                            (saved["nid"],))
            if not extra.get("freshness_at") and old_extra.get("freshness_at"):
                for key in ("freshness_at", "freshness_basis", "growth_delta", "growth_hours", "growth_per_hour"):
                    if key in old_extra and key not in extra:
                        extra[key] = old_extra[key]
        item["extra"] = extra
        if saved and not source.get("author_article"):
            # Precision belongs to the stored publication timestamp, not a
            # second feed that happens to use the same UID.
            observed = extra.copy()
            observed.pop("date_precision", None)
            self.db.execute("UPDATE items SET extra=? WHERE nid=?",
                            (json.dumps(dict(old_extra, **observed), ensure_ascii=False), saved["nid"]))
        self.db.commit()
        return item

    def exists_url(self, url):
        """True when this article is already stored, ignoring tracking junk."""
        canonical = canonical_url(url)
        if not canonical:
            return False
        row = self.db.execute(
            "SELECT 1 FROM items WHERE curl=? OR url=? LIMIT 1",
            (canonical, url),
        ).fetchone()
        return row is not None

    def pending(self, limit=50, order="score"):
        """Pending items.

        `order="fresh"` is what the scorer must use: new rows carry score 0, so
        ranking by score buries them behind everything already scored and, on a
        long queue, they would never be looked at at all.
        """
        if order == "announcements":
            sql = ("SELECT * FROM items WHERE status='pending' "
                   "AND (json_extract(extra, '$.announcement') IS NOT NULL OR json_extract(extra, '$.author_article')=1 "
                   "OR json_extract(extra, '$.feature_report')=1) "
                   "ORDER BY discovered DESC, nid DESC LIMIT ?")
        elif order == "pitches":
            sql = ("SELECT * FROM items WHERE status='pending' AND json_extract(extra, '$.story_pitch')=1 "
                   "ORDER BY discovered DESC, nid DESC LIMIT ?")
        elif order == "fresh":
            sql = ("SELECT * FROM items WHERE status='pending' "
                   "ORDER BY COALESCE(json_extract(extra, '$.freshness_at'),discovered) DESC, nid DESC LIMIT ?")
        else:
            sql = ("SELECT * FROM items WHERE status='pending' "
                   "ORDER BY score DESC, discovered DESC LIMIT ?")
        rows = self.db.execute(sql, (limit,)).fetchall()
        return [decode_extra(dict(r)) for r in rows]

    def mark(self, nid, status, sent=False, kind="news"):
        with self._lock:
            if sent:
                self.db.execute(
                    "UPDATE items SET status=?, sent_at=? WHERE nid=?",
                    (status, utc_now(), nid),
                )
                self.db.execute(
                    "INSERT INTO sends (ts, nid, kind) VALUES (?,?,?)",
                    (utc_now(), nid, kind),
                )
                # Remember that this story has been told, so later carriers of
                # the same event are recognised as repeats rather than news.
                self.db.execute(
                    "UPDATE stories SET sent_nid=?, sent_at=? WHERE story_id="
                    "(SELECT story_id FROM items WHERE nid=?) AND sent_nid IS NULL",
                    (nid, utc_now(), nid),
                )
            else:
                self.db.execute("UPDATE items SET status=? WHERE nid=?", (status, nid))
            self.db.commit()

    def reserve_digest(self, rows, day=None, kind="digest", last_send_id=None):
        nids = [row["nid"] for row in rows]
        if not nids:
            return False
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if last_send_id is not None and last_send_id != self.last_send_id():
                return False  # Repeat checks apply to the previous delivery history.
            if self.kv_get("digest_inflight") or self.kv_get("digest_queue") or (
                    day and self.kv_get("last_digest_day") == day):
                return False
            ids = ",".join("?" for _ in nids)
            count = self.db.execute("SELECT count(*) FROM items WHERE status='pending' AND nid IN (" + ids + ")",
                                    nids).fetchone()[0]
            if count != len(nids):
                return False
            self.db.execute("UPDATE items SET status='digest_sending' WHERE nid IN (" + ids + ")", nids)
            # A roundup is one Telegram request. Claim every story together.
            key = "digest_inflight" if kind == "evening" else "digest_queue"
            self.db.execute("INSERT OR REPLACE INTO kv VALUES (?,?)",
                            (key, json.dumps({"ids": nids, "day": day, "silent": False, "kind": kind})))
        return True

    def delivery_slot_available(self, kind, cfg):
        """Recheck the rolling quotas in the transaction claiming the Telegram send."""
        if kind == "idea":
            count, recent = self.db.execute("""
                SELECT count(*), max(julianday(ts)) > julianday('now') - 1.0/24
                FROM sends WHERE kind='idea' AND julianday(ts)>julianday('now')-1""").fetchone()
            return not recent and count < min(4, int(cfg.get("ideas_per_day", 0)))
        breaking = kind == "breaking"
        kinds = ("breaking", "breaking") if breaking else ("news", "digest")
        day, hour, gap = self.db.execute("""
            SELECT count(*), count(CASE WHEN julianday(ts)>julianday('now')-1.0/24 THEN 1 END),
                   (julianday('now')-julianday(max(ts)))*1440
            FROM sends WHERE kind IN (?,?) AND julianday(ts)>julianday('now')-1""", kinds).fetchone()
        prefix = "breaking_" if breaking else ""
        if day >= int(cfg.get(prefix + "max_per_day", 3 if breaking else 8)):
            return False
        if kind == "digest":
            return True  # A manually requested batch shares the daily limit.
        return (hour < int(cfg.get(prefix + "max_per_hour", 2 if breaking else 1))
                and (gap is None or gap >= float(cfg.get(prefix + "min_gap_minutes", 10))))

    def claim_digest_card(self, live_cfg=None):
        """Claim exactly one Telegram send. An ambiguous send stays inflight."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            raw = self.kv_get("digest_queue")
            if not raw or self.kv_get("digest_inflight"):
                return None
            batch = json.loads(raw)
            kind = batch.get("kind", "digest")
            if live_cfg and not self.delivery_slot_available(kind, live_cfg):
                self.db.executemany("UPDATE items SET status='pending' WHERE nid=? AND status='digest_sending'",
                                    [(nid,) for nid in batch["ids"]])
                self.db.execute("DELETE FROM kv WHERE k='digest_queue'")
                return None
            nid = batch["ids"][0]
            self.db.execute("INSERT INTO kv VALUES ('digest_inflight',?)",
                            (json.dumps({"ids": [nid], "day": batch["day"], "kind": kind}),))
            return self.item(nid), batch["silent"]

    def finish_digest(self, delivered, discard=None):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            raw = self.kv_get("digest_inflight")
            if not raw:
                return
            attempt = json.loads(raw)
            # Pre-card installations stored a whole message in digest_inflight
            # without a queue. Keep its all-or-nothing confirmation semantics.
            raw_queue = self.kv_get("digest_queue")
            batch = json.loads(raw_queue) if raw_queue else None
            kind = attempt.get("kind", "digest")
            if kind != "digest" and not delivered and not discard:
                discard = "pending"  # Re-evaluate the live card on the next selection.
            stamp = utc_now()
            for nid in attempt["ids"]:
                if not delivered:
                    if discard or not batch:
                        self.db.execute("UPDATE items SET status=? WHERE nid=?",
                                        (discard or "pending", nid))
                    continue
                self.db.execute("UPDATE items SET status='sent',sent_at=? WHERE nid=?", (stamp,nid))
                self.db.execute("INSERT INTO sends(ts,nid,kind) VALUES (?,?,?)",(stamp,nid,kind))
                self.db.execute("UPDATE stories SET sent_nid=?,sent_at=? WHERE story_id="
                                "(SELECT story_id FROM items WHERE nid=?) AND sent_nid IS NULL",(nid,stamp,nid))
            if batch and (delivered or discard):
                batch["ids"].pop(0)
                batch["silent"] = batch["silent"] or delivered
                if batch["ids"]:
                    self.db.execute("UPDATE kv SET v=? WHERE k='digest_queue'", (json.dumps(batch),))
                else:
                    self.db.execute("DELETE FROM kv WHERE k='digest_queue'")
            if attempt["day"] and ((delivered and not batch) or
                                   (batch and not batch["ids"] and batch["silent"])):
                self.db.execute("INSERT OR REPLACE INTO kv VALUES ('last_digest_day',?)", (attempt["day"],))
            self.db.execute("DELETE FROM kv WHERE k='digest_inflight'")

    def mark_all_pending_dropped(self, reason="bootstrap"):
        self.db.execute(
            "UPDATE items SET status='dropped' WHERE status='pending'")
        self.db.commit()

    def expire_pending(self, ttl_hours):
        self.db.execute(
            "UPDATE items SET status='expired' WHERE status='pending' AND "
            "julianday(COALESCE(json_extract(extra, '$.freshness_at'),discovered)) < julianday('now') - "
            "MAX(?,COALESCE(json_extract(extra, '$.max_age_hours'),?))/24.0",
            (ttl_hours, ttl_hours),
        )
        self.db.commit()

    def record_source_probe(self, name, newest, fetched, new_items, seconds, error=None):
        state = self.source_state(name) or {}
        retry_at = None
        if error:
            delay = min(3600, 60 * 2 ** min(6, max(0, state.get("fail_count", 1)-1)))
            retry_at = (datetime.now(timezone.utc)+timedelta(seconds=delay)).isoformat(timespec="seconds")
        self.db.execute("UPDATE sources SET last_check=?,newest=COALESCE(?,newest), "
                        "fetched=?,new_items=?,seconds=?,retry_at=? WHERE name=?",
                        (utc_now(), newest or None, fetched, new_items, round(seconds, 3), retry_at, name))
        self.db.commit()

    def record_collection(self, started, label, stats):
        self.db.execute("INSERT INTO collection_runs (started,finished,label,stats) VALUES (?,?,?,?)",
                        (started, utc_now(), label, json.dumps(stats, ensure_ascii=False)))
        cutoff = (datetime.now(timezone.utc)-timedelta(days=14)).isoformat(timespec="seconds")
        self.db.execute("DELETE FROM collection_runs WHERE finished<?", (cutoff,))
        self.db.execute("DELETE FROM observations WHERE ts<?", (cutoff,))
        self.db.commit()

    def last_collection(self):
        row = self.db.execute("SELECT * FROM collection_runs ORDER BY id DESC LIMIT 1").fetchone()
        return dict(row) if row else None

    def backfill_links(self, uid, links):
        """Attach outbound links to an item stored before links were persisted.

        Telegram channels quote primary sources; their x.com links are the
        cheapest X discovery channel we have, so old rows are upgraded in place
        when the post is seen again.
        """
        if not links:
            return
        row = self.db.execute("SELECT extra FROM items WHERE uid=?", (uid,)).fetchone()
        if not row:
            return
        try:
            extra = json.loads(row["extra"] or "{}")
        except ValueError:
            extra = {}
        if not isinstance(extra, dict):
            extra = {}
        if extra.get("links"):
            return
        extra["links"] = links[:12]
        self.db.execute("UPDATE items SET extra=? WHERE uid=?",
                        (json.dumps(extra, ensure_ascii=False), uid))
        self.db.commit()

    def item(self, nid):
        row = self.db.execute("SELECT * FROM items WHERE nid=?", (nid,)).fetchone()
        return decode_extra(dict(row)) if row else None

    def set_feedback(self, nid, verdict, keywords=None):
        row = self.item(nid)
        self.db.execute(
            "UPDATE items SET feedback=?, feedback_at=? WHERE nid=?",
            (verdict, utc_now(), nid),
        )
        self.db.execute(
            "INSERT INTO feedback_log (ts, nid, source, verdict, keywords) VALUES (?,?,?,?,?)",
            (utc_now(), nid, (row or {}).get("source"), verdict,
             ",".join(keywords or [])),
        )
        self.db.commit()
        return row

    def recent_sent(self, limit=20):
        rows = self.db.execute(
            """SELECT * FROM items WHERE status='sent'
               ORDER BY sent_at DESC LIMIT ?""", (limit,)).fetchall()
        return [decode_extra(dict(r)) for r in rows]

    def counts(self):
        out = {}
        for row in self.db.execute(
                "SELECT status, COUNT(*) c FROM items GROUP BY status"):
            out[row["status"]] = row["c"]
        out["feedback"] = {
            r["feedback"]: r["c"] for r in self.db.execute(
                "SELECT feedback, COUNT(*) c FROM items WHERE feedback IS NOT NULL "
                "GROUP BY feedback")
        }
        return out

    # ---------------------------------------------------------------- sources
    def source_state(self, name):
        row = self.db.execute("SELECT * FROM sources WHERE name=?", (name,)).fetchone()
        return dict(row) if row else None

    def touch_source_ok(self, name, group=None, etag=None, last_modified=None,
                        not_modified=False):
        state = self.source_state(name)
        if state is None:
            self.db.execute(
                "INSERT INTO sources (name, group_name, ok_count) VALUES (?,?,0)",
                (name, group))
            state = {"etag": None, "last_modified": None, "ok_count": 0}
        self.db.execute(
            """UPDATE sources SET group_name=?, last_ok=?, last_error=NULL,
                   fail_count=0, ok_count=ok_count+1,
                   etag=COALESCE(?, etag),
                   last_modified=COALESCE(?, last_modified)
               WHERE name=?""",
            (group, utc_now(), etag, last_modified, name),
        )
        self.db.commit()

    def touch_source_error(self, name, error, group=None):
        state = self.source_state(name)
        if state is None:
            self.db.execute(
                "INSERT INTO sources (name, group_name, fail_count) VALUES (?,?,0)",
                (name, group))
        self.db.execute(
            "UPDATE sources SET last_error=?, fail_count=fail_count+1, group_name=? "
            "WHERE name=?",
            (str(error)[:300], group, name),
        )
        self.db.commit()

    def source_health(self):
        rows = self.db.execute(
            """SELECT name, group_name, ok_count, fail_count, last_ok, last_error
               FROM sources ORDER BY name""").fetchall()
        return [dict(r) for r in rows]

    # --------------------------------------------------------------------- kv
    def kv_get(self, key, default=None):
        row = self.db.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
        return row["v"] if row else default

    def kv_set(self, key, value):
        self.db.execute(
            "INSERT INTO kv (k, v) VALUES (?,?) "
            "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
            (key, str(value) if value is not None else None),
        )
        self.db.commit()

    # ---------------------------------------------------------------- weights
    def save_for_post(self, row, adjustments):
        with self.db:
            added = self.db.execute("INSERT OR IGNORE INTO bookmarks(curl,snapshot,saved_at) VALUES (?,?,?)",
                                    (bookmark_key(row), json.dumps(row), utc_now()))
            if not added.rowcount:
                restored = self.db.execute("UPDATE bookmarks SET hidden=0 WHERE curl=? AND hidden=1",
                                           (bookmark_key(row),))
                return bool(restored.rowcount)
            for kind, key, delta in adjustments:
                self._adjust_weight(kind, key, delta)
            return True

    def remove_bookmark(self, key):
        with self.db:
            self.db.execute("UPDATE bookmarks SET hidden=1 WHERE id=?", (key,))

    def bump_weight(self, kind, key, delta, cap=3.0):
        with self.db:
            self._adjust_weight(kind, key, delta, cap)

    def _adjust_weight(self, kind, key, delta, cap=3.0):
        if not key:
            return
        row = self.db.execute(
            "SELECT value, n FROM weights WHERE kind=? AND key=?", (kind, key)
        ).fetchone()
        if row is None:
            value, n = 0.0, 0
        else:
            value, n = row["value"], row["n"]
        value = max(-cap, min(cap, value + delta))
        self.db.execute(
            "INSERT INTO weights (kind, key, value, n) VALUES (?,?,?,?) "
            "ON CONFLICT(kind, key) DO UPDATE SET value=excluded.value, n=excluded.n",
            (kind, key, value, n + 1),
        )

    def weights(self):
        out = {}
        for row in self.db.execute("SELECT kind, key, value, n FROM weights"):
            out.setdefault(row["kind"], {})[row["key"]] = (row["value"], row["n"])
        return out

    # ---------------------------------------------------------------- delivery
    def sends_since(self, cutoff_iso):
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM sends WHERE ts >= ? ORDER BY ts", (cutoff_iso,))]

    def last_send_at(self):
        row = self.db.execute("SELECT ts FROM sends ORDER BY id DESC LIMIT 1").fetchone()
        return row["ts"] if row else None

    # ------------------------------------------------------------ route health
    def route_blocked(self, route):
        """True while a discovery route is cooling down after a block."""
        row = self.db.execute(
            "SELECT blocked_until FROM route_state WHERE route=?", (route,)).fetchone()
        if not row or not row["blocked_until"]:
            return False
        try:
            until = datetime.fromisoformat(row["blocked_until"])
        except ValueError:
            return False
        if until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) < until

    def route_note(self, route, ok, status=None, cooldown_minutes=30):
        """Record a route outcome; block it for a while after a block/limit."""
        if ok:
            self.db.execute(
                "INSERT INTO route_state (route, last_ok, fail_count, last_status, "
                "blocked_until) VALUES (?,?,0,?,NULL) "
                "ON CONFLICT(route) DO UPDATE SET last_ok=excluded.last_ok, "
                "fail_count=0, last_status=excluded.last_status, blocked_until=NULL",
                (route, utc_now(), str(status or "ok")))
        else:
            blocked_until = None
            if status in (403, 429, 451, 0, 502, 503, "parse", "whitelist"):
                blocked_until = (
                    datetime.now(timezone.utc)
                    + timedelta(minutes=cooldown_minutes)
                ).isoformat(timespec="seconds")
            self.db.execute(
                "INSERT INTO route_state (route, fail_count, last_status, blocked_until) "
                "VALUES (?,1,?,?) ON CONFLICT(route) DO UPDATE SET "
                "fail_count=fail_count+1, last_status=excluded.last_status, "
                "blocked_until=COALESCE(excluded.blocked_until, route_state.blocked_until)",
                (route, str(status), blocked_until))
        self.db.commit()

    def route_health(self):
        rows = self.db.execute(
            "SELECT route, blocked_until, last_ok, fail_count, last_status "
            "FROM route_state ORDER BY route").fetchall()
        return [dict(r) for r in rows]

    # ----------------------------------------------------------------- stories
    def assign_story(self, nid, title, summary, source, group,
                     window_minutes=90, min_shared=2, fuzzy=0.45, author_url=None):
        """Attach an item to the story it belongs to, creating one if needed.

        Matching runs on two signals, because neither alone is enough:
        shared proper names (which survive translation, so a Russian and an
        English carrier of one event still meet) and fuzzy title similarity
        (which catches rewrites inside one language that share no rare name).
        """
        # Title plus the opening of the summary: a full abstract adds dozens
        # of generic technical words that drown the identifying names.
        from .events import identity, subject
        event = identity({"title": title, "summary": summary, "source_group": group})
        entities = entity_tokens(title, (summary or "")[:300])
        signature = " ".join(sorted(
            w for w in re.findall(r"[a-zа-яё0-9]{3,}", (title or "").lower())))
        # Author essays on different questions can share most headline words.
        # Let the semantic repeat check decide across distinct articles.
        if author_url:
            event = "article:" + canonical_url(author_url)
        kind = subject(title, event)
        if event:
            signature = "@" + event
        elif kind:
            signature = kind + "|" + signature
        mine = set(signature.rpartition("|")[2].split())
        cutoff = (datetime.now(timezone.utc)
                  - timedelta(minutes=window_minutes)).isoformat(timespec="seconds")

        with self._lock:
            rows = self.db.execute(
                "SELECT story_id, signature, entities FROM stories "
                "WHERE last_seen >= ? ORDER BY last_seen DESC LIMIT 400",
                (cutoff,)).fetchall()

            best_id, best_rank = None, 0.0
            for row in rows:
                if event or (row["signature"] or "").startswith("@"):
                    if signature == row["signature"]:
                        best_id = row["story_id"]
                        break
                    continue
                # Old untyped seeds cannot absorb a specific action just
                # because the same people and products are named.
                other_kind, _, words = (row["signature"] or "").rpartition("|")
                if kind != other_kind:
                    continue
                theirs = set(words.split())
                common = mine & theirs
                distinct = common - _COMMON_ENTITIES - _GENERIC_TOKENS
                # Incidental matches in the abstracts cannot identify two
                # projects whose headlines share only the same brands.
                if not distinct and common & _COMMON_ENTITIES:
                    continue
                try:
                    core = set(json.loads(row["entities"] or "[]"))
                except ValueError:
                    core = set()
                rank = 0.0
                shared = entities & core
                if len(shared) >= min_shared and core and entities:
                    # Containment, not raw count: two headlines that share two
                    # names out of three are the same event, two that share two
                    # names out of twenty are both merely about big AI labs.
                    overlap = len(shared) / float(min(len(entities), len(core)))
                    rare = shared - _COMMON_ENTITIES
                    # Containment is required in every case. Raw counts do not
                    # survive long text: two unrelated arXiv abstracts share
                    # three technical words without effort, and trusting the
                    # count alone merged 71 papers into one "story".
                    # Beyond that, two shared names are evidence only when one
                    # of them is not a household name.
                    if overlap >= 0.5 and rare:
                        rank = 1.0 + overlap + 0.5 * len(rare)
                if rank == 0.0 and signature and row["signature"]:
                    # Word-set overlap, not string similarity. Comparing two
                    # alphabetically sorted sentences with SequenceMatcher
                    # measures how similar their letters are, which is why an
                    # Apple interview and a Russian 5G item once landed in the
                    # same story: unrelated sentences in one language share a
                    # lot of letters in sorted order.
                    if len(common) >= 3 and distinct:
                        # An extended headline can quote almost the whole
                        # shorter claim while the two abstracts barely overlap.
                        if len(distinct) >= 4 and len(common) >= .8 * min(len(mine), len(theirs)):
                            rank = .8
                        union = mine | theirs
                        jaccard = len(common) / float(len(union) or 1)
                        if jaccard >= fuzzy:
                            rank = jaccard
                if rank > best_rank:
                    best_id, best_rank = row["story_id"], rank

            now = utc_now()
            if best_id is None:
                cursor = self.db.execute(
                    "INSERT INTO stories (signature, entities, first_seen, last_seen) "
                    "VALUES (?,?,?,?)",
                    (signature, json.dumps(sorted(entities)), now, now))
                best_id = cursor.lastrowid
            else:
                # The seed item's names stay the story's identity. Merging every
                # match's names in made the set grow without bound, and a story
                # that knows a hundred names matches everything: one run ended
                # with 123 unrelated items in a single "story".
                self.db.execute(
                    "UPDATE stories SET last_seen=? WHERE story_id=?", (now, best_id))

            self.db.execute(
                "INSERT OR IGNORE INTO story_items (story_id, nid, source, grp, ts) "
                "VALUES (?,?,?,?,?)", (best_id, nid, source, group, now))
            self.db.execute("UPDATE items SET story_id=? WHERE nid=?", (best_id, nid))
            self.db.commit()
        return best_id

    def story_stats(self, story_id):
        """How many independent carriers this story has, and whether it was sent."""
        if not story_id:
            return {"sources": 0, "groups": 0, "sent_nid": None, "first_seen": None}
        row = self.db.execute(
            """SELECT count(DISTINCT outlet(source)) s,count(DISTINCT grp) g FROM (
                SELECT source,outlet_group(source,grp) AS grp FROM story_items WHERE story_id=?
                UNION ALL SELECT h.source,NULL FROM sightings h JOIN items i ON h.nid=i.nid WHERE i.story_id=?
            )""", (story_id,story_id)).fetchone()
        head = self.db.execute(
            "SELECT sent_nid, first_seen FROM stories WHERE story_id=?",
            (story_id,)).fetchone()
        return {
            "sources": (row["s"] if row else 0) or 0,
            "groups": (row["g"] if row else 0) or 0,
            "sent_nid": head["sent_nid"] if head else None,
            "first_seen": head["first_seen"] if head else None,
        }

    def adopt_publisher_copy(self, item, window_minutes=360, *, confirmed=False):
        """Prefer confirmed announcements over weak copies, and publisher text over tips."""
        canonical = canonical_url(item.get("url"))
        if not canonical or not item.get("published"):
            return
        with self._lock, self.db:
            eligible = "sent_at IS NULL AND feedback IS NULL "
            if (item.get("extra") or {}).get("author_article"):
                eligible += """AND (source_group='community' OR source=?)
                               AND status IN ('pending','stale','expired','rejected')
                               AND json_extract(extra,'$.author_article') IS NULL"""
            elif confirmed:
                # A date-only listing may have expired at noon UTC before RSS
                # supplied the time. Refine the same announcement in place:
                # keep its story, verdict, repeat decisions and delivery state.
                if (item.get("extra") or {}).get("date_precision") != "day":
                    corrected = self.db.execute("""
                        UPDATE items SET published=?,extra=json_remove(extra,'$.date_precision'),status='pending',
                            summary=CASE WHEN coalesce(summary,'')=''
                                          AND NOT EXISTS (SELECT 1 FROM verdicts WHERE nid=items.nid)
                                         THEN ? ELSE summary END
                        WHERE curl=? AND sent_at IS NULL AND feedback IS NULL AND status IN ('pending','stale')
                          AND normalized_title(title)=normalized_title(?)
                          AND json_extract(extra,'$.announcement') IS NOT NULL
                          AND json_extract(extra,'$.date_precision')='day'
                          AND published=? || 'T00:00:00+00:00'
                    """, (item["published"], item.get("summary") or "", canonical,
                          item["title"], item["published"][:10]))
                    if corrected.rowcount:
                        self.db.execute("""
                            UPDATE confirmations SET published=? WHERE nid IN
                            (SELECT nid FROM items WHERE curl=? AND published=?) AND published=?
                        """, (item["published"], canonical, item["published"], item["published"][:10]))
                        return
                eligible += """AND status IN ('pending','rejected')
                               AND (json_extract(extra,'$.announcement') IS NULL OR
                                    json_extract(extra,'$.date_precision') IS NOT 'day')
                               AND NOT EXISTS (SELECT 1 FROM confirmations c WHERE c.nid=items.nid)"""
            elif item["source"] == "openai_announcements" and (item.get("extra") or {}).get("feature_article"):
                # A nonempty redirect teaser may still contain only the headline.
                eligible += """AND source_group IN ('community','aggregator')
                               AND status IN ('pending','rejected')
                               AND NOT EXISTS (SELECT 1 FROM dedup_checks d WHERE d.nid=items.nid
                                               AND d.duplicate_of IS NOT NULL)"""
            else:
                eligible += """AND source_group='community'
                               AND (status='pending' OR (status='rejected' AND coalesce(summary,'')=''))"""
            params = (item["source"],) if (item.get("extra") or {}).get("author_article") else ()
            row = self.db.execute("SELECT nid,source FROM items WHERE curl=? AND " + eligible,
                                  (canonical, *params)).fetchone()
            if not row:
                return
            nid = row["nid"]
            updated = self.db.execute("""
                UPDATE OR IGNORE items SET uid=?,url=?,source=?,source_group=?,title=?,summary=?,published=?,extra=?,
                                           status='pending',score=0,ready_at=NULL
                WHERE nid=? AND """ + eligible, (item["uid"], item["url"], item["source"], item.get("source_group"), item["title"],
                  item.get("summary") or "", item["published"], queue_extra(item), nid, *params))
            if updated.rowcount:
                # A previously judged headline has different evidence; its
                # verdict and repeat checks must not mask the publisher's copy.
                for table in ("verdicts", "dedup_checks", "judge_failures", "repeat_failures"):
                    self.db.execute("DELETE FROM " + table + " WHERE nid=?", (nid,))

                self.db.execute("INSERT OR IGNORE INTO sightings VALUES (?,?,?)", (nid, row["source"], utc_now()))
                self.db.execute("DELETE FROM story_items WHERE nid=?", (nid,))
                self.assign_story(nid, item["title"], item.get("summary"), item["source"],
                                  item.get("source_group"), window_minutes=window_minutes,
                                  author_url=item["url"] if params else None)

    def confirm(self, item):
        with self.db:
            self.db.execute("""
                INSERT OR IGNORE INTO confirmations(nid,source,published,observed)
                SELECT nid,?,?,? FROM items WHERE curl=? OR uid=? ORDER BY nid LIMIT 1
            """, (item["source"], publication_stamp(item), utc_now(), canonical_url(item["url"]), item["uid"]))

    def record_ready(self, rows):
        ids = [row["nid"] for row in rows if not row.get("ready_at")]
        if ids:
            stamp = utc_now()
            with self.db:
                self.db.executemany("UPDATE items SET ready_at=? WHERE nid=? AND ready_at IS NULL",
                                    [(stamp, nid) for nid in ids])

    def record_sighting(self, item, source):
        canonical = canonical_url(item.get("url"))
        self.db.execute("""
            INSERT OR IGNORE INTO sightings(nid,source,ts)
            SELECT nid,?,? FROM items WHERE uid=? OR (curl=? AND curl!='') ORDER BY nid LIMIT 1
        """, (source, utc_now(), item["uid"], canonical))
        self.db.commit()

    def control_results(self):
        return self.db.execute("""
            SELECT c.url,c.day,c.reference,min(i.discovered) found,
                   min(coalesce(i.sent_at,s.sent_at)) delivered
              FROM control_events c LEFT JOIN items i ON i.curl=c.url OR i.url=c.url
              LEFT JOIN stories s ON i.story_id=s.story_id
             WHERE c.day>=date('now','+3 hours','-6 days') GROUP BY c.url ORDER BY c.day DESC""").fetchall()

    def accelerating(self, story_id):
        """Multiple new outlets in an hour versus their previous five-hour pace."""
        if not story_id:
            return False
        row = self.db.execute("""
            SELECT count(DISTINCT CASE WHEN julianday(ts)>=julianday('now','-1 hour') THEN outlet(source) END),
                   count(DISTINCT CASE WHEN julianday(ts)<julianday('now','-1 hour') THEN outlet(source) END)
            FROM (
                SELECT source,ts FROM story_items WHERE story_id=?
                UNION ALL SELECT h.source,h.ts FROM sightings h JOIN items i ON i.nid=h.nid WHERE i.story_id=?
            ) WHERE julianday(ts)>=julianday('now','-6 hours')
        """, (story_id,story_id)).fetchone()
        return row[0] >= 2 and row[0] > row[1] / 5

    def story_carriers(self, story_id):
        """(source, group) pairs carrying a story."""
        if not story_id:
            return []
        rows = self.db.execute(
            "SELECT DISTINCT source, outlet_group(source,grp) AS grp FROM story_items WHERE story_id=?",
            (story_id,)).fetchall()
        return [(r["source"], r["grp"]) for r in rows]

    def sent_since(self, hours, limit=-1):
        """Items delivered in the last `hours`, newest first."""
        cutoff = (datetime.now(timezone.utc)
                  - timedelta(hours=hours)).isoformat(timespec="seconds")
        rows = self.db.execute(
            "SELECT nid, title, summary, source, source_group, url, story_id, sent_at, extra FROM items "
            "WHERE status='sent' AND sent_at >= ? ORDER BY sent_at DESC,nid DESC LIMIT ?",
            (cutoff, limit)).fetchall()
        return [decode_extra(dict(r)) for r in rows]

    def last_send_id(self):
        row = self.db.execute("SELECT MAX(id) m FROM sends").fetchone()
        return (row["m"] if row else 0) or 0

    def prune_stories(self, keep_hours=72):
        cutoff = (datetime.now(timezone.utc)
                  - timedelta(hours=keep_hours)).isoformat(timespec="seconds")
        with self._lock:
            self.db.execute(
                "DELETE FROM story_items WHERE story_id IN "
                "(SELECT story_id FROM stories WHERE last_seen < ?)", (cutoff,))
            self.db.execute("DELETE FROM stories WHERE last_seen < ?", (cutoff,))
            self.db.commit()

    def close(self):
        try:
            self.db.close()
        except sqlite3.Error:
            pass
