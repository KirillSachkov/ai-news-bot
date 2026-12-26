"""Owner-requested views. Reading a page never reserves or delivers a news item."""
import json
import re
from datetime import datetime, timedelta, timezone
from itertools import islice

from . import pipeline, preferences, render, score
from .store import FEED_TIME, bookmark_key, decode_extra, publication_stamp

PAGE = 3
LOCAL = timezone(timedelta(hours=8))


def date_label(stamp):
    try:
        dt = datetime.fromisoformat((stamp or "").replace("Z", "+00:00"))
        if len(stamp) == 10:
            return dt.strftime("%d.%m.%Y")
        if not dt.tzinfo:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(LOCAL).strftime("%d.%m.%Y %H:%M")
    except (ValueError, OverflowError):
        return ""


def visible(row, cfg, blocked):
    return (row["source"] not in blocked and row.get("status") not in ("signal", "duplicate")
            and not pipeline.restricted(row, cfg) and render.source_link(row.get("url")))


def feed(store, cfg, blocked, anchor, mine):
    pipeline.ensure_verdict_table(store)
    rules = preferences.rules(store)
    since = (datetime.now(timezone.utc) - timedelta(hours=48)).isoformat(timespec="seconds")
    rows = store.db.execute("""
        SELECT nid,source,source_group,title,url,published,discovered,story_id,status,score,summary,extra
        FROM items WHERE %s>=? AND nid<=? ORDER BY %s DESC,nid DESC""" % (FEED_TIME, FEED_TIME), (since, anchor))
    seen = set()
    for raw in rows:
        row = decode_extra(dict(raw))
        age = pipeline.freshness_age(row)
        if age is not None and not -0.25 <= age <= 48:
            continue
        if not visible(row, cfg, blocked):
            continue
        keys = {("item", bookmark_key(row))}
        if row["story_id"]:
            keys.add(("story", row["story_id"]))
        if keys & seen:
            continue
        verdict = pipeline.get_verdict(store, row["nid"]) or {}
        if mine:
            mode = preferences.priority(rules, row)
            if mode == "less" or not (mode or verdict.get("verdict") == "send"
                                      or row["score"] >= cfg.get("min_score", 7)):
                continue
        if verdict.get("title_ru") and render.article_copy(row, verdict):
            row["title"] = verdict["title_ru"]
        seen.update(keys)
        yield row


def angle(row):
    topic = (row["title"] + " " + (row.get("summary") or "")).lower()
    if re.search(r"diariz|transcri|audio|speech|аудио|распознаван\w* речи", topic):
        return "Различает ли модель говорящих? Проверка – сверить реплики и таймкоды в записи с перебиваниями."
    if re.search(r"roll(?:ing|ed)?[ -]?out|adoption|at scale|внедрен", topic):
        return "Что изменилось после внедрения? Проверка – сопоставить долю активных пользователей и время на задачу."
    if re.search(r"eval|benchmar|тест|оценк", topic):
        return "Где метрика скрывает ошибки? Проверка – разобрать три провала на своих примерах."
    if re.search(r"cost|budget|token|pricing|токен|цен[аы]", topic):
        return "Сколько стоит готовый результат? Проверка – посчитать расход с учётом повторных попыток."
    if re.search(r"local|on.device|offline|локальн", topic):
        return "Можно ли обойтись без облака? Проверка – сравнить время и расход памяти на одном устройстве."
    if re.search(r"agent|агент|workflow", topic):
        return "Что можно поручить агенту? Проверка – сравнить время и число ручных правок с обычным процессом."
    if "mcp" in topic:
        return "Что даёт подключение MCP? Проверка – сверить запрошенные права и результат одного вызова."
    if "github.com/" in row["url"]:
        return "Готов ли проект к работе? Проверка – сверить требования, лицензию и открытые ошибки."
    return "Когда стоит менять привычный подход? Проверка – повторить пример автора и сравнить с обычным способом."


def blocked_sources(sources, cfg):
    blocked = set(cfg.get("inactive_owner_sources", ()))
    blocked.update(s["name"] for s in sources if s.get("role") == "reference" or not s.get("enabled", True))
    return blocked


def save(store, sources, cfg, nid):
    if nid < 0:
        item = store.db.execute("SELECT * FROM ideas WHERE id=?", (-nid,)).fetchone()
        row = dict(item) if item else None
    else:
        row = store.item(nid)
    # A new GUID and an old archive button can both carry the original redirect.
    if row:
        resolved = store.db.execute("""
            SELECT i.url FROM article_redirects r JOIN items i ON i.nid=r.nid WHERE r.curl=?
        """, (bookmark_key(row),)).fetchone()
        if resolved:
            row["url"] = resolved[0]
    if not row or not visible(row, cfg, blocked_sources(sources, cfg)):
        return "Материал недоступен"
    adjustments = []
    if cfg.get("learning", True):
        pipeline.ensure_verdict_table(store)
        verdict = pipeline.get_verdict(store, nid) or {}
        terms = score._keyword_hits((row["title"] + " " + (row.get("summary") or "")).lower())
        adjustments = [("source", row["source"], 0.75), ("rubric", verdict.get("rubric"), 0.75)]
        adjustments.extend(("kw", term, 0.45) for term in list(terms)[:8])
    if store.save_for_post(row, adjustments):
        return "Сохранил для поста · /saved"
    return "Уже в /saved"


def page(store, sources, cfg, section, anchor=0, offset=0):
    blocked = blocked_sources(sources, cfg)
    if section == "saved":
        anchor = anchor or store.db.execute("SELECT max(id) FROM bookmarks").fetchone()[0] or 0
        saved = store.db.execute("SELECT snapshot,id FROM bookmarks WHERE hidden=0 AND id<=? ORDER BY id DESC", (anchor,))
        snapshots = (dict(json.loads(r[0]), bookmark=r[1]) for r in saved)
        entries = (row for row in snapshots if visible(row, cfg, blocked))
        lines = ["<b>Напишу пост</b> · UTC+8"]
    elif section in ("ideas", "archive"):
        anchor = anchor or store.db.execute("SELECT max(id) FROM ideas").fetchone()[0] or 0
        query = "SELECT * FROM ideas WHERE id<=?"
        if section == "ideas":
            query += " AND featured=1"
        archive = store.db.execute(query + " ORDER BY published DESC,id DESC", (anchor,))
        entries = (dict(r) for r in archive if visible(dict(r), cfg, blocked))
        name = "Идеи для постов по ИИ" if section == "ideas" else "Весь архив"
        lines = ["<b>%s</b> · по дате публикации, UTC+8" % name]
    else:
        anchor = anchor or store.db.execute("SELECT max(nid) FROM items").fetchone()[0] or 0
        entries = feed(store, cfg, blocked, anchor, section == "mine")
        lines = ["<b>Лента за 48 часов</b> · UTC+8\nЗаголовки источников, включая непроверенные."]
        if section == "mine":
            lines.append("Мои темы · по пожеланиям и оценке редактора или бота")
    rows = list(islice(entries, offset, offset + PAGE + 1))
    buttons = []
    for number, row in enumerate(rows[:PAGE], 1):
        stamp = date_label(publication_stamp(row)) or "найдено " + date_label(row["discovered"])
        if (row.get("extra") or {}).get("freshness_basis") and date_label(row.get("published")):
            stamp += " · найдено " + date_label(row["discovered"])
        if (row.get("extra") or {}).get("freshness_basis") == "interest_growth":
            stamp += " · рост " + date_label(row["extra"]["freshness_at"])
        title = render.esc_clip(" ".join(row["title"].split()), 210)
        link = render.source_link(row["url"])
        if len(link) > 600:
            buttons.append([{"text":"Источник %s" % number, "url":row["url"]}])
            link = "ссылка под списком"
        lines.append("<b>%s. %s</b>\n%s · %s · %s" % (
            number, title, stamp, render.esc_clip(row["source"], 60), link))
        if section == "saved":
            buttons.append([{"text":"%s · Убрать" % number, "callback_data":"remove|%d" % row["bookmark"]}])
        else:
            nid = -row["id"] if "id" in row else row["nid"]
            buttons.append([render.save_button(nid, "%s · " % number)])
        if row.get("nid"):
            pipeline.ensure_verdict_table(store)
            verdict = pipeline.get_verdict(store, row["nid"]) or {}
            if render.editorial_label(verdict):
                lines.append(render.editorial_label(verdict))
            if (row.get("status") == "sent" or verdict.get("verdict") == "send") and render.article_copy(row, verdict):
                buttons[-1].extend(render.article_buttons(row, verdict))
        if "id" in row:
            lines.append("Ракурс · " + angle(row))
    if not rows:
        lines.append("Здесь пока пусто.")
    nav = []
    for label, pos in (("‹ Назад", offset - PAGE), ("Дальше ›", offset + PAGE)):
        if 0 <= pos < offset + len(rows):
            nav.append({"text":label, "callback_data":"page|%s|%d|%d" % (section, anchor, pos)})
    if nav:
        buttons.append(nav)
    if section in ("ideas", "archive"):
        label, target = ("Весь архив", "archive") if section == "ideas" else ("Идеи по ИИ", "ideas")
        buttons.append([{"text":label, "callback_data":"page|%s|%d|0" % (target, anchor)}])
    if section in ("mine", "feed"):
        label, target = ("Все новости", "feed") if section == "mine" else ("Мои темы", "mine")
        buttons.append([{"text":label, "callback_data":"page|%s|%d|0" % (target, anchor)}])
    return "\n\n".join(lines), {"inline_keyboard":buttons}
