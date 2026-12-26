"""Pipeline: fetch -> normalize -> dedupe -> score -> judge -> deliver.

This is the part that decides what actually reaches the operator. It encodes the
"few, fresh, on format" rule:

  * an editorial judge: the free heuristic ranks everything and shortlists, the
    LLM decides whether an item fits the reference channels (editorial.md) and
    writes the draft; bounded publisher templates cover editor outages;
  * hard budgets per hour and per day plus a minimum gap between messages, and
    a smaller breaking lane for the story of the day;
  * repeat control on three levels: story clusters, a cheap match against what
    was sent in the last few days, and the editor's own repeat check.
    News sagas resurface for days (recaps, reactions), so the window is four
    days by default, not one.

Everything that talks to the model runs in the collection thread (judging and
the repeat check); the delivery side only reads stored answers, because it
shares its thread with Telegram commands and buttons.
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from . import events as headlines, feeds, render, score as scoring, x_sources, http
from .store import publication_stamp, _COMMON_ENTITIES, canonical_url, entity_tokens, outlet_name, title_key, utc_now  # noqa: F401

REFERENCE_ROLE = "reference"


# --------------------------------------------------------------------------- #
# verdict storage (LLM results live next to the items)
# --------------------------------------------------------------------------- #

def ensure_verdict_table(store):
    # Once per connection: the delivery loop calls this every few seconds, and
    # a needless write there competes with the collection thread.
    if getattr(store, "_editor_tables", False):
        return
    store.db.execute(
        "CREATE TABLE IF NOT EXISTS verdicts (nid INTEGER PRIMARY KEY, verdict TEXT, ts TEXT)")
    store.db.execute(
        "CREATE TABLE IF NOT EXISTS dedup_checks (nid INTEGER PRIMARY KEY, "
        "last_send_id INTEGER, duplicate_of INTEGER, ts TEXT)")
    store.db.execute(
        "CREATE TABLE IF NOT EXISTS judge_failures (nid INTEGER PRIMARY KEY, "
        "failures INTEGER, last_error TEXT, ts TEXT)")
    store.db.execute(
        "CREATE TABLE IF NOT EXISTS repeat_failures (nid INTEGER PRIMARY KEY, "
        "last_send_id INTEGER, failures INTEGER, last_error TEXT, ts TEXT)")
    store.db.commit()
    store._editor_tables = True


def get_verdict(store, nid):
    row = store.db.execute("SELECT verdict FROM verdicts WHERE nid=?", (nid,)).fetchone()
    if not row or not row["verdict"]:
        return None
    try:
        value = json.loads(row["verdict"])
        return value if isinstance(value, dict) else None
    except ValueError:
        return None


def set_verdict(store, nid, verdict):
    store.db.execute(
        "INSERT INTO verdicts (nid, verdict, ts) VALUES (?,?,?) "
        "ON CONFLICT(nid) DO UPDATE SET verdict=excluded.verdict, ts=excluded.ts",
        (nid, json.dumps(verdict, ensure_ascii=False), utc_now()))
    store.db.commit()


def needs_judgement(verdict, llm):
    """True when the editor has not seen the item under the current profile."""
    if not verdict:
        return True
    tag = getattr(llm, "profile_tag", None)
    return bool(tag) and verdict.get("profile_tag") != tag


def is_item_fault(error):
    """Did the judge fail because of this item rather than the API?

    A 4xx other than 429 or an unparseable answer repeats for the same input;
    timeouts, TLS drops and 5xx say nothing about the item.
    """
    text = str(error)
    if text.startswith("model returned"):
        return True
    return text.startswith("HTTP 400")


def judge_failures(store):
    return {row["nid"]: row["failures"] for row in
            store.db.execute("SELECT nid, failures FROM judge_failures")}


def note_judge_failure(store, nid, error):
    store.db.execute(
        "INSERT INTO judge_failures (nid, failures, last_error, ts) VALUES (?,1,?,?) "
        "ON CONFLICT(nid) DO UPDATE SET failures=failures+1, last_error=excluded.last_error, "
        "ts=excluded.ts", (nid, str(error)[:300], utc_now()))
    store.db.commit()


# --------------------------------------------------------------------------- #
# stage 1: fetch
# --------------------------------------------------------------------------- #

def source_index(sources):
    return {s["name"]: s for s in sources}


def reference_channels(sources):
    """Source name -> channel handle for the reference channels.

    Their posts are not news for the operator - he reads those channels - but
    they are the best available signal of what the target audience cares about.
    They join story clusters and lift the stories they confirm; they are never
    judged or delivered on their own.
    """
    return {s["name"]: (s.get("channel") or s["name"]) for s in sources or []
            if s.get("role") == REFERENCE_ROLE}


def story_view(store, story_id, references=None):
    """Carriers of a story, with the reference channels counted apart.

    A reference post is a confirmation, not an independent outlet: counting it
    as one more group as well would pay the same signal twice.
    """
    references = references or {}
    head = store.story_stats(story_id)
    carriers = store.story_carriers(story_id)
    primary = [(source, group) for source, group in carriers if source not in references]
    return {
        "sources": max(len({outlet_name(source) for source, _ in primary}), head["sources"] -
                       len({source for source, _ in carriers if source in references})),
        "groups": len({group for _, group in primary if group}),
        "reference": sorted({references[source] for source, _ in carriers
                             if source in references}),
        "sent_nid": head["sent_nid"],
        "first_seen": head["first_seen"],
    }


# --------------------------------------------------------------------------- #
# cross-source duplicate detection
# --------------------------------------------------------------------------- #

_STOPWORDS = {
    "the", "a", "an", "of", "in", "on", "for", "and", "or", "to", "with", "is",
    "are", "new", "how", "why", "what", "its", "it", "this", "that", "at", "as",
    "by", "from", "be", "will", "has", "have", "not", "but", "you", "your",
    "и", "в", "во", "на", "с", "со", "для", "от", "по", "из", "что", "как",
    "это", "не", "а", "но", "уже", "все", "весь", "или",
}

# Words an event key uses for "what happened" rather than "to what". Two keys
# that differ only in these describe the same event.
_EVENT_VERBS = {
    "release", "releases", "released", "launch", "launches", "launched",
    "announce", "announces", "announced", "ship", "ships", "shipped", "unveil",
    "unveils", "introduce", "introduces", "debut", "debuts", "publish",
    "publishes", "open-sources", "rolls", "out", "update", "updates", "model",
    "says", "reports", "confirms", "officially", "drops",
}


def title_signature(title):
    words = re.findall(r"[a-z0-9а-яё]+", (title or "").lower())
    return " ".join(w for w in words if w not in _STOPWORDS and len(w) > 2)


def similar_to_any(title, titles, threshold=0.82):
    """True when `title` reads as the same story as one already selected."""
    import difflib

    signature = title_signature(title)
    if not signature:
        return False
    for other in titles:
        candidate = title_signature(other)
        if not candidate:
            continue
        if signature == candidate:
            return True
        if difflib.SequenceMatcher(None, signature, candidate).ratio() >= threshold:
            return True
    return False


def event_tokens(text):
    """Words of the editor's event key ("deepseek releases v4.1 flash").

    Bare numbers stay: "claude opus 5" and "claude opus 6" are different events.
    """
    return {word for word in re.findall(r"[a-z0-9][a-z0-9.\-]*", str(text or "").lower())
            if (len(word) > 1 or word.isdigit()) and word not in _STOPWORDS}


def recent_entry(row, verdict):
    verdict = verdict or {}
    identity = headlines.identity(row)
    title, paragraphs = render.repeat_copy(row, verdict) or ("", [])
    angles = [text for _, text, _ in render.article_angles(row, verdict)]
    return {
        "nid": row.get("nid"),
        "story_id": row.get("story_id"),
        "title": row.get("title") or "",
        "title_ru": str(verdict.get("title_ru") or ""),
        "identity": identity,
        "subject": headlines.subject(row.get("title") or "", identity),
        "url": canonical_url(row.get("url")),
        "methods": headlines.methods(" ".join([title, *paragraphs, *angles])),
        "article": bool((row.get("extra") or {}).get("author_article")),
        "card": (row, verdict),
        "event": event_tokens(verdict.get("event")),
        "entities": entity_tokens(row.get("title"), str(verdict.get("title_ru") or "")),
    }


def restricted(row, cfg):
    if not cfg.get("independent_sources_only"):
        return False
    from urllib.parse import urlsplit
    try:
        host = (urlsplit(row.get("url") or "").hostname or "").lower()
    except ValueError:
        return True
    if row.get("source") in cfg.get("inactive_owner_sources", ()):
        return True
    if row.get("source_group") == "publisher" and str(row.get("source", "")).startswith("publisher:"):
        return row["source"] not in {"publisher:%s" % c for c in cfg.get("authorized_channel_ids", [])}
    return (str(row.get("source", "")).startswith(("tg_", "x_"))
            or row.get("source_group") in {"x", "telegram"}
            or any(host == d or host.endswith("." + d) for d in
                   ("x.com", "twitter.com", "t.me", "telegram.me", "xcancel.com")))


def recent_sent(store, cfg):
    """What the operator got in the repeat window, newest first."""
    hours = float(cfg.get("dedup_window_hours", 96))
    return [recent_entry(row, get_verdict(store, row["nid"]))
            for row in store.sent_since(hours) if not restricted(row, cfg)]


def _names_nothing_new(mine, theirs, minimum=3):
    """One side names nothing the other does not, and they share enough.

    Plain overlap is not enough: "gemini 3 pro" and "gemini 3 flash" share three
    words out of four and are still two releases. Each has a word the other
    lacks - that is what makes them different events.
    """
    if len(mine & theirs) < minimum:
        return False
    return mine <= theirs or theirs <= mine


def matches_recent(row, verdict, recent):
    """The cheap repeat check against what the operator already got.

    Strict on purpose, because it runs without a model and its answer is final:
    it fires only when one event key (verbs aside) or one set of headline names
    adds nothing to the other. Anything fuzzier is left to the editor's check.
    """
    mine = recent_entry(row, verdict)
    mine_event = mine["event"] - _EVENT_VERBS
    for other in recent:
        if other["nid"] == mine["nid"]:
            continue
        if mine["story_id"] and other["story_id"] == mine["story_id"]:
            return other
        if headlines.independent_followup(mine, other):
            continue
        if mine["identity"] and other.get("identity"):
            if mine["identity"] == other["identity"]:
                return other
            continue
        if mine["article"] and other.get("article"):
            continue
        if ((mine_event & other["event"]) - _COMMON_ENTITIES - _EVENT_VERBS
                and _names_nothing_new(mine_event, other["event"] - _EVENT_VERBS)):
            return other
        rare = (mine["entities"] & other["entities"]) - _COMMON_ENTITIES
        if len(rare) >= 2 and _names_nothing_new(mine["entities"], other["entities"]):
            return other
    return None


def repeat_state(store, nid, last_send_id):
    """The editor's stored repeat answer for this item, if it is still current.

    Returns ("clear", None), ("repeat", nid of the sent item) or None when the
    question has not been asked since the last delivery.
    """
    row = store.db.execute(
        "SELECT last_send_id, duplicate_of FROM dedup_checks WHERE nid=?", (nid,)).fetchone()
    if not row or row["last_send_id"] != last_send_id:
        return None
    if row["duplicate_of"]:
        return ("repeat", row["duplicate_of"])
    return ("clear", None)


def save_repeat_state(store, nid, last_send_id, duplicate_of):
    store.db.execute(
        "INSERT INTO dedup_checks (nid, last_send_id, duplicate_of, ts) VALUES (?,?,?,?) "
        "ON CONFLICT(nid) DO UPDATE SET last_send_id=excluded.last_send_id, "
        "duplicate_of=excluded.duplicate_of, ts=excluded.ts",
        (nid, last_send_id, duplicate_of, utc_now()))
    store.db.commit()


def digest_only(row, mode):
    headline_tip = (row.get("source_group") == "community" and not row.get("summary") and scoring.event_topic(row))
    return mode == "digest" or scoring.uncertain_event(row) or headline_tip


def confirmed(row, source, cfg):
    age = item_age_hours(row)
    return (age is not None and -float(cfg.get("future_tolerance_minutes", 15))/60 <= age
            <= float(cfg.get("max_age_hours", 6))
            and (row.get("extra") or {}).get("freshness_basis") not in ("discovery", "interest_growth")
            and bool(headlines.official_copy(row, source)))


def fresh_launch(row):
    """Protect the first hour of model launches."""
    age = item_age_hours(row)
    return age is not None and age <= 1 and headlines.identity(row).startswith(("release:", "bundle:"))


def priority_report(row, cfg, user_rules):
    from .preferences import priority
    if priority(user_rules, row) in ("less", "digest"):
        return False
    if not (scoring.model_schedule_report(row) or headlines.feature_report(row)
            or headlines.launch_report(row) and fresh_launch(row)):
        return False
    age = item_age_hours(row)
    return (age is not None and -float(cfg.get("future_tolerance_minutes", 15))/60 <= age
            <= float(cfg.get("max_age_hours", 6)) and
            (row.get("extra") or {}).get("freshness_basis") not in ("discovery", "interest_growth"))


def fresh_candidates(store, limit):
    rows = store.pending(limit=limit, order="fresh")
    if len(rows) == limit:
        ids = {row["nid"] for row in rows}
        for order in ("announcements", "pitches"):
            extra = [row for row in store.pending(limit=limit, order=order) if row["nid"] not in ids]
            rows.extend(extra)
            ids.update(row["nid"] for row in extra)
    return rows


def delivery_candidates(store, cfg):
    limit = int(cfg.get("pending_scan_limit", 300))
    ranked = store.pending(limit=limit)
    if len(ranked) == limit:
        ranked_ids = {row["nid"] for row in ranked}
        ranked.extend(row for row in fresh_candidates(store, limit)
                      if row["nid"] not in ranked_ids and
                      (scoring.model_schedule_report(row) or headlines.feature_report(row) or headlines.launch_report(row)
                       or (row.get("extra") or {}).get("announcement")
                       or (row.get("extra") or {}).get("author_article")
                       or (row.get("extra") or {}).get("story_pitch")))
    return ranked


def reopen_author_repeats(store, cfg, recent):
    """Retire only pre-upgrade repeat decisions on fresh, unsent review cards."""
    key = "author_activity_repeats_v1"
    if store.kv_get(key):
        return
    with store.db:
        if not store.db.execute("INSERT OR IGNORE INTO kv (k,v) VALUES (?, '1')", (key,)).rowcount:
            return
        activity_only = not store.db.execute(
            "INSERT OR IGNORE INTO kv (k,v) VALUES ('author_fact_repeats_v1', '1')").rowcount
        rows = store.db.execute("""
            SELECT i.nid, d.duplicate_of FROM dedup_checks d JOIN items i ON i.nid=d.nid
            LEFT JOIN stories s ON s.story_id=i.story_id
            WHERE d.duplicate_of > 0 AND i.status IN ('duplicate','pending')
              AND i.sent_at IS NULL AND s.sent_nid IS NULL
              AND json_extract(i.extra, '$.author_article') = 1
              AND NOT EXISTS (SELECT 1 FROM sends WHERE nid=i.nid)
        """).fetchall()
        by_nid = {item["nid"]: item for item in recent}
        for entry in rows:
            nid = entry["nid"]
            row = store.item(nid)
            verdict = get_verdict(store, nid)
            if (verdict and verdict.get("review_only") and not too_old_to_send(row, cfg)
                    and render.repeat_copy(row, verdict)):
                if activity_only:
                    matched = by_nid.get(entry["duplicate_of"])
                    if not matched or not distinct_activity(row, verdict, matched, recent):
                        continue
                store.db.execute("UPDATE dedup_checks SET last_send_id=NULL WHERE nid=?", (nid,))
                store.db.execute("UPDATE items SET status='pending' WHERE nid=?", (nid,))


def post_candidate(row, verdict, cfg, mode):
    """Only explicit approval may use an existing quiet idea slot."""
    post_score = (verdict or {}).get("post_score")
    return (cfg.get("ideas_per_day", 0) > 0 and mode not in ("less", "normal", "digest")
            and type(post_score) in (float, int) and max(7, float(cfg.get("min_score", 7))) <= post_score <= 10
            and verdict.get("verdict") == "send" and verdict.get("score", 0) >= 5
            and scoring.practical_idea(row) and not digest_only(row, mode))


def check_repeats(store, sources, cfg, llm, limit=None, priority_only=False):
    """Ask the editor about repeats for the items that could go out next.

    Runs in the collection thread: it is a network call that can take minutes
    when the API is slow, and the delivery loop shares its thread with Telegram.
    Answers are kept until the next delivery, so each question is asked once
    per state of the feed. Returns the number of model calls made.
    """
    if llm is None or not getattr(llm, "enabled", False):
        return 0
    ensure_verdict_table(store)
    limit = int(cfg.get("llm_repeat_checks_per_cycle", 6)) if limit is None else limit
    references = reference_channels(sources)
    recent = recent_sent(store, cfg)
    reopen_author_repeats(store, cfg, recent)
    last_id = store.last_send_id()
    min_score = float(cfg.get("min_score", 7.0))

    from .preferences import rules, priority
    user_rules = rules(store)
    index = source_index(sources)
    candidates = []
    attempts = {r["nid"]: dict(r) for r in store.db.execute(
        "SELECT nid,failures,ts FROM repeat_failures WHERE last_send_id=?", (last_id,))}
    max_failures = int(cfg.get("llm_item_max_failures", 2))
    for row in delivery_candidates(store, cfg):
        if attempts.get(row["nid"], {}).get("failures", 0) >= max_failures:
            continue
        if ((row.get("extra") or {}).get("price_change") or restricted(row, cfg) or scoring.promotion(row)
                or row["source"] in references or too_old_to_send(row, cfg)):
            continue
        verdict = get_verdict(store, row["nid"])
        if needs_judgement(verdict, llm) or not render.article_copy(row, verdict) or repeat_state(store, row["nid"], last_id):
            continue
        stats = story_view(store, row.get("story_id"), references)
        if stats["sent_nid"]:
            continue
        value = effective_score(row, store, cfg, stats=stats, verdict=verdict)
        if ((value >= min_score or post_candidate(row, verdict, cfg, priority(user_rules, row)))
                and not matches_recent(row, verdict, recent)):
            row["_schedule_priority"] = verdict.get("verdict") == "send" and priority_report(row, cfg, user_rules)
            row["_confirmed"] = (confirmed(row, index.get(row["source"], {}), cfg)
                                 and priority(user_rules, row) not in ("less", "digest"))
            if row["_confirmed"] and fresh_launch(row) and verdict.get("verdict") == "send":
                row["_schedule_priority"] = True
            if not priority_only or row["_schedule_priority"] or row["_confirmed"]:
                candidates.append((value, row, verdict))
    # Try unseen candidates first, then the oldest failed attempt. Network
    # failures stay unknown without monopolizing every subsequent cycle.
    candidates.sort(key=lambda entry: (
        not entry[1]["_schedule_priority"], not entry[1]["_confirmed"],
        attempts.get(entry[1]["nid"], {}).get("ts", ""), -entry[0]))

    calls = 0
    started = time.monotonic()
    for value, row, verdict in candidates:
        remaining = float(cfg.get("llm_cycle_budget_seconds", 35)) - (time.monotonic()-started)
        if remaining <= 0:
            break
        other = None
        # Leave every plausible retelling in the list, with contiguous indices.
        entry = recent_entry(row, verdict)
        comparable = [r for r in recent if not headlines.independent_followup(entry, r)]
        if comparable:
            if calls >= limit:
                break
            calls += 1
            try:
                with http.request_budget(remaining):
                    duplicate_index = llm.same_story(row, verdict, comparable)
            except Exception as exc:
                denied = str(exc) == "editor budget exhausted"
                if denied:
                    store.kv_set("editor_limited_at", utc_now())
                elif not is_item_fault(exc):
                    store.kv_set("editor_unavailable_at", utc_now())
                # A failed response is not a verified clear answer. Retry on
                # the next cycle; never store a false negative for this feed.
                increment = 1 if is_item_fault(exc) else 0
                store.db.execute(
                        "INSERT INTO repeat_failures VALUES (?,?,?,?,?) "
                        "ON CONFLICT(nid) DO UPDATE SET last_send_id=excluded.last_send_id, "
                        "failures=CASE WHEN repeat_failures.last_send_id=excluded.last_send_id "
                        "THEN repeat_failures.failures+excluded.failures ELSE excluded.failures END, "
                        "last_error=CASE WHEN excluded.last_error='editor budget exhausted' "
                        "THEN repeat_failures.last_error ELSE excluded.last_error END,ts=excluded.ts",
                        (row["nid"], last_id, increment, str(exc)[:300], utc_now()))
                store.db.commit()
                if denied:
                    return calls - 1
                continue
            if duplicate_index is not None and 0 <= duplicate_index < len(comparable):
                other = comparable[duplicate_index]
                if distinct_activity(row, verdict, other, recent):
                    other = None
        save_repeat_state(store, row["nid"], last_id, other["nid"] if other else None)
        store.db.execute("DELETE FROM repeat_failures WHERE nid=?", (row["nid"],))
        store.db.commit()
    return calls


def item_age_hours(item):
    """Age of an item in hours, or None when it carries no usable date."""
    basis = scoring.age_basis(item, datetime.now(timezone.utc))
    if not basis:
        return None
    try:
        stamp = datetime.fromisoformat(str(basis).replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - stamp).total_seconds() / 3600.0


def is_fresh_enough(item, cfg):
    """Collection gate. Undated items are admitted but never treated as fresh."""
    hours = float(cfg.get("lookback_hours", 8))
    age = freshness_age(item)
    hours = max(hours, freshness_limit(item, cfg))
    if age is None:
        return True
    return -float(cfg.get("future_tolerance_minutes", 15))/60 <= age <= hours


def freshness_age(item):
    extra = item.get("extra") or {}
    stamp = extra.get("freshness_at")
    return item_age_hours({"published": stamp}) if stamp else item_age_hours(item)


def freshness_limit(item, cfg):
    return float((item.get("extra") or {}).get("max_age_hours") or cfg.get("max_age_hours", 6))


def too_old_to_send(item, cfg):
    """Delivery gate.

    Separate from the collection gate on purpose: an item can sit in the queue
    behind the hourly budget long enough to go stale after it was collected, and
    nothing downstream used to notice.
    """
    # Discovery and measured interest affect browsing, never the publication deadline.
    limit = min(12, float(cfg.get("max_age_hours", 6)), freshness_limit(item, cfg))
    if (item.get("extra") or {}).get("author_article"):
        limit = min(48, freshness_limit(item, cfg))
    earliest = -float(cfg.get("future_tolerance_minutes", 15)) / 60
    published = item_age_hours(item)
    if published is None or not earliest <= published <= limit:
        return True
    delay = headlines.quota_delay_hours(item)
    if published + delay > limit:
        return True
    if "original_published" in item:
        original = item_age_hours({"published": item["original_published"]})
        if original is None or original < earliest or original + delay > limit:
            return True
    age = freshness_age(item)
    return age is None or not earliest <= age <= limit


def fetch_source(source, etag=None, last_modified=None):
    """Fetch one source. Returns (items, error, validators)."""
    kind = source.get("type")
    if kind == "pricing":
        from .pricing import snapshot
        return [], None, {"prices":snapshot(source)}
    if kind == "x_html":
        from . import x_html
        items, error = x_html.collect(source)
        return items, error, {}
    if kind == "x_user":
        items, error = x_sources.x_user(source, limit=int(source.get("limit", 15)))
        return items, error, {}
    if kind == "x_miner":
        items, error = x_sources.mine_links(limit=int(source.get("limit", 6)))
        return items, error, {}
    if kind == "bsky_user":
        items, error = x_sources.bsky_user(source, limit=int(source.get("limit", 20)))
        return items, error, {}
    items, error, validators = feeds.collect_with_validators(
        source, etag=etag, last_modified=last_modified)
    return items, error, validators


def enrich_model_tips(store, items, source):
    """Read matching publisher cards once per new tip, within the source budget."""
    if source.get("type") != "hn_new" or source.get("group") != "community":
        return
    with http.request_budget(5):
        for item in items:
            if (item.get("summary") or not fresh_launch(item)
                    or not headlines.launch_report(dict(item, source_group="community"))
                    or store.exists(item["uid"]) or store.exists_url(item["url"])):
                continue
            try:
                response = http.fetch(item["url"].rstrip("/") + "/raw/main/README.md", timeout=5, retries=0)
            except (OSError, ValueError):
                continue
            if response.ok:
                text = response.body[:16384].decode("utf-8", errors="replace")
                text = re.sub(r"\A---\s*\n.*?\n---\s*\n", "", text, flags=re.S)
                item["summary"] = "Hugging Face README: " + feeds.strip_html(text)[:1100]


def enrich_article_tip(store, items, source, cfg):
    """Read at most one promising external article per HN New or Google feed poll."""
    google = source["name"].startswith("gnews_")
    if not google and source.get("type") != "hn_new":
        return
    from .publication import article
    tips = []
    for i, row in enumerate(items):
        feature = headlines.feature_report(row)
        if not feature and (google or row.get("summary")):
            continue
        if (too_old_to_send(row, cfg) or not row["url"].startswith("https://")
                or row["url"].startswith("https://news.ycombinator.com/")
                or row["title"].lower().startswith("show hn:") or restricted(row, cfg)
                or store.exists(row["uid"]) or store.exists_url(row["url"])):
            continue
        tips.append((feature, scoring.score_item(row, source, {}, cfg=cfg)[0], i, row))
    if not tips:
        return
    feature, score, _, tip = max(tips)
    if not feature and score < float(cfg.get("llm_fast_floor", 5)):
        return
    url = tip["url"]
    if google and url.startswith("https://news.google.com/"):
        url = http.google_news_url(url, timeout=4)
        if not url or restricted(dict(tip, url=url), cfg):
            return
    stamp, text = article(http.publisher_html(url), url)
    if stamp and text and not too_old_to_send(dict(tip, original_published=stamp), cfg):
        tip["summary"] = feeds.article_context(text, 1200)
        if feature:
            tip["url"] = url
            tip["extra"] = dict(tip.get("extra") or {}, feature_article=True)


def enrich_gallery(store, items, source, cfg):
    if source["name"] != "openai_announcements":
        return
    for item in items:
        if (not item["url"].startswith("https://community.openai.com/")
                or not re.search(r"\bAstra\b", item["title"], re.I)
                or not re.search(r"(?<![\w.-])astra-games\.ycombinator\.com(?=[/\s]|$)", item.get("summary") or "")
                or too_old_to_send(item, cfg) or store.exists(item["uid"]) or store.exists_url(item["url"])):
            continue
        try:
            examples = feeds.astra_examples()
        except (OSError, ValueError, TimeoutError):
            return
        if examples:
            item["summary"] = "Галерея работ YC. Примеры из каталога – " + " / ".join(examples) + "\n" + item["summary"]
            item["extra"] = dict(item.get("extra") or {}, astra_gallery=True)
        return


def collect(store, sources, cfg, verbose=False):
    """Fetch every enabled source and store new items. Returns stats."""
    stats = {"sources": 0, "ok": 0, "failed": 0, "fetched": 0, "new": 0,
             "errors": {}, "skipped_unchanged": 0, "cooldown": 0,
             "old": 0, "seen": 0, "undated": 0}
    x_sources.set_store(store)
    for source in sources:
        if not source.get("enabled", True):
            continue
        name = source["name"]
        stats["sources"] += 1
        state = store.source_state(name) or {}
        if state.get("retry_at") and state["retry_at"] > utc_now():
            stats["cooldown"] += 1
            continue
        started = time.monotonic()
        try:
            with http.request_budget(float(cfg.get("source_time_budget_seconds", 45))):
                items, error, validators = fetch_source(
                    source, etag=state.get("etag"), last_modified=state.get("last_modified"))
                if not error:
                    enrich_model_tips(store, items, source)
                    enrich_article_tip(store, items, source, cfg)
                    enrich_gallery(store, items, source, cfg)
        except Exception as exc:
            items, error, validators = [], "%s: %s" % (type(exc).__name__, exc), {}
        if source.get("type") == "pricing" and not error:
            from .pricing import changes
            try:
                items = changes(store, source, validators["prices"])
            except Exception as exc:
                items, error = [], str(exc)
        if validators.get("not_modified"):
            # The server says nothing changed; stop here instead of re-parsing.
            stats["ok"] += 1
            stats["skipped_unchanged"] += 1
            store.touch_source_ok(name, source.get("group"))
            store.record_source_probe(name, None, 0, 0, time.monotonic()-started)
            if verbose:
                print("  [=] %-21s unchanged (304)" % name)
            time.sleep(float(cfg.get("politeness_delay_seconds", 0.4)))
            continue
        if error:
            stats["failed"] += 1
            stats["errors"][name] = error
            store.touch_source_error(name, error, source.get("group"))
            store.record_source_probe(name, None, 0, 0, time.monotonic()-started, error)
            if verbose:
                print("  [!] %-22s %s" % (name, error))
            continue
        stats["ok"] += 1
        store.touch_source_ok(
            name, source.get("group"),
            etag=validators.get("etag"),
            last_modified=validators.get("last_modified"))
        stats["fetched"] += len(items)
        fresh = 0
        for item in items:
            if (item.get("extra") or {}).get("price_change"):
                stats["new"] += 1
                fresh += 1
                continue
            if restricted(dict(item, source=name, source_group=source.get("group")), cfg):
                continue
            store.observed_item(item, source)
            age = item_age_hours(item)
            if (source.get("editorial_lane") == "practical" and source.get("role") != REFERENCE_ROLE
                    and age is not None and age >= 0 and render.source_link(item.get("url"))):
                # Isolate archival discoveries from URL/UID deduplication and the push queue.
                with store.db:
                    store.db.execute("""
                        INSERT OR IGNORE INTO ideas(curl,source,source_group,title,url,published,discovered,summary,featured)
                        VALUES (?,?,?,?,?,?,?,?,?)""", (canonical_url(item["url"]), name, source.get("group"),
                        item["title"], item["url"], publication_stamp(item), utc_now(), item.get("summary"),
                        scoring.practical_idea(item)))
            if source.get("archive_only"):
                continue
            if not is_fresh_enough(item, cfg):
                stats["old"] += 1
                continue
            if item_age_hours(item) is None:
                stats["undated"] += 1
            item["source"] = name
            item["source_group"] = source.get("group")
            if headlines.feature_report(item):
                item["extra"] = dict(item.get("extra") or {}, feature_report=True)
                if name == "openai_announcements":
                    item["extra"]["feature_article"] = True
            announcement = headlines.official_copy(item, source)
            if announcement:
                item["extra"] = dict(item.get("extra") or {}, announcement=announcement)
            primary = bool(announcement and source.get("role") != REFERENCE_ROLE and confirmed(item, source, cfg))
            if store.exists(item["uid"]) or store.exists_url(item.get("url")):
                if source.get("type") in ("rss", "listing") and (
                        name == "openai_announcements" or source.get("official")
                        or source.get("author_article") or source.get("ai_only") or scoring.model_schedule_report(item) or
                        source.get("editorial_fallback") and render.publisher_excerpt(item)):
                    ensure_verdict_table(store)
                    store.adopt_publisher_copy(item, int(cfg.get("corroboration_window_minutes", 360)),
                                               confirmed=primary)
                if primary:
                    store.confirm(item)
                store.record_sighting(item, name)
                stats["seen"] += 1
                store.backfill_links(item["uid"], (item.get("extra") or {}).get("links"))
                continue
            nid = store.add_item(item)
            if nid:
                stats["new"] += 1
                fresh += 1
                # Group it with the other carriers of the same event straight
                # away: the count of independent carriers is both the duplicate
                # guard and the "this is big" signal.
                try:
                    store.assign_story(
                        nid, item.get("title"), item.get("summary"),
                        name, source.get("group"),
                        author_url=item.get("url") if (item.get("extra") or {}).get("author_article") else None,
                        window_minutes=int(cfg.get("corroboration_window_minutes", 360)))
                except Exception as exc:
                    if verbose:
                        print("  [!] story grouping failed nid=%s: %s" % (nid, exc))
                if source.get("role") == REFERENCE_ROLE:
                    store.mark(nid, "signal")
                elif primary:
                    store.confirm(item)
        store.record_source_probe(name, max((i.get("published") or "" for i in items), default=""),
                                  len(items), fresh, time.monotonic()-started)
        if verbose:
            print("  [ok] %-21s %3d items (%d new)" % (name, len(items), fresh))
        delay = float(cfg.get("politeness_delay_seconds", 0.4))
        if source.get("type") in ("x_user", "x_miner"):
            # The free X mirrors block by IP, and they are shared resources:
            # space the calls out instead of firing them in a burst.
            delay = float(cfg.get("x_politeness_delay_seconds", 5.0))
        time.sleep(delay)
    return stats


# --------------------------------------------------------------------------- #
# stage 2: score + judge
# --------------------------------------------------------------------------- #

def match_activity_count(quote):
    unit = r"(?:agents|subagents|teams|ensembles)"
    return (re.search(r"\b(?:hour|day|week)\b", quote, re.I)
            and re.search(r"\b(?:average|median)\b", quote, re.I)
            and re.search(rf"\b(\d[\d,]*) active {unit} (?:worked|ran|were|processed)\b|"
                          rf"\b(\d[\d,]*) {unit} (?:were|had been) active\b|"
                          rf"\b{unit} (?:were|had been) active\b.{{0,100}}?(\d[\d,]*) of which "
                          r"(?:were|had been) active\b", quote, re.I))


def measured_activity(row, verdict):
    """Only unambiguous counts in the thousands or above qualify for reconsideration."""
    if not render.original_only(verdict) or verdict.get("score") != 6:
        return None
    quotes = render.article_excerpts(row, verdict)
    match = len(quotes) == 1 and match_activity_count(quotes[0])
    if not match:
        return None
    count = next(n for n in match.groups() if n)
    if not re.fullmatch(r"[1-9]\d{3,8}|[1-9]\d{0,2}(?:,\d{3}){1,2}", count):
        return None
    # Ordinal dates such as November 13th are not competing quantities.
    if re.findall(r"\b\d(?:[\d,]*\d)?\b", quotes[0]) != [count]:
        return None
    return int(count.replace(",", ""))


def distinct_activity(row, verdict, matched, recent):
    """Only override a general report when no delivered copy suggests the same activity."""
    count = measured_activity(row, verdict)
    if not count:
        return False
    url = canonical_url(row.get("url"))
    for entry in recent:
        prior, sent = entry["card"]
        copy = render.repeat_copy(prior, sent)
        link = canonical_url(prior.get("url"))
        if not copy or not link or not url or url == link:
            return False
        angles = [text for _, text, _ in render.article_angles(prior, sent)]
        evidence = render.article_excerpts(prior, sent) if entry["article"] else []
        text = " ".join([entry["title"], copy[0], *copy[1], *angles, *evidence]).lower()
        participants = re.search(r"команд|групп|коллектив|ансамбл|агент|team|group|collective|ensemble|agent", text)
        period = re.search(r"\b(?:ежечас|ежеднев|еженедел|почас|hourly|daily|weekly)|"
                           r"\b(?:в|за|на|кажд\w*|per|each|every|any given) "
                           r"(?:(?:один|одну|1|one) )?(?:час|день|сутки|неделю|hour|day|week)\b|"
                           r"/(?:ч|час|день|сутки|неделю|h|hr|hour|day|week)\b", text)
        quantities = re.sub(r"[$€£]\s*[\d.,]+\s*(?:млн|million|m|k)\b", "", text)
        scale = re.search(r"(?:тыс\b|тысяч\w*|thousands?|миллион\w*|millions?|млн|\d\s*[kкmм])"
                          r"\b(?!\s+(?:токен|параметр|token|parameter))", quantities)
        activity = re.search(r"\b(?:активн|activ)", text)
        if entry is matched and (period or scale or activity
                                 or re.search(r"\d|\b(?:час|hour|день|сутки|недел|day|week)", text)):
            return False
        if (participants and (period or scale or activity)) or (scale and (period or activity)):
            return False
        if not (participants or period or activity):
            continue
        for number in re.findall(r"\d{1,3}(?:[\s,.]\d{3})+\b|\d{4,}", text):
            value = re.sub(r"\D", "", number)
            if len(value) > 9 or abs(int(value) - count) <= count * .2:
                return False
    return True


def measured_lead(row, verdict):
    """Select one intact observation for translation, preserving the editor's skip and score."""
    noise = re.compile(r"funding|raises? \$|valuation|investment|vulnerabilit|cve-|scanner|benchmark|"
                       r"forecast|simulat|hypothetical|predict|\bexpect|\b(?:will|would|could|might|may)\b|"
                       r"next (?:year|month|week)", re.I)
    if (verdict.get("score") != 6 or not (row.get("extra") or {}).get("author_article")
            or noise.search(row["title"])):
        return verdict
    duration = r"\d+(?:[-–]\d+)? (?:days?|weeks?|months?)\b"
    for quote in re.split(r"(?<=[.!?])\s+", " ".join((row.get("summary") or "").split())):
        if (not 40 <= len(quote) <= 300 or not quote.endswith(".")
                or noise.search(quote) or re.search(r"https?://", quote, re.I)):
            continue
        usage = match_activity_count(quote)
        plans = re.search(rf"\bour first (?:roadmap|plan|project) took {duration}.{{0,50}}"
                          rf"\bthe (?:next|second|one after)(?: (?:roadmap|plan|project))? took {duration}",
                          quote, re.I)
        if usage or plans:
            return dict(verdict, review_only=True, excerpts=[quote], angles=[], title_ru="", summary_ru="")
    return verdict


def aggregator_over_share(store, cfg):
    share = cfg.get("aggregator_editor_share")
    if share is None:
        return False
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat(timespec="seconds")
    total, aggregated = store.db.execute("""
        SELECT count(*), coalesce(sum(i.source_group='aggregator'),0)
          FROM verdicts v JOIN items i ON i.nid=v.nid WHERE v.ts>=?""", (cutoff,)).fetchone()
    return aggregated > total * float(share)


def rerank_pending(store, sources, cfg, llm=None, verbose=False, fast=False):
    """Score every pending item; send the shortlist to the LLM when enabled.

    `fast=True` is the 90-second lane. It judges far less: that cadence runs
    ~40x an hour, and at the full per-cycle allowance a backlog of unjudged
    items would be re-offered to the model on every pass until it cleared -
    turning a cheap poll into a steady spend.
    """
    ensure_verdict_table(store)
    index = source_index(sources)
    references = reference_channels(sources)
    weights = store.weights() if cfg.get("learning", True) else {}
    # Ordered by discovery, not by score: an unscored row carries score 0 and
    # would otherwise sit at the bottom of a score-ordered page forever.
    pending = fresh_candidates(store, int(cfg.get("pending_scan_limit", 300)))
    if fast:
        max_llm = int(cfg.get("llm_fast_max_per_cycle", 4))
        llm_floor = float(cfg.get("llm_fast_floor", 6.0))
    else:
        max_llm = int(cfg.get("llm_max_per_cycle", 15))
        llm_floor = float(cfg.get("llm_min_heuristic", 4.0))
    max_failures = int(cfg.get("llm_item_max_failures", 2))
    llm_used = 0
    judged = 0
    llm_errors = 0
    started = time.monotonic()
    cycle_budget = float(cfg.get("llm_cycle_budget_seconds", 35))
    judge_budget = cycle_budget-min(10, cycle_budget/3)

    from .preferences import rules, priority
    user_rules = rules(store)
    scored = []
    for row in pending:
        if too_old_to_send(row, cfg):
            store.mark(row["nid"], "stale")
            continue
        if (row.get("extra") or {}).get("price_change"):
            store.set_score(row["nid"], 9)
            continue
        if restricted(row, cfg) or row["source"] in references:
            # Collected before the source became a reference channel.
            store.mark(row["nid"], "signal")
            continue
        if scoring.promotion(row):
            store.mark(row["nid"], "rejected")
            continue
        source_cfg = index.get(row["source"], {"weight": 1.0})
        value, reasons, keywords = scoring.score_item(row, source_cfg, weights, cfg=cfg)
        mode = priority(user_rules, row)
        value += {"less": -3, "more": 2, "urgent": 3}.get(mode, 0)
        store.set_score(row["nid"], value)
        row["score"] = value
        row["_reasons"] = reasons
        row["_keywords"] = keywords
        scored.append(row)
    scored.sort(key=lambda r: r["score"], reverse=True)
    failures = judge_failures(store)
    # Some cycles can afford only one judgement. Rotate the first slot across
    # subjects, practical work and the overall ranking after successful calls.
    live = bool(cfg.get("ordinary_interval_seconds"))
    ready_stories = {}
    last_send_id = store.last_send_id()
    exhausted = {r["nid"] for r in store.db.execute(
        "SELECT nid FROM repeat_failures WHERE last_send_id=? AND failures>=?", (last_send_id, max_failures))}
    recent = recent_sent(store, cfg) if live else []
    def evidence(row):
        return (priority_report(row, cfg, user_rules), bool(index.get(row["source"], {}).get("official")),
                bool(row.get("summary")))
    def remember_ready(row, verdict):
        story = row.get("story_id")
        if (not live or not story or not verdict or verdict.get("verdict") != "send"
                or row["nid"] in exhausted or matches_recent(row, verdict, recent)
                or digest_only(row, priority(user_rules, row))
                or not render.article_copy(row, verdict) or not render.source_link(row.get("url"))
                or effective_score(row, store, cfg, verdict=verdict) < float(cfg.get("min_score", 7))):
            return
        repeat = repeat_state(store, row["nid"], last_send_id)
        if repeat and repeat[0] == "repeat":
            return
        strength = evidence(row)
        ready_stories[story] = max(ready_stories.get(story, strength), strength)
    eligible = []
    for row in scored:
        verdict = get_verdict(store, row["nid"])
        row["_translate"] = render.pending_translation(verdict) and not needs_judgement(verdict, llm)
        if needs_judgement(verdict, llm) or row["_translate"]:
            if failures.get(row["nid"], 0) < max_failures:
                eligible.append(row)
        else:
            remember_ready(row, verdict)
    over_share = aggregator_over_share(store, cfg)
    def yields(row):
        return over_share and row.get("source_group") == "aggregator"
    if live:
        # Keep every report as evidence, but offer one carrier per story per pass.
        representatives = {}
        for row in eligible:
            story = row.get("story_id") or row["uid"]
            if row.get("story_id") and store.story_stats(story)["sent_nid"]:
                continue
            if story in ready_stories and ready_stories[story] >= evidence(row):
                continue
            strength = (confirmed(row, index.get(row["source"], {}), cfg), priority_report(row, cfg, user_rules),
                        not yields(row), evidence(row), row["score"])
            if story not in representatives or strength > representatives[story][0]:
                representatives[story] = (strength, row)
        eligible = sorted((row for _, row in representatives.values()), key=lambda r: r["score"], reverse=True)
    floor = float(cfg.get("practical_min_heuristic", 2.5))
    practical = [r for r in eligible if r["score"] >= floor and
                 index.get(r["source"], {}).get("editorial_lane") == "practical"]
    events = [r for r in eligible if r["score"] >= floor and scoring.event_topic(r)
              and priority(user_rules, r) != "less"]
    general = [r for r in eligible if r["_translate"] or r["score"] >= llm_floor]
    # Preserve lane rotation and score floors. These are assessment preferences only.
    practical.sort(key=lambda r: priority(user_rules, r) not in ("less", "digest")
                   and scoring.developer_guide(r), reverse=True)
    general.sort(key=lambda r: priority(user_rules, r) not in ("less", "digest")
                 and scoring.specialized_launch(r), reverse=True)
    general.sort(key=lambda r: scoring.market_roundup(r) and priority(user_rules, r) not in ("more", "urgent"))
    # Past its share an aggregator waits behind every lane, but may still use an idle editor.
    deferred = [r for r in general if yields(r)]
    events, practical, general = ([r for r in lane if not yields(r)] for lane in (events, practical, general))
    # Different URLs may cover one story; spend protected slots on distinct events.
    event_slots = []
    stories = set()
    for row in events:
        story = row.get("story_id") or row["uid"]
        if story not in stories:
            event_slots.append(row)
            stories.add(story)
    lanes = [event_slots[:int(cfg.get("event_llm_slots", 2))],
             practical[:int(cfg.get("practical_llm_slots", 3))], general]
    # A concrete case can compete with high keyword counts even in an
    # ordinary media feed. Rotate one place inside the existing allowance.
    pitches = [r for r in eligible if r["score"] >= floor - 2 and not yields(r)
               and priority(user_rules, r) not in ("less", "digest") and scoring.story_pitch(r)]
    if pitches and cfg.get("practical_llm_slots", 3):
        lanes.insert(0, pitches[:1])
    turn = int(store.kv_get("editor_shortlist_turn", "0")) % len(lanes)
    ordered = []

    def feature_fallback(row, decision=None):
        if cfg.get("official_fallback") and priority_report(row, cfg, user_rules):
            notice = headlines.feature_notice(row)
            if not notice and (decision is None or float(decision.get("score") or 0) >= float(cfg.get("reject_below", 5))):
                notice = headlines.reset_notice(row, index.get(row["source"], {}))
            if notice:
                return dict(notice, profile_tag=getattr(llm, "profile_tag", None))
        return None

    def priority_evidence(row):
        return (row["source"] == "openai_announcements", bool((row.get("extra") or {}).get("feature_article")),
                bool(headlines.quota_change(row)))

    for row in sorted(eligible, key=priority_evidence, reverse=True):
        if (not (row.get("extra") or {}).get("announcement")
                and priority_report(row, cfg, user_rules)
                and not story_view(store, row.get("story_id"), references)["sent_nid"]):
            row["_schedule_priority"] = True
            ordered.append(row)
            break
    for row in eligible:
        if (confirmed(row, index.get(row["source"], {}), cfg)
                and priority(user_rules, row) not in ("less", "digest")
                and not story_view(store, row.get("story_id"), references)["sent_nid"]):
            row["_schedule_priority"] = fresh_launch(row)
            ordered.append(row)
    ordered.sort(key=lambda row: (row["_schedule_priority"], bool((row.get("extra") or {}).get("announcement"))),
                 reverse=True)
    priority_waiting = bool(ordered)
    ids = {row["nid"] for row in ordered}
    # One direct essay can take a normal assessment slot after protected news.
    for row in eligible:
        if ((row.get("extra") or {}).get("author_article") and row["nid"] not in ids
                and row["score"] >= floor and priority(user_rules, row) not in ("less", "digest")):
            ordered.append(row)
            ids.add(row["nid"])
            break
    while any(lanes):
        for lane in lanes[turn:] + lanes[:turn]:
            while lane and lane[0]["nid"] in ids:
                lane.pop(0)
            if lane:
                row = lane.pop(0)
                ordered.append(row)
                ids.add(row["nid"])
    ordered.extend(row for row in deferred if row["nid"] not in ids)

    if llm is not None and llm.enabled:
        failures = judge_failures(store)
        api_errors_in_a_row = 0
        # Repeat decisions also use the paced allowance. A ready candidate
        # must get a chance to clear delivery before a backlog spends it.
        repeat_calls = 0
        if (cfg.get("editor_pacing_burst") and int(cfg.get("llm_repeat_checks_per_cycle", 6)) > 0
                and recent_sent(store, cfg)):
            repeat_calls = check_repeats(store, sources, cfg, llm, limit=1, priority_only=priority_waiting)
        for row in ordered:
            previous = ready_stories.get(row.get("story_id"))
            if previous is not None and previous >= evidence(row):
                continue
            if llm_used >= max_llm:
                break
            verdict = get_verdict(store, row["nid"])
            if needs_judgement(verdict, llm) or render.pending_translation(verdict):
                if failures.get(row["nid"], 0) >= max_failures:
                    # This item keeps breaking the judge; it must not keep the
                    # items below it from being judged on every cycle.
                    continue
                try:
                    remaining = judge_budget-(time.monotonic()-started)
                    if remaining <= 0:
                        break
                    if needs_judgement(verdict, llm):
                        llm_used += 1  # Attempts, including failures, consume the allowance.
                        with http.request_budget(remaining):
                            verdict = llm.judge(row, group=row.get("source_group"))
                        if verdict and (verdict.get("verdict") == "skip"
                                        or float(verdict.get("score") or 0) < float(cfg.get("min_score", 7))
                                        or not render.article_copy(row, verdict)):
                            verdict = feature_fallback(row, verdict) or verdict
                        if (verdict and verdict.get("verdict") == "skip"
                                and index.get(row["source"], {}).get("author_article")):
                            verdict = measured_lead(row, verdict)
                        if render.pending_translation(verdict):
                            # Start translation with its own attempt allowance. On
                            # retries reuse the stored evidence and failure count.
                            store.db.execute("DELETE FROM judge_failures WHERE nid=?", (row["nid"],))
                            set_verdict(store, row["nid"], verdict)
                    if render.pending_translation(verdict):
                        remaining = judge_budget-(time.monotonic()-started)
                        if llm_used >= max_llm or remaining <= 0:
                            break
                        llm_used += 1
                        with http.request_budget(remaining):
                            verdict = llm.translate_lead(row, verdict)
                except Exception as exc:
                    notice = feature_fallback(row)
                    if notice:
                        set_verdict(store, row["nid"], notice)
                    if str(exc) == "editor budget exhausted":
                        # Only announcements already offered in this batch may use
                        # a template. A later launch can still use the reserve.
                        store.kv_set("limited_announcements", json.dumps([
                            candidate["nid"] for candidate in ordered
                            if (candidate.get("extra") or {}).get("announcement")]))
                        store.kv_set("editor_limited_at", utc_now())
                        llm_used -= 1
                        break
                    llm_errors += 1
                    if not is_item_fault(exc):
                        store.kv_set("editor_unavailable_at", utc_now())
                    if verbose:
                        print("  [!] llm failed for nid=%s: %s" % (row["nid"], exc))
                    if is_item_fault(exc):
                        note_judge_failure(store, row["nid"], exc)
                        continue
                    api_errors_in_a_row += 1
                    if api_errors_in_a_row >= 3:
                        if verbose:
                            print("  [!] llm failing repeatedly, skipping the rest")
                        break
                    continue
                api_errors_in_a_row = 0
                if verdict is not None:
                    if store.kv_get("editor_unavailable_at"):
                        store.kv_set("editor_unavailable_at", "")
                    if store.kv_get("editor_limited_at"):
                        store.kv_set("editor_limited_at", "")
                        store.kv_set("limited_announcements", "[]")
                    set_verdict(store, row["nid"], verdict)
                    remember_ready(row, verdict)
                    turn = (turn + 1) % len(lanes)
                    store.kv_set("editor_shortlist_turn", str(turn))
            if verdict:
                judged += 1
            if row.get("_schedule_priority") and verdict and verdict.get("verdict") == "send":
                break  # Leave time and a reserved request for the repeat check.
            time.sleep(float(cfg.get("llm_delay_seconds", 0.3)))
        remaining = float(cfg.get("llm_cycle_budget_seconds", 35))-(time.monotonic()-started)
        repeat_cfg = dict(cfg, llm_cycle_budget_seconds=max(0, remaining))
        repeat_limit = max(0, int(cfg.get("llm_repeat_checks_per_cycle", 6)) - repeat_calls)
        repeat_calls += check_repeats(store, sources, repeat_cfg, llm, limit=repeat_limit)
    else:
        repeat_calls = 0
        if verbose:
            print("  (LLM disabled: no DEEPSEEK_API_KEY -> heuristic only)")

    return {"scanned": len(scored), "judged": judged, "llm_calls": llm_used,
            "llm_errors": llm_errors, "repeat_checks": repeat_calls}


def base_score(row, store, cfg, verdict=None):
    """Ranking value before corroboration: the model's verdict, else heuristic."""
    if verdict is None:
        verdict = get_verdict(store, row["nid"])
    if verdict and verdict.get("score") is not None:
        value = float(verdict["score"])
    else:
        value = float(row.get("score") or 0)
    # An item with no date cannot be shown to be fresh, so it must not be able
    # to outrank things that can.
    if freshness_age(row) is None:
        value = min(value, float(cfg.get("undated_score_cap", 5.0)))
    return value


def effective_score(row, store, cfg, stats=None, verdict=None, references=None):
    """Final ranking value: editorial fit plus confirmation.

    Two confirmations, paid separately. Independent groups of sources carrying
    the same event is the honest measure of "everyone is talking about it"; a
    reference channel carrying it is the measure of "it is on format".
    """
    value = base_score(row, store, cfg, verdict=verdict)
    if verdict:
        from .preferences import rules, priority
        mode = priority(rules(store), row)
        if render.original_only(verdict):
            if mode == "less":
                return 0
            value += 1
        value += {"less":-3, "more":1, "urgent":2}.get(mode, 0)
        if cfg.get("learning"):
            learned = store.weights().get("rubric", {}).get(verdict.get("rubric"), (0, 0))[0]
            value += max(-1, min(1, learned))
    if stats is None:
        stats = story_view(store, row.get("story_id"), references)
    if stats.get("groups", 0) >= int(cfg.get("corroboration_min_groups", 2)):
        value += float(cfg.get("corroboration_bonus", 0.5))
    if cfg.get("digest_mode") and stats.get("sources", 0) >= 2 and store.accelerating(row.get("story_id")):
        value += 1
    if stats.get("reference"):
        value += float(cfg.get("reference_bonus", 1.0))
    return value


# --------------------------------------------------------------------------- #
# stage 3: budgeted selection
# --------------------------------------------------------------------------- #

def _sends_last_hour(store):
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds")
    return store.sends_since(cutoff)


def _seconds_since_last(store):
    last = store.last_send_at()
    if not last:
        return 10 ** 6
    try:
        stamp = datetime.fromisoformat(last)
    except ValueError:
        return 10 ** 6
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - stamp).total_seconds()


def _sends_last_day(store, kind=None):
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat(timespec="seconds")
    rows = store.sends_since(cutoff)
    if kind:
        rows = [r for r in rows if r.get("kind") == kind]
    return len(rows)


def _seconds_since_kind(store, kind):
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=6)).isoformat(timespec="seconds")
    stamps = [r["ts"] for r in store.sends_since(cutoff) if r.get("kind") == kind]
    if not stamps:
        return 10 ** 6
    try:
        stamp = datetime.fromisoformat(max(stamps))
    except ValueError:
        return 10 ** 6
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - stamp).total_seconds()


def is_breaking_now(value, base_value, row, cfg, weights, stats, age, verdict):
    """Does this deserve to interrupt the budget right now?

    With the editor on, only its verdict opens this lane: the story of the day
    on its own score, or a slightly lower one that independent carriers or a
    reference channel already confirm. The score is taken before the bonuses,
    or a well-covered story would come in through both doors at once.

    Without a verdict (heuristic-only mode) the corroboration route alone
    remains. Stale and undated items are never breaking, whatever they score.
    """
    if age is None or age > float(cfg.get("max_age_hours", 6)):
        return False
    if (row.get("extra") or {}).get("freshness_basis") in ("discovery", "interest_growth"):
        return False
    many_groups = stats.get("groups", 0) >= int(cfg.get("breaking_min_groups", 3))
    if not verdict or verdict.get("score") is None:
        return many_groups and value >= float(cfg.get("min_score", 3.0))
    if base_value >= float(cfg.get("breaking_score", 9.0)):
        return True
    confirmed = many_groups or bool(stats.get("reference"))
    return confirmed and base_value >= float(cfg.get("breaking_corroborated_score", 8.0))


def select_due(store, sources, cfg, force=False, dry=False, llm=None, digest=False, ordinary=True, automatic=False, evening=False):
    """Pick the items to deliver right now under the anti-spam budget.

    Makes no network calls: it runs in the Telegram thread. With dry=True
    nothing is marked; the same freshness, budget and stored repeat gates apply.
    """
    ensure_verdict_table(store)
    weights = store.weights() if cfg.get("learning", True) else {}
    references = reference_channels(sources)
    editor_on = llm is not None and getattr(llm, "enabled", False)
    index = source_index(sources)
    require_verdict = editor_on and cfg.get("require_verdict", True)
    last_error = item_age_hours({"published": store.kv_get("editor_unavailable_at")})
    degraded = last_error is not None and last_error < 1
    last_limit = item_age_hours({"published": store.kv_get("editor_limited_at")})
    limited = last_limit is not None and last_limit < 1
    limited_announcements = set(json.loads(store.kv_get("limited_announcements", "[]"))) if limited else set()
    min_score = float(cfg.get("min_score", 7.0))
    reject_below = float(cfg.get("reject_below", 5.0))
    max_per_hour = int(cfg.get("max_per_hour", 1))
    max_per_day = int(cfg.get("max_per_day", 10))
    max_breaking = int(cfg.get("breaking_max_per_hour", 2))
    max_breaking_day = int(cfg.get("breaking_max_per_day", 3))
    min_gap = float(cfg.get("min_gap_minutes", 40)) * 60.0
    breaking_gap = float(cfg.get("breaking_min_gap_minutes", 10)) * 60.0

    hour_sends = _sends_last_hour(store)
    normal_used = len([s for s in hour_sends if s.get("kind") == "news"])
    breaking_used = len([s for s in hour_sends if s.get("kind") == "breaking"])

    normal_budget = max(0, max_per_hour - normal_used)
    if _sends_last_day(store, "news") >= max_per_day:
        normal_budget = 0
    breaking_budget = max(0, max_breaking - breaking_used)
    if _sends_last_day(store, "breaking") >= max_breaking_day:
        breaking_budget = 0

    live = bool(cfg.get("ordinary_interval_seconds"))
    if live:
        remaining = max(0, max_per_day - _sends_last_day(store, "news") - _sends_last_day(store, "digest"))
        if digest:
            normal_budget = (min(4, int(cfg.get("evening_items", 0))) if evening else
                             min(remaining, int(cfg.get("digest_items", 5))))
        else:
            ordinary_hour = sum(row.get("kind") in ("news", "digest") for row in hour_sends)
            normal_budget = min(remaining, int(ordinary), max(0, max_per_hour - ordinary_hour))
        if digest:
            breaking_budget = 0
    elif cfg.get("digest_mode"):
        normal_budget = int(cfg.get("digest_items", 5)) if digest else 0
        if digest:
            normal_budget = min(normal_budget, max(0, max_per_day - _sends_last_day(store, "digest")))
            breaking_budget = 0

    # Both gaps are carried through the loop and reset on every pick, so a batch
    # cannot fire several messages back to back the way it used to.
    gap = (min(_seconds_since_kind(store, "news"), _seconds_since_kind(store, "digest"))
           if live else _seconds_since_last(store))
    gap_breaking = _seconds_since_kind(store, "breaking")
    recent = recent_sent(store, cfg)
    last_id = store.last_send_id()

    pending = delivery_candidates(store, cfg)
    reasons = {"normal_budget": normal_budget, "breaking_budget": breaking_budget,
               "waiting_editor": 0, "below_threshold": 0, "waiting_repeat": 0,
               "candidates": 0, "gap_minutes": round(gap/60, 1)}
    from .preferences import rules, priority
    user_rules = rules(store)
    candidates = []
    idea_slot = automatic and live and not digest and cfg.get("ideas_per_day") and store.delivery_slot_available("idea", cfg)
    for row in pending:
        if restricted(row, cfg) or row["source"] in references:
            # Collected before the source became a reference channel.
            if not dry:
                store.mark(row["nid"], "signal")
            continue
        if scoring.promotion(row) or not render.source_link(row.get("url")):
            if not dry:
                store.mark(row["nid"], "rejected")
            continue
        verdict = get_verdict(store, row["nid"])
        if too_old_to_send(row, cfg):
            if not dry:
                store.mark(row["nid"], "stale")
            continue
        if render.pending_translation(verdict):
            reasons["waiting_editor"] += 1
            continue
        # A reopened author signal stays on hold across restarts, including
        # offline digests. Only a decision for this feed can release it.
        if verdict and verdict.get("review_only") and not repeat_state(store, row["nid"], last_id):
            reasons["waiting_repeat"] += 1
            continue
        unseen = needs_judgement(verdict, llm) if editor_on else not verdict
        if verdict and not unseen and verdict.get("verdict") == "skip":
            # Clear misses leave the queue; near misses stay, because a reference
            # channel or several outlets picking the story up can still lift them.
            if float(verdict.get("score") or 0) < reject_below or not editor_on:
                if not dry:
                    store.mark(row["nid"], "rejected")
                continue
        source_cfg = index.get(row["source"], {})
        trusted = bool(source_cfg.get("official")) and not restricted(row, cfg)
        template = trusted and (row.get("extra") or {}).get("price_change")
        publisher_digest = (digest and (degraded or limited) and cfg.get("official_fallback") and not verdict
                            and source_cfg.get("type") == "rss" and source_cfg.get("editorial_fallback")
                            and scoring.event_topic(row) and render.publisher_excerpt(row)
                            and row.get("score", 0) >= float(cfg.get("practical_min_heuristic", 2.5))
                            and freshness_age(row) is not None and priority(user_rules, row) != "less")
        mode = priority(user_rules, row)
        announcement = confirmed(row, source_cfg, cfg) and mode != "less"
        if (row.get("extra") or {}).get("announcement") and not verdict and (
                not announcement or not cfg.get("official_fallback")):
            continue
        fallback = publisher_digest or trusted and (template or (
            cfg.get("official_fallback") and (degraded or (announcement and row["nid"] in limited_announcements)) and not verdict
            and (announcement or row.get("score", 0) >= min_score)))
        notice = bool(verdict and verdict.get("feature_notice") and not unseen)
        if (announcement or notice) and recent:
            # Even without an editor, unresolved requests must wait. A denied
            # initial reservation is the only failure that made no request.
            failure = store.db.execute(
                "SELECT last_send_id, failures, last_error FROM repeat_failures WHERE nid=?",
                (row["nid"],)).fetchone()
            if failure and (failure["failures"] or failure["last_error"] != "editor budget exhausted"):
                reasons["waiting_repeat"] += 1
                continue
            if (notice or cfg.get("official_fallback")) and not unseen and verdict.get("verdict") == "send":
                fallback = bool(failure and failure["last_send_id"] == last_id)
        if require_verdict and unseen and not fallback:
            # The editor has not seen it yet, or saw it under an older profile:
            # it waits for the judge instead of slipping through on heuristics.
            reasons["waiting_editor"] += 1
            continue
        stats = story_view(store, row.get("story_id"), references)
        # Someone already told this story; a second carrier is a repeat.
        if stats["sent_nid"] and stats["sent_nid"] != row["nid"]:
            if not dry:
                store.mark(row["nid"], "duplicate")
            continue
        base = base_score(row, store, cfg, verdict=verdict)
        value = effective_score(row, store, cfg, stats=stats, verdict=verdict)
        if template or publisher_digest or (announcement and not verdict and cfg.get("official_fallback")):
            value = max(value, min_score)
        post = idea_slot and not unseen and post_candidate(row, verdict, cfg, mode)
        # A low news score approved for post potential alone must never
        # borrow an ordinary or urgent slot, even after preference bonuses.
        post_only = (verdict and "post_score" in verdict and verdict.get("verdict") == "send"
                     and base < min_score)
        if (value < min_score or post_only) and not post:
            reasons["below_threshold"] += 1
            continue
        if not template and matches_recent(row, verdict, recent):
            if not dry:
                store.mark(row["nid"], "duplicate")
            continue
        if recent and not template:
            state = repeat_state(store, row["nid"], last_id)
            if state is None and editor_on and not fallback:
                # The collection thread has not asked the editor since the last
                # delivery; the item waits for the next cycle.
                reasons["waiting_repeat"] += 1
                continue
            if state and state[0] == "repeat":
                if not dry:
                    store.mark(row["nid"], "duplicate")
                continue
        age = item_age_hours(row)
        breaking = is_breaking_now(value, base, row, cfg, weights, stats, age, verdict)
        if verdict and not unseen and verdict.get("verdict") == "send" and priority_report(row, cfg, user_rules):
            breaking = True
        if (template or announcement or mode == "urgent") and age is not None and age <= float(cfg.get("max_age_hours", 6)):
            breaking = True
        only_digest = digest_only(row, mode) or publisher_digest
        if mode in ("less", "normal") or only_digest or age > 12 or render.original_only(verdict):
            breaking = False
        if post_only or value < min_score:
            breaking = False
        if idea_slot:
            practical = source_cfg.get("editorial_lane") == "practical" or (verdict or {}).get("rubric") == "tool"
            row["_idea"] = bool(not breaking and (post or (
                verdict and verdict.get("verdict") == "send" and mode not in ("less", "normal")
                and practical and scoring.practical_idea(row))))
        if evening and (mode == "less" or breaking or (verdict and verdict.get("verdict") != "send")):
            continue
        if live and not digest and only_digest:
            continue
        if not render.article_copy(row, verdict):
            reasons["waiting_copy"] = reasons.get("waiting_copy", 0) + 1
            continue
        row["_confirmed"] = announcement
        row["_launch"] = announcement and fresh_launch(row)
        candidates.append((value, breaking, row, verdict))
    if not dry:
        store.record_ready(row for _, _, row, _ in candidates)
    candidates.sort(key=lambda entry: (entry[2]["_launch"], entry[2]["_confirmed"], entry[0], entry[2].get("discovered") or ""),
                    reverse=True)
    if idea_slot:
        candidates.sort(key=lambda entry: entry[2]["_idea"], reverse=True)
    if live and not digest and breaking_budget and gap_breaking >= breaking_gap:
        candidates.sort(key=lambda entry: entry[1], reverse=True)
    # One of several digest places can surface a significant adjacent topic.
    # All normal trust, score, freshness and repeat gates have already run.
    if digest and normal_budget > 1:
        event_index = next((i for i, (_, _, row, _) in enumerate(candidates)
                            if scoring.event_topic(row) and priority(user_rules, row) != "less"), None)
        if event_index is not None and event_index >= normal_budget:
            candidates.insert(normal_budget - 1, candidates.pop(event_index))
    reasons["candidates"] = len(candidates)

    chosen = []
    chosen_titles = []
    chosen_entries = []
    chosen_stories = set()
    for value, breaking, row, verdict in candidates:
        story_id = row.get("story_id")
        if story_id and story_id in chosen_stories:
            continue
        # Belt and braces: clustering handles the cross-language case, this
        # catches near-identical headlines that never shared a proper name. Not
        # marked: the item it repeats is only chosen, not delivered yet.
        similar = not headlines.identity(row) and similar_to_any(row.get("title") or "", chosen_titles)
        if not (row.get("extra") or {}).get("price_change") and (
                similar or matches_recent(row, verdict, chosen_entries)):
            continue
        if breaking and breaking_budget > 0:
            if gap_breaking < breaking_gap and not force:
                continue
            lane = "breaking"
        elif row.get("_idea"):
            lane = "idea"
        elif normal_budget > 0:
            # A breaking story that finds its lane spent still competes for an
            # ordinary slot instead of being dropped on the floor.
            if gap < min_gap and not (force or digest):
                continue
            lane = "news"
        else:
            continue
        chosen.append((value, lane == "breaking", row))
        if live and not digest:
            break
        chosen_titles.append(row.get("title") or "")
        chosen_entries.append(recent_entry(row, verdict))
        if story_id:
            chosen_stories.add(story_id)
        if lane == "breaking":
            breaking_budget -= 1
            gap_breaking = 0.0
        else:
            normal_budget -= 1
        gap = 0.0
    if not dry:
        reasons["chosen"] = len(chosen)
        status = json.dumps(reasons, ensure_ascii=False, sort_keys=True)
        if store.kv_get("selection_status") != status:
            store.kv_set("selection_status", status)
    return chosen


# --------------------------------------------------------------------------- #
# stage 4: deliver
# --------------------------------------------------------------------------- #

def resolve_article_link(store, row, verbose=False):
    from .http import google_news_url
    url = row.get("url") or ""
    # Aggregator feeds hand out redirect blobs; resolve once at send time so
    # the reader gets the publisher's real article link — in the card text,
    # where it can be copied, and on the button.
    if url.startswith("https://news.google.com/"):
        resolved = google_news_url(url, timeout=4)
        if resolved and "news.google.com" not in resolved:
            store.set_url(row["nid"], resolved)
            row = dict(row)
            row["url"] = resolved
        elif verbose:
            print("  [!] google link not resolved nid=%s" % row["nid"])
    return row


def names_past_year(row):
    """Old articles return to Hacker News with the year in the title or address."""
    title = re.findall(r"[(\[]((?:19|20)\d\d)[)\]]", row["title"])
    parts = urlsplit(row["url"])
    address = re.findall(r"(?<!\d)((?:19|20)\d\d)(?:(?:0[1-9]|1[0-2])(?:[0-2]\d|3[01]))?(?!\d)",
                         parts.path + "?" + parts.query)
    # A current address may also mention an earlier year, so its latest one counts.
    return any(int(max(years)) < datetime.now(timezone.utc).year for years in (title, address) if years)


def feed_time(row, html, cfg):
    """Accept the feed's timestamp when the publisher page gives no exact time.

    A calendar date on the page decides by itself. It may run one day ahead of
    the UTC feed because of the publisher's time zone. With no date at all, only
    listed newsrooms and widely discussed Hacker News links are believed.
    """
    from .publication import calendar_date
    published = row.get("published")
    if not published:
        return None
    try:
        day = calendar_date(html, row["url"])
    except ValueError:
        return None
    if day:
        ahead = (day - datetime.fromisoformat(published).date()).days
        return published if ahead in (0, 1) else None
    if names_past_year(row):
        return None
    host = (urlsplit(row["url"]).hostname or "").removeprefix("www.")
    if host in cfg.get("trusted_publishers", ()):
        return published
    points = (row.get("extra") or {}).get("points") or 0
    prominent = cfg.get("hn_prominent_points")
    if row["source"].startswith("hn_") and prominent and points >= prominent:
        return published
    return None


def prepare_delivery(store, row, verbose=False, *, cfg):
    from .publication import original_date
    row = resolve_article_link(store, row, verbose)
    source = row["source"]
    external_hn = (source.startswith("hn_") and source != "hn_show"
                   and not row["title"].lower().startswith("show hn:")
                   and not row["url"].startswith("https://news.ycombinator.com/item?"))
    if source.startswith("gnews_") or external_hn:
        html = http.publisher_html(row["url"])
        stamp = original_date(html, row["url"]) or feed_time(row, html, cfg)
        row = dict(row, original_published=stamp)
    return row


def deliver(tg, store, chat_id, chosen, cfg, verbose=False, sources=None):
    sent = 0
    for value, breaking, row in chosen:
        verdict = get_verdict(store, row["nid"])
        row = prepare_delivery(store, row, verbose, cfg=cfg)
        text = render.item_card(row, verdict=verdict, breaking=breaking)
        if not text or too_old_to_send(row, cfg) or (breaking and item_age_hours(row) > 12):
            continue
        keyboard = render.feedback_keyboard(row["nid"], item=row, verdict=verdict)
        try:
            tg.send_message(chat_id, text, keyboard=keyboard,
                            silent=render.original_only(verdict) or (not breaking and not cfg.get("ordinary_sound")))
        except Exception as exc:
            store.kv_set("delivery_error", "nid=%s: %s" % (row["nid"], str(exc)[:250]))
            if verbose:
                print("  [!] send failed nid=%s: %s" % (row["nid"], exc))
            continue
        store.mark(row["nid"], "sent", sent=True,
                   kind="breaking" if breaking else "news")
        store.kv_set("delivery_error", "")
        sent += 1
        if verbose:
            print("  [->] %s  (%.2f)" % ((row.get("title") or "")[:70], value))
        time.sleep(float(cfg.get("send_delay_seconds", 0.7)))
    return sent


def bootstrap(store, tg, chat_id, sources, stats, cfg, verbose=False, llm=None):
    """First ever run: send a short starter selection, drop the rest.

    Without this the operator presses Start and then waits for the next fetch
    before seeing anything, which reads as "the bot is broken". A handful of the
    best current items is the honest demo; everything else is dropped so the
    backlog never arrives as a flood.
    """
    if store.kv_get("bootstrap_done"):
        return False
    limit = int(cfg.get("bootstrap_items", 3))
    try:
        chosen = [] if cfg.get("ordinary_interval_seconds") else select_due(store, sources, cfg, force=True, llm=llm)[:limit]
    except Exception:
        chosen = []
    store.mark_all_pending_dropped("bootstrap")
    store.kv_set("bootstrap_done", utc_now())
    channels = ", ".join("@%s" % c for c in sorted(set(reference_channels(sources).values())))
    text = (
        "<b>Бот подключён</b>\n\n"
        "источников: %d (активных: %d)\n"
        "за первый проход собрано записей: %d\n"
        "старое не отправляю — жду только новое.\n\n"
        "Дальше пришлю до %s новостей в день и до %s срочных — только то, что по формату "
        "подошло бы %s. Оценивай кнопками 👍 / 👎 — я подстраиваю отбор под тебя." % (
            stats.get("sources", 0), stats.get("ok", 0),
            stats.get("fetched", 0), cfg.get("max_per_day", 10),
            cfg.get("breaking_max_per_day", 3), channels or "каналам-ориентирам")
    )
    try:
        tg.send_message(chat_id, text)
    except Exception:
        pass
    if chosen:
        try:
            tg.send_message(chat_id, "<i>Что уже есть по твоим источникам сейчас:</i>")
        except Exception:
            pass
        deliver(tg, store, chat_id, chosen, cfg, verbose=verbose, sources=sources)
    if verbose:
        print("  [i] bootstrap: starter items sent=%d, backlog dropped" % len(chosen))
    return True
