"""Scoring: which of the hundreds of daily items deserve the operator's time.

Two jobs:
  1. Estimate how "big" an item is for an AI/tech feed (release, breakthrough,
     new model, major company event) versus routine noise.
  2. Learn from the 👍/👎 feedback and shift future scores accordingly.

The score is deliberately explainable: every point added carries a reason, and
`explain()` can print them, so a wrong ranking can be debugged instead of
guessed at.
"""

from __future__ import annotations

import json
import math
import re
from datetime import datetime, timezone

# --- what counts as a big, must-not-miss event ------------------------------- #
RELEASE_TERMS = {
    "released": 1.2, "release": 1.0, "launch": 1.0, "launches": 1.0,
    "announces": 1.1, "announced": 1.0, "introduces": 0.9, "unveils": 0.9,
    "open-source": 1.3, "open source": 1.3, "open-weights": 1.4, "weights": 0.9,
    "now available": 0.9, "general availability": 1.0, "ships": 0.9,
    "benchmark": 0.6, "sota": 1.0, "state of the art": 1.0,
    "breakthrough": 1.5, "first ever": 1.2, "record": 0.7,
    "acquires": 1.2, "acquisition": 1.1, "raises": 0.8, "funding": 0.7,
    "valuation": 0.8, "ipo": 0.9, "partnership": 0.6,
}

ENTITY_TERMS = {
    "openai": 1.0, "anthropic": 1.0, "deepmind": 1.0, "google": 0.7,
    "meta": 0.7, "microsoft": 0.7, "nvidia": 0.9, "apple": 0.6, "amazon": 0.6,
    "xai": 0.9, "grok": 0.9, "gemini": 0.9, "claude": 1.0, "gpt": 1.0,
    "llama": 0.9, "qwen": 0.9, "deepseek": 1.1, "mistral": 0.8, "cohere": 0.5,
    "stability ai": 0.6, "midjourney": 0.6, "runway": 0.5, "sora": 0.8,
    "hugging face": 0.8, "huggingface": 0.8, "ollama": 0.7, "vllm": 0.7,
    "transformer": 0.4, "diffusion": 0.6, "rag": 0.4, "agent": 0.5,
    "agi": 0.9, "superintelligence": 0.9,
}

TOPIC_TERMS = {
    "ai": 0.35, "artificial intelligence": 0.6, "machine learning": 0.5,
    "neural": 0.4, "llm": 0.6, "large language model": 0.7, "model": 0.25,
    "inference": 0.4, "training": 0.3, "fine-tune": 0.4, "quantization": 0.4,
    "gpu": 0.4, "cuda": 0.4, "dataset": 0.3, "context window": 0.4,
    "multimodal": 0.5, "reasoning": 0.5, "robotics": 0.4, "chip": 0.4,
    "vulnerability": 0.5, "security": 0.25, "regulation": 0.4, "eu ai act": 0.6,
    "нейросет": 0.5, "искусственный интеллект": 0.6, "модель": 0.3,
    "релиз": 0.6, "обучени": 0.3, "инференс": 0.4,
}

# Topic vocabulary alone admits surveys, price commentary and routine papers.
# Require a concrete event as well. The editor decides its significance.
EVENT_TERMS = {
    "cryptography": (
        r"cryptograph|cryptanaly|encryption|криптограф|криптоанал|шифрован",
        r"incident review|review group|cryptanalytic advance|breakthrough|standardiz|standardis|"
        r"breaks?|broken|broke|взлом|стандарт|создал|прорыв"),
    "mathematics": (
        r"mathematic|conjecture|hypothesis|theorem|proof assistant|математ|гипотез|теорем",
        r"decades.old|centur(?:y|ies)|long.standing|first (?:proof|formal)|disprov|"
        r"(?:prove[ds]?|solv\w*) .{0,35}(?:conjecture|open problem)|"
        r"proof of (?:the |an? )?(?:extended )?riemann hypothesis|formaliz(?:ed|ation) in lean|"
        r"доказал|доказательство гипотезы|опроверг|решил.{0,25}задач|впервые"),
    "security": (
        r"supply.chain|breach|hackers? broke into|compromis|ransomware|security incident|signing key|"
        r"взлом|утечк|компрометац|кибератак|хакер",
        r"million|customer data|customer records|confirm|disclos|revoke|stolen|incident report|"
        r"cloud.{0,32}platform|(?:зарази|похити)ли.{0,15}\d+|миллион|пользовател|подтверд|отозва|пострадал"),
}
_EVENT_PATTERNS = {name: (re.compile(subject, re.I), re.compile(event, re.I))
                   for name, (subject, event) in EVENT_TERMS.items()}
_SPECULATION = re.compile(r"rumou?r|unconfirmed|speculation|speculate[ds]?|no public evidence|reportedly|"
                          r"слух|предполож|нет подтвержд|не подтвержд", re.I)
_CIPHER_CLAIM = re.compile(r"(?:breaks?|broken|broke|crack(?:ed|s)?|взлом\w*)"
                           r".{0,35}(?:encryption|RSA\b|AES\b|шифрован)|"
                           r"(?:encryption|RSA\b|AES\b|шифрован).{0,30}(?:\bbroken\b|cracked|взломан)", re.I)


_PARODY = re.compile(r"\b(?:parody|satire|april fools?)\b|пароди|первоапрель|review group review group", re.I)
_GUIDE = re.compile(r"^(?:how to |a guide to |a survey of |tutorial[: ]|как (?:защитить|взломать)|инструкция)", re.I)


def parody(title):
    return bool(_PARODY.search(title))


def event_topic(item):
    if _GUIDE.search(item.get("title") or "") or parody(item.get("title") or ""):
        return None
    text = (item.get("title") or "") + " " + (item.get("summary") or "")[:800]
    return next((name for name, (subject, event) in _EVENT_PATTERNS.items()
                 if subject.search(text) and event.search(text)), None)


def uncertain_event(item):
    text = (item.get("title") or "") + " " + (item.get("summary") or "")
    return bool(_SPECULATION.search(text) or _CIPHER_CLAIM.search(text))


_MODEL_MAKER = r"(?:anthropic|openai|deepmind|google|meta|xai|deepseek|mistral|alibaba)"
_MODEL_FAMILY = r"(?:claude|gpt|gemini|llama|grok|qwen)"
_CHANGE_VERB = (r"(?:delays?|delayed|pauses?|paused|postpones?|postponed|halts?|halted|"
                r"resumes?|resumed|cancels?|cancelled|canceled|"
                r"перен[её]с\w*|отложил\w*|приостановил\w*|возобновил\w*|отменил\w*)")
_MODEL_VERSION = r"[- ]\d+(?:\.\d+)*"
_MODEL_EDITION = r"[- ](?:opus|sonnet|haiku|pro|flash|ultra|nano|mini|max)"
_MODEL_LABEL = (rf"{_MODEL_FAMILY}(?:(?:{_MODEL_VERSION})(?:{_MODEL_EDITION})?|"
                rf"(?:{_MODEL_EDITION})(?:{_MODEL_VERSION})?)?")
_MODEL = rf"(?:models?|модел\w*(?:\s+{_MODEL_LABEL})?|{_MODEL_LABEL})"
_STAGE = r"(?:pre-?training|training|launch(?:es)?|releases?|rollout|(?:предобучени|обучени|релиз|выпуск|запуск)\w*)"
_MODIFIERS = r"(?:(?:the|its|our|of|on|for|next(?:-generation)?|frontier|flagship|new|ai|нов\w*|сво\w*)\s+)*"
_SCHEDULE_OBJECT = rf"{_MODIFIERS}(?:{_STAGE}\s+{_MODIFIERS}{_MODEL}|{_MODEL}\s+{_STAGE})"
# A following noun can change what was actually postponed ("model release notes").
_OBJECT_END = (r"(?=$|[^\w\s]|\s+(?:by|until|to|for|after|over|as|following|amid|while|and|"
               r"citing|again|indefinitely|from|because|на|до|после|из-за|ради|в|и)\b)")
_ACTIVE_CHANGE = re.compile(
    rf"\b{_MODEL_MAKER}\s+(?:(?:says|said|confirms|confirmed)\s+it\s+)?(?:has\s+)?"
    rf"[\"“‘']?{_CHANGE_VERB}\s+{_SCHEDULE_OBJECT}\b{_OBJECT_END}", re.I)
_PASSIVE_CHANGE = re.compile(
    rf"\b(?:(?P<maker>{_MODEL_MAKER})(?:['’]s)?\s+)?(?P<object>{_SCHEDULE_OBJECT})\s+"
    rf"(?:(?:is|was|has been)\s+)?{_CHANGE_VERB}\b{_OBJECT_END}", re.I)
_NAMED_MODEL = re.compile(rf"\b{_MODEL_FAMILY}\b", re.I)
_TENTATIVE_SCHEDULE = re.compile(
    r"\?|\b(?:might|could|would|should|if|denies|denied|considering|not|never)\b|"
    r"\b(?:может|могут|якобы|если|не|опроверг\w*)\b", re.I)


def model_schedule_report(item):
    """A reported change to a major lab's training or release timetable."""
    title = item.get("title") or ""
    attributed = item.get("source_group") in {"media", "ai_lab", "ru"}
    if item.get("source") in {"gnews_ai_en", "gnews_ai_ru"}:
        title, separator, publisher = title.rpartition(" - ")
        attributed = bool(separator and publisher.strip())
    if (not attributed or uncertain_event(item) or _TENTATIVE_SCHEDULE.search(title)
            or _GUIDE.search(title) or _PARODY.search(title)):
        return False
    if _ACTIVE_CHANGE.search(title):
        return True
    passive = _PASSIVE_CHANGE.search(title)
    return bool(passive and (passive["maker"] or _NAMED_MODEL.search(passive["object"])))


# --- what to suppress -------------------------------------------------------- #
NOISE_PATTERNS = (
    (re.compile(r"\berid\b|реклама|рекламн|advertis|sponsored|партн[её]рский материал", re.I), 4.0),
    (re.compile(r"\bваканси|hiring|we're hiring|job opening|должност", re.I), 3.0),
    (re.compile(r"\bвебинар|webinar|подкаст|podcast episode|вебинар", re.I), 1.2),
    (re.compile(r"^(мем|шутк|юмор)|😂|😭|🗿", re.I), 1.5),
    (re.compile(r"\bскидк|промокод|распродаж|discount|coupon", re.I), 3.0),
)

_HAS_LATIN = re.compile(r"[A-Za-z]")
_HAS_CYRILLIC = re.compile(r"[А-Яа-яЁё]")


def _interest_hits(text, terms):
    """Plain case-insensitive substring matches.

    Deliberately not regex: these lists are meant to be edited by hand in
    config.json, and a stray character in a regex would silently stop matching
    instead of failing loudly. Substrings also handle Russian stems well -
    "ракет" catches ракета, ракеты, ракетных.
    """
    return [t for t in terms if t and t in text]


def age_basis(item, now):
    """When the age of an item starts counting.

    A calendar date found on that same UTC day gives no hour. Midnight would
    expire every afternoon announcement on arrival, so the first observation
    counts instead. Author essays keep their own longer calendar window.
    """
    published = item.get("published")
    extra = item.get("extra") or {}
    if published and extra.get("date_precision") == "day" and not extra.get("author_article"):
        found = item.get("discovered") or now.isoformat()
        if found[:10] == published[:10]:
            return found
    return published


def _age_hours(published):
    if not published:
        return 6.0
    try:
        stamp = datetime.fromisoformat(published.replace("Z", "+00:00"))
    except ValueError:
        return 6.0
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    delta = (datetime.now(timezone.utc) - stamp).total_seconds() / 3600.0
    if delta < 0:
        return 0.0
    return delta


def _keyword_hits(text):
    hits = {}
    for table in (RELEASE_TERMS, ENTITY_TERMS, TOPIC_TERMS):
        for term, weight in table.items():
            if term in text:
                hits[term] = weight
    return hits


def score_item(item, source_cfg, weights, learning=True, cfg=None):
    """Return (score, reasons, keyword_list)."""
    title = (item.get("title") or "")
    summary = (item.get("summary") or "")
    text = ("%s %s" % (title, summary)).lower()
    reasons = []
    keywords = []
    score = 0.0

    base_weight = float(source_cfg.get("weight", 1.0))
    score += base_weight
    reasons.append("source weight +%.2f" % base_weight)

    # Freshness is continuous and goes negative. The previous curve flattened to
    # zero at 24h and only punished past 72h, so a one-day-old item and a
    # two-day-old one ranked identically - which is exactly how stale news got
    # through. Now every hour costs something: +2.0 fresh, 0 at 12h, -2.0 at a
    # day, floored at -4.0.
    extra = item.get("extra") or {}
    if isinstance(extra, str):
        try:
            extra = json.loads(extra)
        except ValueError:
            extra = {}
    if not isinstance(extra, dict):
        extra = {}
    age = _age_hours(extra.get("freshness_at") or age_basis(
        dict(item, extra=extra), datetime.now(timezone.utc)))
    window = float(extra.get("max_age_hours") or source_cfg.get("freshness_hours") or 12)
    freshness = max(-4.0, min(2.0, 2.0 - (age / max(6, window/2))))
    score += freshness
    reasons.append("freshness(%.1fh) %+.2f" % (age, freshness))
    if not item.get("published"):
        reasons.append("undated (age assumed)")

    # signal terms, with the title weighted double
    title_hits = _keyword_hits(title.lower())
    body_hits = _keyword_hits(text)
    for term, weight in body_hits.items():
        contribution = weight + (weight if term in title_hits else 0.0)
        score += contribution
        keywords.append(term)
        reasons.append("term '%s' +%.2f" % (term, contribution))

    topic = event_topic(item)
    if topic:
        score += 2.5
        keywords.append(topic)
        reasons.append("event %s +2.50" % topic)

    # engagement from community sources
    extra = item.get("extra") or {}
    if isinstance(extra, str):
        try:
            extra = json.loads(extra)
        except ValueError:
            extra = {}
    if not isinstance(extra, dict):
        extra = {}
    points = 0
    for key in ("points", "upvotes", "likes", "score"):
        try:
            points = max(points, int(extra.get(key) or 0))
        except (TypeError, ValueError):
            pass
    if points:
        bump = min(2.5, math.log10(points + 1) * 1.6)
        score += bump
        reasons.append("engagement(%s) +%.2f" % (points, bump))

    # Russian-language sources are legitimate but should not dominate an
    # English-first AI feed unless they are the only carrier of the news.
    if _HAS_CYRILLIC.search(title) and not _HAS_LATIN.search(title):
        score -= 0.4
        reasons.append("ru-only title -0.40")

    if extra.get("author_article") and practical_idea(item):
        score += 2
        reasons.append("author analysis +2.00")
    if (re.search(r"\bfunding\b|raises? \$|valuation|investment round|инвестиц|раунд финансирован", title, re.I)
            or (re.search(r"\bcve-|vulnerabilit|уязвимост|oss scanner|сканер уязвимост", title, re.I)
                and not re.search(r"millions?|миллион|actively exploited|in the wild|breach|утечк|"
                                  r"массов|срочно обнов|data loss|revok", text, re.I))):
        score -= 4
        reasons.append("funding or limited impact -4.00")

    # noise penalties
    for pattern, penalty in NOISE_PATTERNS:
        if pattern.search(title) or pattern.search(summary):
            score -= penalty
            reasons.append("noise '%s' -%.2f" % (pattern.pattern[:24], penalty))

    # A research-paper dump scores high on topic words alone; without a named
    # lab, model or release it is usually not a headline for this feed.
    group = (item.get("source_group") or source_cfg.get("group") or "")
    if group == "research":
        has_entity = any(term in text for term in ENTITY_TERMS)
        has_event = any(term in text for term in RELEASE_TERMS)
        if not has_entity and not has_event:
            score -= 1.5
            reasons.append("research without entity/event -1.50")

    if extra.get("is_ad"):
        score -= 4.0
        reasons.append("telegram ad marker -4.00")

    # The reader's own interest profile, editable in config.json. This is the
    # cheap pre-filter: it keeps subjects the reader does not want from eating
    # the LLM budget at all. The model applies the same profile with nuance.
    interests = (cfg or {}).get("interests") or {}
    suppressed = _interest_hits(text, [t.lower() for t in interests.get("suppress") or []])
    if suppressed:
        penalty = float(interests.get("suppress_penalty", 3.0))
        score -= penalty
        reasons.append("off-topic '%s' -%.2f" % (suppressed[0], penalty))
    boosted = _interest_hits(text, [t.lower() for t in interests.get("boost") or []])
    if boosted:
        bonus = float(interests.get("boost_bonus", 0.8))
        score += bonus
        reasons.append("on-topic '%s' +%.2f" % (boosted[0], bonus))

    # learned adjustments
    if learning and weights:
        src_values = weights.get("source", {})
        if item.get("source") in src_values:
            delta = src_values[item["source"]][0]
            score += delta
            reasons.append("learned source %+.2f" % delta)
        score += weights.get("late", {}).get(item.get("source"), (0, 0))[0]
        kw_values = weights.get("kw", {})
        for term in keywords:
            if term in kw_values:
                delta = kw_values[term][0]
                score += delta
                reasons.append("learned term '%s' %+.2f" % (term, delta))

    return score, reasons, keywords


def is_breaking(score, item, cfg, weights):
    """Big-event override: worth interrupting the hourly budget for.

    Requires both a high score and an actual event word in the title, plus at
    least one AI/tech entity or topic term - otherwise a "Hitachi launches a
    heat pump" headline from a general feed would steal a breaking slot.
    """
    threshold = float(cfg.get("breaking_score", 7.0))
    if score < threshold:
        return False
    title = (item.get("title") or "").lower()
    has_event = False
    for term in ("released", "release", "launch", "announces", "announced",
                 "open-source", "open source", "unveils", "breakthrough",
                 "acquires", "ships", "now available", "general availability",
                 "выпустил", "представил", "анонсировал"):
        if term in title:
            has_event = True
            break
    if not has_event:
        return False
    combined = "%s %s" % (title, (item.get("summary") or "").lower())
    for term in ENTITY_TERMS:
        if term in combined:
            return True
    for term in ("ai", "llm", "model", "neural", "gpt", "нейросет"):
        if term in combined:
            return True
    return False


def explain(item, source_cfg, weights, cfg=None):
    score, reasons, keywords = score_item(item, source_cfg, weights, cfg=cfg)
    lines = ["%s" % item.get("title", "")[:100]]
    for reason in reasons:
        lines.append("    %s" % reason)
    lines.append("    = %.2f" % score)
    return "\n".join(lines)


def developer_guide(item):
    title = item.get("title") or ""
    return (not uncertain_event(item) and practical_idea(item)
            and bool(re.search(r"\b(?:guide|cookbook tutorial|how to|tutorial|walkthrough|гайд|руководство)\b",
                               title, re.I)))


def market_roundup(item):
    return item.get("source") == "gnews_ai_en" and bool(re.search(
        r"\b(?:stocks?|stock market|price targets?|analyst ratings?|shares (?:rise|fall|jump|drop)|"
        r"nasdaq|nyse|earnings|market cap)\b", item.get("title") or "", re.I))


def specialized_launch(item):
    """Media reports compete for ordinary assessment, never the official reserve."""
    title = item.get("title") or ""
    return (item.get("source_group") in ("media", "ai_lab", "product") and not uncertain_event(item)
            and bool(re.search(r"\b(?:unveils?|launches|releases|introduces|introducing|ships)\s+"
                               r"(?:[\w.-]+[-‑][\w.-]+)\b", title, re.I))
            and bool(re.search(r"\bmodels?\b", title, re.I))
            and bool(re.search(r"\b(?:images?|video|audio|animation|code|coding|multimodal)\b", title, re.I)))


_PRERELEASE = re.compile(r"\b(?:alpha|nightly|canary|rc)\d*\b|\bv?\d+\.\d+\.\d+$", re.I)


def practical_idea(item):
    """Default archive filter only. The full archive remains available."""
    title = item["title"]
    if _PRERELEASE.search(title) or re.search(r"\bhiring\b|ваканси", title, re.I):
        return False
    return story_pitch(item) or bool(re.search(
        r"\b(?:ai|llms?|mcp|agents?|agentic|gpt|gemini|claude|codex|cursor|ollama|rag|"
        r"openai|anthropic|local models?|inference|prompt\w*|evals?|context window|"
        r"ии|агент\w*|нейросет\w*|промпт\w*|контекст\w*|локальн\w* модел\w*)\b",
        title + " " + (item.get("summary") or "")[:700], re.I))


def promotion(item):
    """Exclude explicit pitches. A contest needs actual published examples."""
    title = item.get("title") or ""
    text = title + " " + (item.get("summary") or "")[:1200]
    if ((item.get("extra") or {}).get("is_ad")
            or re.search(r"\berid\s*[:=]|\bпартн[её]рский материал\b", text, re.I)
            or re.search(r"^\W*(?:реклама|sponsored|advertisement|промокод|вакансия|скидк\w* на|купон на)\b|"
                         r"\b(?:we(?:'re| are) hiring|job opening|use coupon)\b", title, re.I)):
        return True
    if re.search(r"\b(?:compete for|win \$|enter (?:the |our )?contest|участвуй\w* в конкурсе|"
                 r"розыгрыш призов|конкурс на лучший|выиграй\w* приз)", title, re.I):
        return not re.search(r"\b(?:gallery of|winning entries|submissions gallery|галере\w* (?:работ|проектов)|"
                             r"работы (?:участников|победителей))\b", text, re.I)
    return False


_AI_SUBJECT = re.compile(
    r"\b(?:ai|artificial intelligence|llms?|gpt|gemini|claude|codex|chatgpt|openai|anthropic|"
    r"opencode|agent skills?|skills\.sh|роботы|robots?|humanoids?|гуманоид\w*|"
    r"opus \d|sonnet \d|нейросет\w*|ии|искусственн\w* интеллект\w*|алис[ау] (?:ai|научил\w*))\b", re.I)


def ai_subject(item):
    return bool(_AI_SUBJECT.search(item["title"] + " " + (item.get("summary") or "")[:1200]))


# Require both context and action. This signal is only for assessment, never
# confirmation or urgency. Keep it independent of the regular news score.
_CASES = (
    (r"opencode|codex|claude code|cursor", r"programming language|язык программирования|desktop client|десктопн\w* клиент"),
    (r"constitution|system prompt|конституци|системн\w* промпт",
     r"updat|revis|rewrit|chang|обновил|изменил|переписал"),
    (r"creator|maintainer|создател|разработчик.{0,30}(?:рассказал|показал)", r"how .{0,30}uses?|workflow|tips|при[её]м|как .{0,30}работа"),
    (r"streamer|artist|filmmaker|стример|художник|режисс[её]р", r"clon|recreat|built|скопировал|воссоздал|снял"),
    (r"\bskills?\b|plugins?|скилл|плагин", r"malicious|malware|steal|вредонос|крадут|похища"),
    (r"open[ -]sourc|released?.{0,24}kit|открыл\w* код|выложил\w* на github",
     r"esp32|raspberry pi|hardware|robot|робот|микроконтроллер"),
    (r"\brobots?\b|humanoid|\bробот[а-я]*\b|гуманоид", r"\blearns?\b|learned|demonstrat|научил|показал|обучил"),
    (r"usage limits?|rate limits?|quotas?|лимит|квот",
     r"doubl|increas|reduc|rais(?:ed|es)|restored|удвоил|поднял|увеличил|снизил|восстановил"),
    (r"student|teenager|high school|schoolboy|schoolgirl|1[0-9]-year-old|школьни|подрост|студент",
     r"built|created|developed|launched|проект|создал|сделал|разработал"),
    (r"engineer|developer|programmer|инженер|разработчик|программист",
     r"franchise|quit|left .{0,30} to|career change|сменил|уволил|уш[её]л|занял"),
    (r"(?:safety|research|безопасност|исследован)", r"staff shortage|can.t hire|talent shortage|дефицит|нехватк"),
    (r"\bdemos?\b|experimen|simulat|инсцениров|демонстрац|эксперимент",
     r"\btest|compared|built|провер|сравн|испытал|показал"),
    (r"contest|compete|конкурс", r"gallery|winning entries|галере|работы участник"),
    (r"browser|браузер", r"control|automat|agent|управл|агент|выполня"),
    (r"tokens?|токен|effort|max out", r"cost|usage|compar|vs\b|consum|расход|сравн|стоимост"),
    (r"codex|claude|chatgpt", r"(?:reset|сброс|обнули).{0,30}(?:limit|лимит)|(?:limit|лимит).{0,30}(?:reset|сброс)"),
    (r"podcast (?:with|episode)|interview with|подкаст с|интервью с", r"claude code|codex|chatgpt|openai|anthropic"),
)
_CASE_PATTERNS = [(re.compile(subject, re.I), re.compile(action, re.I)) for subject, action in _CASES]


def story_pitch(item):
    if (_PRERELEASE.search(item["title"]) or not ai_subject(item) or uncertain_event(item)
            or parody(item["title"]) or promotion(item)):
        return False
    text = item["title"] + " " + (item.get("summary") or "")[:750]
    return any(subject.search(text) and action.search(text) for subject, action in _CASE_PATTERNS)
