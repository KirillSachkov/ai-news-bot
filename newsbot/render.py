"""Message rendering: item card, inline feedback keyboard, status pages."""

from __future__ import annotations

import html
import json
import re
from urllib.parse import urlsplit

from .score import event_topic, uncertain_event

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


def fallback_copy(item):
    """Short, attributable Russian framing for an untranslated original."""
    title = item.get("title") or "Новый материал"
    if (item.get("extra") or {}).get("price_change"):
        return title, item.get("summary") or ""
    if any("а" <= c.lower() <= "я" for c in title):
        return title, item.get("summary") or ""
    source = item.get("source") or "источник"
    topic = event_topic(item)
    if topic and item.get("summary"):
        # A degraded digest quotes the reporting outlet itself. Preserve the
        # original caveat and avoid machine-invented details or translations.
        label = {"cryptography":"Криптография", "mathematics":"Математика",
                 "security":"Информационная безопасность"}[topic]
        outlet = urlsplit(item.get("url") or "").hostname or source
        summary = short_description(item["summary"])
        if summary != "Подробности можно прочитать в источнике.":
            return title, "%s · %s. %s" % (label, outlet, summary)
    if source.endswith("_status"):
        return "Обновление статуса сервиса", "Оператор сообщил об изменении: «%s»." % title
    if source.endswith(("_releases", "_cli", "_changelog")) or source in ("gh_claude_code","codex_product","t3_code"):
        return "Изменение продукта", "Разработчик опубликовал обновление «%s»." % title
    return "Новый материал", "Материал опубликован под названием «%s»." % title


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
              "bsky.app": "Bluesky", "t.me": "Telegram"}
    label = labels.get(host, host)
    parts = parsed.path.strip("/").split("/")
    if host == "github.com" and len(parts) >= 2 and all(
            re.fullmatch(r"[\w.-]{1,80}", part) for part in parts[:2]):
        label += " · " + "/".join(parts[:2])
    return '<a href="%s">%s</a>' % (html.escape(url, quote=True), esc(label))


def short_description(text):
    """Prefer at most two complete sentences; preserve decimals, versions and domains."""
    text = " ".join(str(text or "").split())
    sentences = re.split(r'(?<=[.!?])\s+(?=[А-ЯЁA-Z0-9«"])', text)
    selected = []
    for sentence in sentences[:2]:
        if sentence.endswith(("...", "…")) or not sentence.rstrip('»”"').endswith((".", "!", "?")):
            break
        if selected and len(" ".join(selected + [sentence])) > 250:
            break
        selected.append(sentence)
    result = " ".join(selected)
    if not result or len(result) > 600:
        return "Подробности можно прочитать в источнике."
    return result


def item_card(item, verdict=None, breaking=False):
    verdict = verdict or {}
    fallback_title, fallback_body = fallback_copy(item)
    title = " ".join((verdict.get("title_ru") or fallback_title).split())
    if len(title) > 200:
        title = title[:197].rsplit(" ", 1)[0].rstrip(" ,;:.") + "…"
    body = short_description(verdict.get("summary_ru") or fallback_body)
    lines = [("<b>Срочно · " if breaking else "<b>") + esc(title) + "</b>"]
    if body:
        lines.append(esc(body))
    if (item.get("extra") or {}).get("summary_truncated"):
        lines.append("<i>В источнике доступно сокращённое описание.</i>")
    if uncertain_event(item):
        lines.append("<i>Обсуждаемая версия требует независимого подтверждения.</i>")
    link = source_link(item.get("url"))
    if link:
        lines.append(link)
    return "\n\n".join(lines)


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
