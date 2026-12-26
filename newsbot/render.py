"""Message rendering: item card, inline feedback keyboard, status pages."""

from __future__ import annotations

import html
import json
import re
from urllib.parse import urlsplit

from .score import uncertain_event
from . import events, metrics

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
        units = len(line.encode("utf-16-le")) // 2
        if lines and size + units + 1 > limit:
            parts.append("\n".join(lines))
            lines, size = [], 0
        lines.append(line)
        size += units + 1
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
_PRIVATE = re.compile(r"для Кирилла\b|Кирилл,|стоит открыть источник|зачем открыть|подробност\w* (?:можно прочитать |по ссылке|в источнике)|"
                      r"(?:детали|методология)\s*[-—–]?\s*в источнике|почему зайдёт|"
                      r"полезно (?:тем|как пример)|прямой сигнал|материал опубликован под названием|^(?:главное|что известно|черновик)\s*:|https?://", re.I)
_TENTATIVE = re.compile(r"по версии|предполож|вероятн|возможно|мог(?:ли|ла|ут|ло)|подозрева|"
                        r"не подтвержд|нет подтвержд|не удалось подтверд|слух|нет доказательств", re.I)
_CLAIM = re.compile(r"хакер|взлом|взламыв|атак|зарази|расшифр|доказал|доказан|организатор|"
                    r"стоят за|стояли за|скомпрометир|причаст|похити|украл", re.I)
_LANGUAGE_WORDS = re.compile(r"[A-Za-zА-Яа-яЁё]+")
_GENERIC_HEADLINES = {"новый материал", "изменение продукта", "обновление статуса сервиса"}


def russian_prose(text):
    words = _LANGUAGE_WORDS.findall(text)
    russian = [word for word in words if re.match(r"[А-Яа-яЁё]", word)]
    return len(russian) >= 2 and len(russian) * 3 >= len(words)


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


def source_copy(item, uncertain):
    title = " ".join((item.get("title") or "").split())
    if (item.get("extra") or {}).get("price_change"):
        return title, ["Цена указана в долларах США при помесячной оплате."]
    sentences = complete_sentences(item.get("summary"))
    excerpt = next((s for s in sentences if s.rstrip(".") != title.rstrip(".")
                    and russian_prose(s) and len(s.split()) <= 25
                    and (not uncertain or _TENTATIVE.search(s))), "")
    if not excerpt:
        return None
    if uncertain and _CLAIM.search(title) and not _TENTATIVE.search(title):
        # An outlet may confirm the incident while qualifying the actor.
        neutral = re.sub(r"^[А-ЯЁ][а-яё-]+ские хакеры\b", "Хакеры", title)
        if neutral == title or not re.search(r"за котор\w*,? предположительно,? сто", excerpt, re.I):
            return None
        title = neutral
    return title, ["«" + excerpt.rstrip(".") + "»."]


def original_only(verdict):
    return bool(verdict and verdict.get("review_only") and verdict.get("verdict") == "skip")


def pending_translation(verdict):
    return bool(verdict and verdict.get("review_only") and not verdict.get("translated_lead"))


def repeat_copy(item, verdict):
    """Include the original for historical comparisons, never for delivery."""
    if pending_translation(verdict) and (item.get("extra") or {}).get("author_article"):
        quotes = article_excerpts(item, verdict)
        if quotes:
            return "", quotes
    return article_copy(item, verdict)


def article_copy(item, verdict=None):
    """A reusable headline and paragraphs, or no news post until there is copy."""
    verdict = verdict if isinstance(verdict, dict) else {}
    if verdict.get("review_only") and (pending_translation(verdict) or not valid_lead(item, verdict)):
        return None
    summary = verdict.get("summary_ru")
    title = verdict.get("title_ru") or item.get("title")
    uncertain = uncertain_event(item) or bool(_TENTATIVE.search(item.get("summary") or ""))
    paragraphs = []
    if isinstance(summary, str) and summary.strip() and isinstance(title, str):
        title = " ".join(title.split())
        for block in re.split(r"\n\s*\n", summary):
            sentences = list(complete_sentences(block))
            if any(not russian_prose(s) or
                   (uncertain and _CLAIM.search(s) and not _TENTATIVE.search(s)) for s in sentences):
                return None
            if sentences:
                paragraphs.append(" ".join(sentences))
        if uncertain and _CLAIM.search(title) and not _TENTATIVE.search(title):
            return None
    announcement = (item.get("extra") or {}).get("announcement")
    if not verdict and announcement and not uncertain:
        title, paragraph = announcement
        paragraphs = [paragraph]
    if not paragraphs:
        fallback = source_copy(item, uncertain)
        if not fallback:
            return None
        title, paragraphs = fallback
    if (not russian_prose(title) or len(title) > 200 or _PRIVATE.search(title)
            or title.endswith(("…", "...")) or title.casefold() in _GENERIC_HEADLINES
            or len(paragraphs) > 2 or any(len(p) > 700 or p.strip('«». ').casefold() == title.strip(". ").casefold()
                                         for p in paragraphs)):
        return None
    if events.doubled_allowance(item):
        copy = " ".join([title, *paragraphs]).casefold()
        if ("доступно вдвое больше работы" not in copy or
                re.search(r"расход|списан|списыва|спиш|\bтрат|потрат|затрат|быстрее|медленнее|потреблен|исчерп|заканчива", copy)):
            return None
    if (item.get("extra") or {}).get("author_article"):
        excerpts = article_excerpts(item, verdict)
        if not supported(" ".join([title, *paragraphs]), excerpts):
            return None
    return title, paragraphs


def intact_excerpt(source, quote):
    # A literal substring can still cut off digits, a decimal part or a percent sign.
    if quote not in source:
        return False
    partial = set()
    for match in re.finditer(r"\d+(?:(?:[.,]\d+)|(?: \d{3}\b))*(?: ?%)?", source):
        partial.update(range(match.start() + 1, match.end()))
    return any(m.start() not in partial and m.end() not in partial
               for m in re.finditer(re.escape(quote), source))


def article_excerpts(item, verdict):
    raw = verdict.get("excerpts")
    if not isinstance(raw, list) or not 1 <= len(raw) <= 3:
        return []
    source = " ".join((item.get("summary") or "").split())
    excerpts = []
    for value in raw:
        quote = " ".join(value.split()) if isinstance(value, str) else ""
        if not 8 <= len(quote) <= 300 or not intact_excerpt(source, quote):
            return []
        excerpts.append(quote)
    return excerpts


ANGLE_TYPES = {"measurement":"Измерение", "opinion":"Мнение", "experience":"Опыт"}


def quantities(text, original=False):
    # English thousands separators and Russian narrow spaces represent the same count.
    if original:
        text = re.sub(r"(?<=\d),(?=\d{3}\b)", "", text)
    text = re.sub(r"(?<=\d)\s+(?=\d{3}\b)", "", text)
    # Expand shared suffixes before parsing individual values.
    number = r"\d+(?:[.,]\d+)?"
    # Separate «к» is a preposition, e.g. «50 к пятнице».
    scale = r"(?:k|(?<=\d)к|тыс(?:яч[аи]?)?)\b"
    text = re.sub(rf"({number})\s*[-–—]\s*({number})\s*({scale}|%)",
                  r"\1\3–\2\3", text, flags=re.I)
    values = []
    for value, suffix in re.findall(rf"({number})(?:\s*({scale}|%))?", text, re.I):
        value = value.replace(",", ".")
        if suffix and suffix != "%":
            whole, _, fraction = value.partition(".")
            whole = (whole + fraction[:3].ljust(3, "0")).lstrip("0") or "0"
            value = whole + ("." + fraction[3:] if fraction[3:] else "")
        values.append(value + ("%" if suffix == "%" else ""))
    return values


def figures(text, original=False):
    return set(quantities(text, original))


_PERIODS = (
    (r"\bhours?\b", r"\b(?:час(?:а|ов|ы|у|е)?\b|ежечас)"),
    (r"\bdays?\b", r"\b(?:день\b|дн(?:я|ей|и|ём|ях|ям|ями)\b|сут(?:ки|ок|ках)|ежеднев)"),
    (r"\bweeks?\b", r"\b(?:недел|еженедел)"),
    (r"\bmonths?\b", r"\b(?:месяц|ежемесяч)"),
)


def durations(text, language):
    # Compare each duration with its own unit, including the end of a range.
    mentions = [(m.start(), m.group(1), unit) for unit in _PERIODS
                for m in re.finditer(r"(\d+)\s+" + unit[language], text, re.I)]
    return [(number, unit) for _, number, unit in sorted(mentions)]


def valid_lead(item, verdict):
    title, summary = verdict.get("title_ru"), verdict.get("summary_ru")
    if not isinstance(title, str) or not isinstance(summary, str) or not title.strip() or not summary.strip():
        return False
    text = title + " " + summary
    if (len(summary) > 320 or " ".join(complete_sentences(summary)) != summary
            or re.search(r"сверк|сверить|сверь|проверь|(?:нужн\w*|надо|требу\w*|необходимо)\s+"
                         r"(?:\w+\s+){0,2}провер|провер\w*\s+(?:по |с )?(?:перво)?источник|"
                         r"\b(?:[a-z]+ ){3}[a-z]+\b|ensemble", text, re.I)):
        return False
    source = " ".join(article_excerpts(item, verdict))
    if (re.search(r"\bensembles\b", source, re.I)
            and re.search(r"\d\s+(?:активных )?(?:ИИ-)?агент", text, re.I)):
        return False

    # Keep intervals intact. Percentages can be stated in the headline or
    # conclusion, while all other quantities stay in order in the paragraph.
    def observations(value, original=False):
        numbers = quantities(value, original)
        return ([n for n in numbers if not n.endswith("%")],
                [n for n in numbers if n.endswith("%")])

    expected, rates = observations(source, original=True)
    actual, body_rates = observations(summary)
    _, title_rates = observations(title)
    if not source or actual != expected or (body_rates or title_rates) != rates:
        return False
    if title_rates and title_rates != rates:
        return False
    if durations(source, 0) != durations(summary, 1):
        return False
    # Guard the distinctions that change the meaning of measured observations.
    units = (
        (r"\bensembles\b", r"(?:команд|групп|ансамбл)\w* (?:ИИ-)?агент"),
        (r"\bsubagents\b", r"субагент"),
        (r"\bagents\b", r"агент"),
        (r"\bactive teams\b", r"команд"),
        (r"\baverage\b", r"средн"),
        (r"\bmedian\b", r"медиан"),
        *_PERIODS,
        (r"~|\b(?:about|roughly|approximately)\b", r"около|примерно|порядка|приблизительно"),
        (r"\bcompartment\b", r"част[ьи]|сегмент"),
        (r"\breviewers each\b", r"кажд|\bпо \d"),
    )
    return all(not re.search(en, source, re.I) or re.search(ru, summary, re.I) for en, ru in units)


_ATTEMPT = re.compile(r"\b(?:attempt(?:s|ed|ing)?|tried|trying) to\b", re.I)


def supported(text, excerpts):
    if not excerpts:
        return False
    if any(_ATTEMPT.search(q) for q in excerpts) and not re.search(r"\b(?:пытал|попыт|пробовал)", text, re.I):
        return False
    return figures(text) <= set().union(*(figures(q, original=True) for q in excerpts))


def author_lead(item, verdict):
    """Keep only the evidence for the lead when later claims fail validation."""
    excerpts = article_excerpts(item, verdict)
    summary = verdict["summary_ru"]
    if not excerpts or supported(verdict["title_ru"] + " " + summary, excerpts):
        return verdict
    sentences = list(complete_sentences(summary))
    if len(sentences) < 2 or not " ".join(summary.split()).startswith(sentences[0]):
        return verdict
    first = sentences[0]
    if not figures(first) and len(sentences) > 2:
        first += " " + sentences[1]
    # Require the lead's figures together in one passage. Do not retain a
    # secondary test or its claim when the qualification was lost in translation.
    evidence = [q for q in excerpts if figures(first) and supported(first, [q])]
    if not evidence:
        return verdict
    return dict(verdict, title_ru="", summary_ru=first,
                excerpts=evidence, angles=[], review_only=True)


def article_angles(item, verdict):
    if not (item.get("extra") or {}).get("author_article") or not isinstance(verdict, dict):
        return []
    raw = verdict.get("angles")
    if not isinstance(raw, list):
        return []
    source = " ".join((item.get("summary") or "").split())
    angles, seen = [], set()
    used = figures(str(verdict.get("summary_ru")) + " " + str(verdict.get("title_ru")))
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        kind, text, evidence = (entry.get(k) for k in ("kind", "text", "evidence"))
        if not all(isinstance(s, str) for s in (kind, text, evidence)):
            continue
        text, evidence = " ".join(text.split()), " ".join(evidence.split())
        if (uncertain_event(item) and _CLAIM.search(text) and not _TENTATIVE.search(text)):
            continue
        if (kind not in ANGLE_TYPES or not 8 <= len(evidence) <= 180 or not intact_excerpt(source, evidence)
                or len(text) > 280 or not russian_prose(text) or list(complete_sentences(text)) != [text]
                or evidence in seen or text in seen or text in str(verdict.get("summary_ru"))):
            continue
        numbers = figures(text)
        if (numbers and numbers <= used) or not supported(text, [evidence]):
            continue
        used.update(numbers)
        seen.update((text, evidence))
        angles.append((ANGLE_TYPES[kind], text, evidence))
        if len(angles) == 2:
            break
    return angles


def editorial_label(verdict):
    parts = []
    if (verdict or {}).get("rubric") == "story":
        parts.append("Интересные истории")
    score = (verdict or {}).get("post_score")
    if type(score) in (int, float) and 7 <= score <= 10:
        parts.append("Для поста или видео %g/10" % score)
    return " · ".join(parts)


def item_card(item, verdict=None, breaking=False, draft=False):
    copy = article_copy(item, verdict)
    link = source_link(item.get("url"))
    if not copy or not link:
        return ""
    title, paragraphs = copy
    if (item.get("source") in ("openai_news", "openai_listing")
            and (item.get("extra") or {}).get("announcement")
            and urlsplit(item["url"]).hostname in ("openai.com", "www.openai.com")
            and events.identity(item).startswith(("release:gpt", "bundle:gpt"))):
        link += '\n<a href="https://developers.openai.com/api/docs/guides/latest-model">Гайд по актуальной модели GPT</a>'
    if (item.get("extra") or {}).get("author_article"):
        link += " · " + esc((item.get("published") or "")[:10])
    if (item.get("extra") or {}).get("astra_gallery"):
        link += '\n<a href="https://astra-games.ycombinator.com/">Галерея работ</a>'
    if draft:
        if (verdict or {}).get("review_only"):
            return ""
        hook = None if (item.get("extra") or {}).get("author_article") else (verdict or {}).get("hook_ru")
        if (isinstance(hook, str) and hook.endswith("?") and len(hook) <= 140 and russian_prose(hook)
                and not _PRIVATE.search(hook) and not _CLAIM.search(hook) and not uncertain_event(item)
                and not re.search(r"\d", hook)):
            title = hook
        return "\n\n".join([esc(title), *map(esc, paragraphs), link])
    angles = [label + " · " + esc(text) for label, text, _ in article_angles(item, verdict)]
    if editorial_label(verdict):
        angles.append(editorial_label(verdict))
    return "\n\n".join(["<b>" + esc(title) + "</b>", *map(esc, paragraphs), *angles, "Источник · " + link])


def save_button(nid, prefix=""):
    return {"text":prefix + "Напишу пост", "callback_data":"save|%s" % nid}


def draft_button(nid):
    return {"text":"Черновик", "callback_data":"draft|%d" % nid}


def facts_card(item, verdict):
    if not (item.get("extra") or {}).get("author_article") or not repeat_copy(item, verdict):
        return ""
    link = source_link(item.get("url"))
    if not link:
        return ""
    lines = ["<b>Фрагменты первоисточника</b>", link + " · " + esc((item.get("published") or "")[:10])]
    lines.extend("«" + esc(q) + "»" for q in article_excerpts(item, verdict))
    for label, text, quote in article_angles(item, verdict):
        lines.extend([label + " · " + esc(text), "«" + esc(quote) + "»"])
    return "\n\n".join(lines)


def article_buttons(item, verdict):
    buttons = [] if (verdict or {}).get("review_only") else [draft_button(item["nid"])]
    if (item.get("extra") or {}).get("author_article"):
        buttons.append({"text":"Факты", "callback_data":"facts|%d" % item["nid"]})
    return buttons


def feedback_keyboard(nid, rated=False, item=None, verdict=None):
    votes = [
        {"text": label, "callback_data": "fb|%s|%s" % (code, nid)}
        for code, label in (("g", "👍 Полезно"), ("b", "👎 Мимо"), ("k", "Уже знал"))
    ]
    return {"inline_keyboard": ([] if rated else [votes]) + [[save_button(nid), *article_buttons(item or {"nid":nid}, verdict)]]}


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
    lines = ["<b>Покрытие за 7 дней</b>", "Источник · сюжеты · доставлены любым источником · полезно · уже знал · сохранено"]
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
    lines.insert(1, metrics.timing(store, detail=True))
    for row in metrics.source_events(store):
        lines.append(" · ".join([esc(row[0]), *map(str, row[1:])]))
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
    lines.append(metrics.timing(store))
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
    if cfg.get("ordinary_interval_seconds"):
        lines.append("Проверка обычных новостей каждые %d мин, до %d за скользящие сутки. /digest — по запросу." %
                     (cfg["ordinary_interval_seconds"] // 60, cfg.get("max_per_day", 8)))
        lines.append("Идеи · до %d за сутки. Вечером · до %d сюжетов с %02d:00 UTC+8." %
                     (cfg.get("ideas_per_day", 0), cfg.get("evening_items", 0), cfg.get("evening_hour", 20)))
    elif cfg.get("digest_mode"):
        lines.append("Дайджест: %02d:00 МСК, до %d пунктов. /settings · /coverage" %
                     (cfg.get("digest_hour_msk",19),cfg.get("digest_items",5)))
    if store.kv_get("digest_inflight"):
        lines.append("Подтверждение доставки не получено. Сверь чат: /delivery received или /delivery retry.")
    if store.kv_get("editor_limited_at"):
        lines.append("Сработал лимит запросов или бюджета редактора · " + esc(store.kv_get("editor_limited_at")))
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
