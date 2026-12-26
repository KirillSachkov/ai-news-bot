"""Private link and timestamp observations. No post text enters the news pipeline."""
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from statistics import median
from urllib.parse import urlsplit

from . import pipeline, render, preferences
from .store import canonical_url, utc_now
from .comparison_events import event_label


def handle(value):
    name = str(value or "").lower().lstrip("@")
    return name if re.fullmatch(r"[a-z][a-z0-9_]{3,31}", name) else ""


def links(values):
    result = []
    for value in values:
        if not isinstance(value, str) or len(value) > 2048:
            continue
        try:
            parts = urlsplit(value)
            host = parts.hostname or ""
        except ValueError:
            continue
        if (parts.scheme not in ("http", "https") or "." not in host or parts.username is not None
                or re.search(r"(^|\.)(t\.me|telegram\.me|telegram\.org|telegra\.ph)$", host)
                or re.search(r"\s", value)):
            continue
        key = canonical_url(value)
        if key and key not in result:
            result.append(key)
        if len(result) == 12:
            break
    return result


def classify(text):
    text = text.lower()
    return [root for root, terms in preferences.TOPICS.items() if any(term in text for term in terms)]


def week_start():
    return (datetime.now(timezone.utc) - timedelta(days=7)).isoformat(timespec="seconds")


def prune(store):
    start = week_start()
    with store.db:
        store.db.execute("DELETE FROM comparison_links WHERE stamp < ?", (start,))
        store.db.execute("DELETE FROM comparison_checkpoint WHERE stamp < ?", (start,))
        store.db.execute("DELETE FROM comparison_events WHERE stamp < ?", (start,))
        store.db.execute("DELETE FROM comparison_topics WHERE stamp < ?", (start,))


def record(store, channel, post, stamp, urls, kind, topics=(), text=None):
    """Public previews replace the whole post. A forward may arrive before the first poll."""
    with store.db:
        if kind == "reference" or text is not None:
            store.db.execute("DELETE FROM comparison_links WHERE channel=? AND post=?", (channel, post))
            store.db.execute("DELETE FROM comparison_topics WHERE channel=? AND post=?", (channel, post))
            store.db.execute("DELETE FROM comparison_events WHERE channel=? AND post=?", (channel, post))
        elif store.db.execute("SELECT 1 FROM comparison_links WHERE channel=? AND post=?",
                              (channel, post)).fetchone():
            return
        store.db.executemany("INSERT OR IGNORE INTO comparison_links VALUES (?,?,?,?,?)",
                             [(channel, post, stamp, url, kind) for url in urls or [""]])
        if kind == "reference":
            label = event_label(text or "")
            store.db.execute("INSERT INTO comparison_events VALUES (?,?,?,?)",
                             (channel, post, stamp, label))
        store.db.executemany("INSERT OR IGNORE INTO comparison_topics VALUES (?,?,?,?,?)",
                             [(channel, post, stamp, kind, topic) for topic in topics])


def lookup(store, url):
    return store.db.execute("""
        SELECT nid,source,discovered,sent_at,status,ready_at,score,feedback
          FROM items WHERE curl=? AND status!='signal'
          ORDER BY sent_at IS NULL, sent_at, discovered LIMIT 1
    """, (url,)).fetchone()


def diagnosis(store, row):
    if not row:
        return "в ленте нет этой ссылки"
    if row["sent_at"]:
        return "отправлено " + row["sent_at"][:16].replace("T", " ") + " UTC"
    if row["status"] == "pending" and row["ready_at"]:
        return "готово, доставки нет – проверь паузу и лимиты"
    stages = {"stale":"истёк срок публикации", "expired":"истекло ожидание",
              "duplicate":"отмечено повтором", "digest_sending":"ждёт подтверждения доставки",
              "dropped":"первый сбор"}
    pipeline.ensure_verdict_table(store)
    verdict = pipeline.get_verdict(store, row["nid"]) or {}
    stage = stages.get(row["status"])
    if row["status"] == "digest_sending":
        return stage
    if row["status"] == "duplicate":
        check = store.db.execute("SELECT duplicate_of FROM dedup_checks WHERE nid=?", (row["nid"],)).fetchone()
        if check and check[0]:
            return stage + " №%d" % check[0]
    if stage:
        # Delivery history outlives the short-lived story cache.
        sent = store.db.execute("""
            SELECT nid FROM items WHERE story_id=(SELECT story_id FROM items WHERE nid=?)
            AND sent_at IS NOT NULL ORDER BY sent_at LIMIT 1
        """, (row["nid"],)).fetchone()
        if sent:
            return stage + " · в группе отправлена №%d" % sent[0]
    if verdict.get("verdict") == "skip":
        score = verdict.get("score")
        label = " · %g/10" % score if type(score) in (float, int) else ""
        return "редактор пропустил" + label + " · " + render.esc_clip(verdict.get("reason") or "низкая оценка", 120)
    if stage:
        return stage + (" · без оценки" if not verdict else "")
    if row["status"] == "rejected":
        return "отклонено при отборе"
    return "ждёт проверки или отбора" if verdict else "нет оценки редактора"


def forwarded(store, message, cfg):
    prune(store)
    origin = message.get("forward_origin") or {}
    chat = origin.get("chat") or message.get("forward_from_chat") or {}
    channel = handle(chat.get("username"))
    number = origin.get("message_id") or message.get("forward_from_message_id")
    stamp = origin.get("date") or message.get("forward_date")
    text = message.get("text") or message.get("caption") or ""
    entities = message.get("entities") or message.get("caption_entities") or []
    urls = links([e.get("url") for e in entities if e.get("type") == "text_link"]
                 + [u.rstrip(".,;:!?)»") for u in re.findall(r'https?://[^\s<>"«]+', text)])
    known_post = re.fullmatch(r"https?://t\.me/(?:s/)?([\w]{4,32})/([0-9]{1,16})/?(?:\?\S*)?", text.strip(), re.I)
    if not origin and known_post:
        channel, number = handle(known_post[1]), int(known_post[2])
        urls = [row[0] for row in store.db.execute(
            "SELECT url FROM comparison_links WHERE channel=? AND post=? AND url!=''", (channel, number))]
        if not urls:
            return "В локальной сверке нет первоисточника. Перешли сам пост или прямую ссылку.", []
    if not urls or message.get("has_protected_content"):
        return "Для разбора пришли прямую ссылку на первоисточник.", []
    if stamp and channel and isinstance(number, int) and not known_post:
        kind = "own" if channel == handle(cfg.get("owner_channel")) else "forward"
        published = datetime.fromtimestamp(stamp, timezone.utc).isoformat()
        if week_start() <= published <= utc_now():
            record(store, channel, number, published, urls, kind)
    lines = ["<b>Сверка с лентой</b>"]
    titles = []
    for url in urls:
        row = lookup(store, url)
        if row:
            titles.append(store.item(row["nid"])["title"])
        label = render.esc_clip(urlsplit(url).hostname, 60)
        lines.append(label + " · " + diagnosis(store, row))
    lines.append("Для настройки напиши тему и частоту, например «Агенты чаще». Сверка за неделю – /weekly.")
    # Only controlled vocabulary can enter preferences, and only on a tap.
    topics = classify(" ".join(titles + [text]))
    if known_post and not topics:
        topics = [row[0] for row in store.db.execute(
            "SELECT topic FROM comparison_topics WHERE channel=? AND post=?", (channel, number))
            if row[0] in preferences.TOPIC_NAMES]
    return "\n".join(lines), topics or ["агент", "лимит", "контекст"]


def topic_report(store, start):
    external, own, delivered = Counter(), Counter(), Counter()
    sources = defaultdict(set)
    for row in store.db.execute("SELECT * FROM comparison_topics WHERE stamp BETWEEN ? AND ?", (start, utc_now())):
        topic = row["topic"]
        if row["kind"] == "own":
            own[topic] += 1
        else:
            external[topic] += 1
            sources[topic].add(row["channel"])
    for row in store.db.execute("SELECT title,summary FROM items WHERE sent_at>=?", (start,)):
        delivered.update(classify(row["title"] + " " + (row["summary"] or "")))
    lines = ["<b>Темы по словам</b> · чужие посты · каналов · свои посты · доставлено ботом"]
    for topic, label in preferences.TOPIC_NAMES.items():
        if external[topic] or own[topic] or delivered[topic]:
            lines.append("%s · %d · %d · %d · %d" %
                         (label, external[topic], len(sources[topic]), own[topic], delivered[topic]))
    return lines if len(lines) > 1 else []


def event_report(store, start, references, exact):
    """Count posts separately from canonical links, including linkless posts."""
    labels = {(r["channel"], r["post"]): (r["label"], r["stamp"])
              for r in store.db.execute("SELECT * FROM comparison_events WHERE stamp BETWEEN ? AND ? ORDER BY stamp DESC",
                                        (start, utc_now()))}
    if not labels:
        return []
    wanted = {label for label, _ in labels.values()} - {"", "ambiguous"}
    matches = defaultdict(list)
    window = timedelta(days=3)
    if wanted:
        cutoff = (datetime.fromisoformat(start) - window).isoformat()
        rows = store.db.execute("""SELECT nid, curl, title, substr(summary,1,750) AS summary,
            discovered, sent_at, ready_at, status FROM items
            WHERE discovered>=? AND status!='signal'""", (cutoff,))
        for row in rows:
            key = event_label(row["title"], row["summary"])
            if key in wanted:
                matches[key].append(row)
    counts, deliveries, misses = Counter(), [], []
    for post, (label, stamp) in labels.items():
        urls = references.get(post)
        if not urls:
            continue
        direct = [exact[url] for url in sorted(urls) if exact.get(url)]
        if any(r["sent_at"] for r in direct):
            counts["exact"] += 1
            continue
        when = datetime.fromisoformat(stamp)
        candidates = [r for r in matches[label]
                      if r["curl"] not in urls and abs(datetime.fromisoformat(r["discovered"]) - when) <= window]
        sent = [r for r in candidates if r["sent_at"]]
        if len(sent) > 1 or label == "ambiguous":
            counts["ambiguous"] += 1
            continue
        if sent:
            counts["sent"] += 1
            row = sent[0]
        elif direct:
            counts["direct"] += 1
            row = direct[0]
        elif candidates:
            counts["possible"] += 1
            row = min(candidates, key=lambda r: abs(datetime.fromisoformat(r["discovered"]) - when))
        else:
            counts["absent" if label else "unknown"] += 1
            continue
        kind = "та же ссылка" if row in direct else "вероятно"
        details = deliveries if row["sent_at"] else misses
        if len(details) >= 12:
            continue
        detail = diagnosis(store, row)
        if sent and direct:
            detail += " · по ссылке №%d – %s" % (direct[0]["nid"], diagnosis(store, direct[0]))
        details.append('<a href="https://t.me/%s/%s">@%s</a> · %s №%d · %s' %
                       (post[0], post[1], post[0], kind, row["nid"], detail))
    return [
        "<b>События в постах других каналов</b> · оценка по признакам за ±3 дня",
        "Доставлено по ссылке · %d · Вероятно доставлено · %d" % (counts["exact"], counts["sent"]),
        "Без доставки · по ссылке %d · вероятно в сборе %d" % (counts["direct"], counts["possible"]),
        "Не найдено · %d · Недостаточно данных · %d · Неоднозначно · %d" %
        (counts["absent"], counts["unknown"], counts["ambiguous"]),
        *deliveries, *misses,
    ]


def report(store):
    start = week_start()
    rows = store.db.execute("""SELECT * FROM comparison_links WHERE stamp BETWEEN ? AND ?
                               ORDER BY stamp""", (start, utc_now()))
    first, own, posts = {}, {}, set()
    channels = defaultdict(dict)
    references = defaultdict(set)
    for row in rows:
        key, name = row["url"], row["channel"]
        posts.add((name, row["post"]))
        if row["kind"] == "reference":
            references[name, row["post"]].add(key)
        if not key:
            continue
        if row["kind"] == "own":
            own.setdefault(key, row)
        else:
            first.setdefault(key, row)
            channels[name].setdefault(key, row)
    found, sent, early, misses = 0, 0, [], []
    results = {key:lookup(store, key) for key in first.keys() | own.keys()}
    def lead(key, row):
        match = results[key]
        if match and match["sent_at"]:
            return (datetime.fromisoformat(row["stamp"]) - datetime.fromisoformat(match["sent_at"])).total_seconds()
        return None
    for key, row in first.items():
        match = results[key]
        found += bool(match)
        delta = lead(key, row)
        if delta is not None:
            sent += 1
        if delta and delta > 0:
            early.append(delta)
        else:
            detail = ("позже на %d мин" % round(-delta / 60)) if delta is not None else diagnosis(store, match)
            misses.append('<a href="https://t.me/%s/%s">@%s</a> · %s · %s' %
                          (row["channel"], row["post"], row["channel"], render.esc_clip(urlsplit(key).hostname, 48), detail))
    lines = ["<b>Сверка за 7 дней</b> · постов с учётом своего канала %d" % len(posts),
             "Ссылок · %d · найдено %d · доставлено %d · раньше %d" % (len(first),found,sent,len(early)),
             "Сравниваю одинаковые внешние ссылки с первым постом. Не все ссылки ведут на новости."]
    if store.kv_get("comparison_updated"):
        lines.append("Проверка · " + store.kv_get("comparison_updated")[:16].replace("T", " ") + " UTC")
    if store.kv_get("comparison_failures"):
        lines.append("Не удалось проверить · " + render.esc_clip(store.kv_get("comparison_failures"), 300))
    if early:
        lines.append("Медиана опережения · %d мин" % round(median(early)/60))
    for name, entries in channels.items():
        count = sum((lead(key, row) or 0) > 0 for key, row in entries.items())
        lines.append("@%s · раньше %d из %d" % (name, count, len(entries)))
    lines.append("Свой канал · ссылок %d · доставлено до поста %d" %
                 (len(own), sum((lead(key, row) or 0) > 0 for key, row in own.items())))
    lines.extend(event_report(store, start, references, results))
    lines.extend(topic_report(store, start))
    if misses:
        lines.append("<b>Последние опоздания и пропуски</b>")
        lines.extend(misses[-5:][::-1])
    votes = Counter(row[0] for row in store.db.execute("SELECT feedback FROM items WHERE feedback_at>=?", (start,)))
    if votes:
        lines.append("Оценки · " + " · ".join("%s %d" % (render.VERDICT_LABEL.get(k,"Другое"),n) for k,n in votes.items()))
    lines.append("Настроить отбор – /profile. Например, «Лимиты сразу» или «Инвестиции тихо».")
    return "\n".join(lines)


def channels(cfg):
    names = {handle(v):"reference" for v in cfg.get("comparison_channels", [])}
    names[handle(cfg.get("owner_channel"))] = "own"
    names.pop("", None)
    return names


def poll(store, cfg, stop=None):
    """Read recent public previews, backfilling up to seven days on first visit."""
    from html import unescape
    from . import http, feeds
    start = week_start()
    failures = []
    for name, kind in channels(cfg).items():
        known = store.db.execute("SELECT post FROM comparison_checkpoint WHERE channel=? AND stamp>=?",
                                 (name, start)).fetchone()
        # On upgrade, backfill public observations made before event labels
        # existed. Only retire the old checkpoint after a successful pass.
        if known and kind == "reference" and store.db.execute("""
                SELECT 1 FROM comparison_links l LEFT JOIN comparison_events e
                ON l.channel=e.channel AND l.post=e.post
                WHERE l.channel=? AND l.kind='reference' AND l.stamp>=? AND e.label IS NULL LIMIT 1
                """, (name, start)).fetchone():
            known = None
        newest = None
        before = None
        try:
            for _ in range(5):
                if stop and stop.is_set():
                    return
                url = "https://t.me/s/" + name + ("?before=%d" % before if before else "")
                with http.request_budget(8):
                    result = http.fetch(url, timeout=8, retries=0)
                if not result.ok:
                    raise ValueError("unavailable preview")
                ids, older = [], False
                for block in result.text().split('data-post="')[1:]:
                    path, _, rest = block.partition('"')
                    channel, _, number = path.partition("/")
                    times = re.findall(r'<time datetime="([^"]+)"', rest)
                    stamp = feeds.to_iso(times[-1]) if times else None
                    if not stamp or channel.lower() != name or not re.fullmatch(r"[0-9]{1,16}", number):
                        continue
                    ids.append(int(number))
                    if stamp < start:
                        older = True
                        continue
                    newest = max(newest or (0, ""), (int(number), stamp))
                    body = re.search(r'class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', rest, re.S)
                    hrefs = re.findall(r'href="([^"]+)"', body[1]) if body else []
                    text = feeds.strip_html(body[1]) if body else ""
                    record(store, name, int(number), stamp, links(map(unescape, hrefs)), kind, classify(text), text)
                if not ids:
                    if not before:
                        raise ValueError("empty preview")
                    break
                if older or (known and min(ids) <= known[0]) or len(ids) < 10 or before == min(ids):
                    break
                before = min(ids)
                if stop and stop.wait(1):
                    return
            if newest:
                with store.db:
                    if kind == "reference" and not known:
                        # Old posts outside the public preview stay unknown.
                        store.db.execute("""
                            INSERT OR IGNORE INTO comparison_events(channel,post,stamp,label)
                            SELECT channel,post,stamp,'' FROM comparison_links
                            WHERE channel=? AND kind='reference' AND stamp>=?
                        """, (name, start))
                    store.db.execute("INSERT OR REPLACE INTO comparison_checkpoint VALUES (?,?,?)",
                                     (name, *newest))
        except (ValueError, OSError, OverflowError):
            failures.append(name)
        if stop and stop.wait(1):
            return
    store.kv_set("comparison_failures", ", ".join(failures))
    store.kv_set("comparison_updated", utc_now())


def monitor(path, cfg, stop):
    from .store import Store
    store = Store(path)
    try:
        while not stop.is_set():
            try:
                poll(store, cfg, stop)
            except Exception:
                store.kv_set("comparison_failures", "ошибка обработки")
            stop.wait(900)
    finally:
        store.close()
