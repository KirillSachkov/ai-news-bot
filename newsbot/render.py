"""Message rendering: item card, inline feedback keyboard, status pages."""

from __future__ import annotations

import html
import json
import re
from urllib.parse import urlsplit

from .score import uncertain_event

VERDICT_LABEL = {"good": "✅ Полезно", "bad": "❌ Не то", "known":"Уже знал", "offtopic":"Не моя тема", "vague":"Мало фактов", "ad":"Реклама", "repeat":"Повтор"}


def esc(value):
    return html.escape(str(value or ""), quote=False)


def esc_clip(value, limit):
    """Clip escaped text without breaking an HTML entity or a surrounding tag."""
    output, size = [], 0
    for char in str(value or ""):
        escaped = esc(char)
        if size+len(escaped) > limit:
            break
        output.append(escaped)
        size += len(escaped)
    return "".join(output)


def message_parts(text, limit=3900):
    """Status/source lines have self-contained tags; split only between lines."""
    parts, lines, size = [], [], 0
    for line in text.splitlines():
        if lines and size+len(line)+1 > limit:
            parts.append("\n".join(lines))
            lines, size = [], 0
        lines.append(line)
        size += len(line)+1
    if lines:
        parts.append("\n".join(lines))
    return parts


def source_link(url):
    try:
        parsed = urlsplit(url or "")
        host = parsed.hostname or ""
    except ValueError:
        return ""
    if parsed.scheme not in ("https", "http") or not host:
        return ""
    if host.startswith("www."):
        host = host[4:]
    labels = {"github.com": "GitHub", "news.google.com": "Google News",
              "huggingface.co": "Hugging Face", "news.ycombinator.com": "Hacker News",
              "bsky.app": "Bluesky", "t.me": "Telegram", "xakep.ru": "Хакер",
              "nplus1.ru":"N + 1", "cyberscoop.com":"CyberScoop", "quantamagazine.org":"Quanta Magazine"}
    label = labels.get(host, host)
    parts = parsed.path.strip("/").split("/")
    if host == "github.com" and len(parts) >= 2 and all(
            re.fullmatch(r"[\w.-]{1,80}", part) for part in parts[:2]):
        label += " · " + "/".join(parts[:2])
    return '<a href="%s">%s</a>' % (html.escape(url, quote=True), esc(label))


_SENTENCES = re.compile(r'(?<=[.!?])\s+(?=[А-ЯЁA-Z0-9«"])')
_PRIVATE = re.compile(r"\bКирилл\w*|стоит открыть источник|зачем открыть|подробност\w* (?:можно прочитать |по ссылке|в источнике)|"
                      r"(?:детали|методология)\s*[-—–]?\s*в источнике|почему зайдёт|"
                      r"полезно (?:тем|как пример)|прямой сигнал|материал опубликован под названием|^(?:главное|что известно|черновик)\s*:|https?://", re.I)
_QUALIFIED = re.compile(r"по версии|по данным|по словам|сообщ\w*|предполож|возможно|мог(?:ли|ла|ут)|"
                        r"не подтвержд|нет подтвержд|слух|пока не|счита\w*|подозрева\w*", re.I)
_RUSSIAN = re.compile(r"[А-Яа-яЁё]{2,}")


def complete_sentences(text):
    for sentence in _SENTENCES.split(" ".join(str(text or "").split())):
        ending = sentence.rstrip('»”"')
        if (ending.endswith((".", "!", "?")) and not ending.endswith(("...", "…"))
                and not _PRIVATE.search(sentence)):
            yield sentence


def publisher_excerpt(item):
    """Keep useful evidence for the editor, including foreign-language reports."""
    raw = (item.get("summary") or "").split("The post ")[0]
    title = (item.get("title") or "").strip().rstrip(".")
    return next((s for s in complete_sentences(raw) if s.rstrip(".") != title), "")


def article_copy(item, verdict=None):
    """A reusable headline and paragraphs, or no news post until there is copy."""
    verdict = verdict or {}
    title = " ".join((verdict.get("title_ru") or item.get("title") or "").split())
    source_title = item.get("title") or ""
    if not title or len(title) > 200 or _PRIVATE.search(title) or not _RUSSIAN.search(title):
        return None
    uncertain = uncertain_event(item) or bool(re.search(r"по версии|могли стоять", item.get("summary") or "", re.I))
    edited = verdict.get("summary_ru") or ""
    paragraphs = []
    for block in re.split(r"\n\s*\n", edited):
        sentences = list(complete_sentences(block))
        paragraph = " ".join(sentences)
        if paragraph:
            paragraphs.append(paragraph)
    if not paragraphs:
        if (item.get("extra") or {}).get("price_change"):
            paragraphs = ["Цена указана в долларах США при помесячной оплате."]
        else:
            excerpt = publisher_excerpt(item)
            if not _RUSSIAN.search(source_title) or not _RUSSIAN.search(excerpt) or len(excerpt.split()) > 25:
                return None
            title = " ".join(source_title.split())
            if uncertain and not _QUALIFIED.search(title):
                # When the outlet qualifies only the attackers’ identity, keep
                # the event in the headline and its attribution in the quote.
                neutral = re.sub(r"^[А-ЯЁ][а-яё-]+ские хакеры\b", "Хакеры", title)
                attributed_identity = re.search(r"за котор\w*,? предположительно,? сто", excerpt, re.I)
                if neutral != title and attributed_identity:
                    title = neutral
                else:
                    title = "По версии издания, " + title[:1].lower() + title[1:]
            paragraphs = ["«" + excerpt.rstrip(".") + "»."]
    if (len(paragraphs) > 2 or len(title) > 200 or _PRIVATE.search(title)
            or title.endswith(("…", "...")) or title.casefold() in {"новый материал", "изменение продукта", "обновление статуса сервиса"}
            or any(len(p) > 700 or not _RUSSIAN.search(p) or p.strip('«». ').casefold() == title.strip(". ").casefold()
                   for p in paragraphs)):
        return None
    if uncertain_event(item) and not _QUALIFIED.search(" ".join([title] + paragraphs)):
        return None
    return title, paragraphs


def item_card(item, verdict=None, breaking=False):
    copy = article_copy(item, verdict)
    link = source_link(item.get("url"))
    if not copy or not link:
        return ""
    title, paragraphs = copy
    return "\n\n".join(["<b>" + esc(title) + "</b>", *map(esc, paragraphs), "Источник · " + link])


def feedback_keyboard(nid):
    return {"inline_keyboard": [[
        {"text": label, "callback_data": "fb|%s|%s" % (code, nid)}
        for code, label in (("g", "👍 Полезно"), ("b", "👎 Мимо"), ("k", "Уже знал"))
    ]]}


def remaining_keyboard(markup, nid):
    """Keep links and other stories' vote buttons on previously delivered messages."""
    prefix = "fb|"
    suffix = "|%s" % nid
    rows = []
    for row in (markup or {}).get("inline_keyboard", []):
        kept = [button for button in row if not (
            button.get("callback_data", "").startswith(prefix)
            and button["callback_data"].endswith(suffix))]
        if kept:
            rows.append(kept)
    return {"inline_keyboard": rows}


def coverage(store):
    lines = ["<b>Покрытие за 7 дней</b>", "Источник · найдено · доставлено · полезно · уже знал"]
    from datetime import date, datetime, timedelta, timezone
    events = store.control_results()
    on_time = 0
    misses = []
    for event in events:
        sent = datetime.fromisoformat(event["delivered"]) if event["delivered"] else None
        if sent and sent.astimezone(timezone(timedelta(hours=3))).date() <= date.fromisoformat(event["day"]):
            on_time += 1
        else:
            stage = "позже" if sent else ("в очереди/отфильтровано" if event["found"] else "не найдено по ссылке")
            misses.append("· %s %s — %s" % (esc(event["reference"]),esc_clip(event["url"],220),stage))
    lines.insert(1, "Контрольные сюжеты, доставлены раньше или в тот же день: %s/%s" % (on_time,len(events)))
    lines[2:2] = misses[:10]
    rows = store.db.execute("""
        SELECT source, count(*) n, sum(status='sent') delivered,
               sum(feedback='good') good, sum(feedback='known') late
          FROM items WHERE julianday(discovered) >= julianday('now','-7 days')
          GROUP BY source ORDER BY delivered DESC,n DESC LIMIT 30""")
    lines.extend("%s · %s · %s · %s · %s" % (esc(r[0]),r[1],r[2],r[3] or 0,r[4] or 0) for r in rows)
    return "\n".join(lines)


def status_text(store, cfg, chat_id=None, fast=None, sources=None):
    counts = store.counts()
    feedback = counts.get("feedback") or {}
    health = store.source_health()
    if sources is not None:
        names = {s["name"] for s in sources if s.get("enabled", True)}
        health = [s for s in health if s["name"] in names]
    broken = [row for row in health if row["fail_count"] and row["fail_count"] >= 3]
    lines = [
        "<b>Состояние</b>",
        "источников: %d, с ошибками: %d" % (len(health), len(broken)),
        "в очереди: %s | отправлено: %s | пропущено: %s" % (
            counts.get("pending", 0), counts.get("sent", 0),
            counts.get("expired", 0) + counts.get("dropped", 0)
            + counts.get("stale", 0) + counts.get("duplicate", 0)
            + counts.get("rejected", 0)),
        "не формат: %s | устарело: %s | повторов: %s" % (
            counts.get("rejected", 0), counts.get("stale", 0), counts.get("duplicate", 0)),
        "оценок: 👍 %s / 👎 %s" % (feedback.get("good", 0), feedback.get("bad", 0)),
        "",
        "лента: до %s/день и %s/час, пауза %s мин, порог fit %s" % (
            cfg.get("max_per_day"), cfg.get("max_per_hour"), cfg.get("min_gap_minutes"),
            cfg.get("min_score")),
        "срочное: до %s/день, от %s баллов (или от %s с подтверждением)" % (
            cfg.get("breaking_max_per_day"), cfg.get("breaking_score"),
            cfg.get("breaking_corroborated_score")),
        "свежесть: не старше %s ч, повторы ловлю за %s ч" % (
            cfg.get("max_age_hours"), cfg.get("dedup_window_hours")),
    ]
    if fast is not None:
        lines.append("опрос: %s источников каждые %s с, остальные каждые %s с" % (
            fast, cfg.get("fast_interval_seconds"), cfg.get("fetch_interval_seconds")))
    if chat_id:
        lines.append("chat_id: <code>%s</code>" % chat_id)
    last = store.last_collection()
    if last:
        stats = json.loads(last["stats"])
        lines.append("последний сбор: %s · %s · %s с" % (
            esc(last["label"]), esc(last["finished"]), stats.get("seconds", "?")))
        lines.append("сбор: новых %s, старых %s, уже известных %s, ошибок %s, cooldown %s" % (
            stats.get("new", 0), stats.get("old", 0), stats.get("seen", 0),
            stats.get("failed", 0), stats.get("cooldown", 0)))
        if stats.get("overdue_fast"):
            lines.append("полный сбор превысил интервал быстрой полосы")
    selection = json.loads(store.kv_get("selection_status", "{}"))
    if selection:
        lines.append("отбор: ждут редактора %s, ниже порога %s, ждут проверки повторов %s" % (
            selection.get("waiting_editor", 0), selection.get("below_threshold", 0),
            selection.get("waiting_repeat", 0)))
        lines.append("слотов сейчас с учётом часа и суток: обычных %s, срочных %s" % (
            selection.get("normal_budget", 0), selection.get("breaking_budget", 0)))
    if cfg.get("digest_mode"):
        lines.append("Дайджест: %02d:00 МСК, до %d пунктов. /settings · /coverage" %
                     (cfg.get("digest_hour_msk",19),cfg.get("digest_items",5)))
    if store.kv_get("digest_inflight"):
        lines.append("Подтверждение дайджеста не получено. Сверь чат: /delivery received или /delivery retry.")
    if store.kv_get("editor_unavailable_at"):
        lines.append("Последняя ошибка редактора: %s" % esc(store.kv_get("editor_unavailable_at")))
    if store.kv_get("paused") == "1":
        lines.append("доставка на паузе")
    if store.kv_get("muted_until"):
        lines.append("тишина до: %s" % esc(store.kv_get("muted_until")))
    if store.kv_get("delivery_error"):
        lines.append("ошибка доставки: %s" % esc(store.kv_get("delivery_error")))
    if broken:
        lines.append("")
        lines.append("<b>Молчат:</b>")
        for row in broken[:10]:
            lines.append("· %s — %s" % (esc(row["name"]), esc(row["last_error"] or "")[:60]))
    return "\n".join(lines)


def sources_text(store, sources):
    by_group = {}
    for source in sources:
        by_group.setdefault(source.get("group", "other"), []).append(source)
    lines = ["<b>Источники (%d)</b>" % len(sources)]
    for group in sorted(by_group):
        lines.append("")
        lines.append("<b>%s</b>" % esc(group))
        for source in by_group[group]:
            state = store.source_state(source["name"]) or {}
            mark = "✅" if state.get("last_ok") else "⏳"
            if state.get("fail_count", 0) >= 3:
                mark = "⚠️"
            line = "%s %s" % (mark, esc(source["name"]))
            if source.get("role") == "reference":
                line += " — <i>ориентир, только сигнал</i>"
            # A warning without a reason is useless, so show the short cause.
            if state.get("fail_count", 0) and state.get("last_error"):
                line += " — <i>%s</i>" % esc(short_reason(state["last_error"]))
            if state.get("newest"):
                line += " · свежайшее: %s" % esc(state["newest"][:16])
            if state.get("last_check"):
                line += " · %s с" % state.get("seconds", 0)
            lines.append(line)
    return "\n".join(lines)


def short_reason(error):
    """Compress a long multi-route error into one readable phrase."""
    text = (error or "").lower()
    if "github rate limit" in text:
        return "лимит GitHub для IP сервера — нужен GITHUB_TOKEN в .env"
    if "not whitelisted" in text:
        return "нужна вайтлиста xcancel (письмо rss@xcancel.com)"
    if "cooling down" in text and "403" not in text and "429" not in text:
        return "маршруты остывают после блокировки"
    if "403" in text:
        return "зеркало блокирует по IP (403)"
    if "429" in text:
        return "лимит запросов (429)"
    if "451" in text:
        return "доступ к xcancel ограничен (451)"
    if "410" in text:
        return "фид отключён (410)"
    if "html page" in text:
        return "зеркало отдало HTML вместо фида"
    if "ssl" in text:
        return "TLS-сбой на зеркале"
    if "timed out" in text or "timeout" in text:
        return "таймаут"
    return error[:70]
