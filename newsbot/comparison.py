"""Private link and timestamp observations. No post text enters the news pipeline."""
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from statistics import median
from urllib.parse import urlsplit

from . import pipeline, render, preferences
from .store import canonical_url, utc_now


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


def record(store, channel, post, stamp, urls, kind):
    with store.db:
        store.db.executemany("INSERT OR IGNORE INTO comparison_links VALUES (?,?,?,?,?)",
                             [(channel, post, stamp, url, kind) for url in urls or [""]])
        store.db.execute("DELETE FROM comparison_links WHERE stamp < datetime('now','-15 days')")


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
    if row["ready_at"]:
        return "готово, доставки нет – проверь паузу и лимиты"
    stages = {"stale":"истёк срок публикации", "expired":"истекло ожидание",
              "duplicate":"отмечено повтором", "digest_sending":"ждёт подтверждения доставки",
              "dropped":"первый сбор"}
    if row["status"] in stages:
        return stages[row["status"]]
    pipeline.ensure_verdict_table(store)
    verdict = pipeline.get_verdict(store, row["nid"]) or {}
    if verdict.get("verdict") == "skip":
        return "редактор пропустил · " + render.esc_clip(verdict.get("reason") or "низкая оценка", 120)
    if row["status"] == "rejected":
        return "отклонено при отборе"
    return "ждёт проверки или отбора" if verdict else "нет оценки редактора"


def forwarded(store, message, cfg):
    origin = message.get("forward_origin") or {}
    chat = origin.get("chat") or message.get("forward_from_chat") or {}
    channel = handle(chat.get("username"))
    number = origin.get("message_id") or message.get("forward_from_message_id")
    stamp = origin.get("date") or message.get("forward_date")
    text = message.get("text") or message.get("caption") or ""
    entities = message.get("entities") or message.get("caption_entities") or []
    urls = links([e.get("url") for e in entities if e.get("type") == "text_link"]
                 + [u.rstrip(".,;:!?)»") for u in re.findall(r'https?://[^\s<>"«]+', text)])
    if not urls or message.get("has_protected_content"):
        return "Для разбора пришли прямую ссылку на первоисточник.", []
    if stamp and channel and isinstance(number, int):
        kind = "own" if channel == handle(cfg.get("owner_channel")) else "forward"
        record(store, channel, number, datetime.fromtimestamp(stamp, timezone.utc).isoformat(), urls, kind)
    lines = ["<b>Сверка с лентой</b>"]
    titles = []
    for url in urls:
        row = lookup(store, url)
        if row:
            titles.append(store.item(row["nid"])["title"])
        lines.append(render.source_link(url) + " · " + diagnosis(store, row))
    lines.append("Для настройки напиши тему и частоту, например «Агенты чаще». Сверка за неделю – /weekly.")
    # Only controlled vocabulary can enter preferences, and only on a tap.
    tokens = " ".join(titles + [text]).lower()
    topics = [root for root, terms in preferences.TOPICS.items() if any(term in tokens for term in terms)]
    return "\n".join(lines), topics or ["агент", "лимит", "контекст"]


def report(store):
    start = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat(timespec="seconds")
    rows = store.db.execute("""SELECT * FROM comparison_links WHERE stamp BETWEEN ? AND ?
                               ORDER BY stamp""", (start, utc_now()))
    first, own, posts = {}, {}, set()
    channels = defaultdict(dict)
    for row in rows:
        key, name = row["url"], row["channel"]
        posts.add((name, row["post"]))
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
    start = (datetime.now(timezone.utc)-timedelta(days=7)).isoformat(timespec="seconds")
    failures = []
    for name, kind in channels(cfg).items():
        known = store.db.execute("SELECT max(post) FROM comparison_links WHERE channel=?", (name,)).fetchone()[0]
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
                    body = re.search(r'class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', rest, re.S)
                    hrefs = re.findall(r'href="([^"]+)"', body[1]) if body else []
                    record(store, name, int(number), stamp, links(map(unescape, hrefs)), kind)
                if not ids:
                    if not before:
                        raise ValueError("empty preview")
                    break
                if older or (known and min(ids) <= known) or len(ids) < 10 or before == min(ids):
                    break
                before = min(ids)
                if stop and stop.wait(1):
                    return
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
