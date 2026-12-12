"""Conservative headline identities for releases and their follow-ups."""
import re

from .score import uncertain_event

_DASH = str.maketrans("‐‑‒–—−", "------")
_MODEL = re.compile(
    r"\b(?:gpt|gemini|claude|llama|grok|qwen|deepseek|glm|mistral)"
    r"(?:[ -](?:opus|sonnet|haiku|fable|mythos|small|large))?[ -]?v?\d+(?:\.\d+)*(?:[a-z])?"
    r"(?:[ -](?:astra|sol|pro|flash|lite|mini|nano|max|ultra|codex|thinking|instant|preview|"
    r"opus|sonnet|haiku|turbo|plus|\d+b)){0,4}\b|\bclaude[ -](?:fable|mythos)(?: preview)?\b", re.I)
_ANNOUNCE = re.compile(
    r"\b(?:introducing|introduces?|unveils?|announces?|launches|launched|releases|released|"
    r"ships|debuts?|meet|вышла?|выпустил[аи]?|представил[аи]?|выкатил[аи]?)\s+"
    r"(?:(?:our|the|new|model|модель|новую)\s+)*$", re.I)
_CAUTION = re.compile(r"\?|\b(?:may|might|could|would|if|will|not|never|denies|expected|leaks?|"
                      r"soon|next year|delayed|planned|plans to|parody|satire|возможно|может|не|якобы)\b", re.I)
_FOLLOWUP = re.compile(r"\b(?:how to|guide|tutorial|review|explained|benchmark|comparison|"
                        r"outage|incident|disruption|degraded|resolved|errors|postmortem|"
                        r"как|обзор|инструкци\w*|сбой|восстанов\w*)\b", re.I)


_ACCESS = re.compile(
    r"\b(?:(?:increas(?:e[sd]?|ing)|rais(?:e[sd]?|ing)|doubl(?:e[sd]?|ing)|reduc(?:e[sd]?|ing)|"
    r"lower(?:ed|s)?|higher|new|updat(?:e[sd]?|ing)) (?:\w+ ){0,4}(?:limits?|quotas?)|"
    r"(?:limits?|quotas?) (?:are |have been )?(?:increased|raised|doubled|reduced|lowered|updated)|"
    r"now available (?:for|to|on|in)|(?:expands?|expanded|opens?|opened|extends?|extended) access to|"
    r"доступн\w* (?:всем|для)|(?:повысил\w*|снизил\w*|увеличил\w*) лимит\w*)\b", re.I)


def identity(item):
    """Typed keys never participate in loose entity or word-set matching."""
    title = " ".join((item.get("title") or "").translate(_DASH).split())
    model = _MODEL.search(title)
    access = _ACCESS.search(title)
    if not (model or access or re.search(r"\b(outage|incident|disruption|degraded|resolved|сбой)\b", title, re.I)):
        return ""
    if _FOLLOWUP.search(title):
        return "followup:" + title.casefold()
    if uncertain_event(item) or _CAUTION.search(title):
        return "tentative:" + title.casefold()
    if access:
        return "access:" + title.casefold()
    if not model:
        return ""
    before, after = title[:model.start()], title[model.end():]
    other = _MODEL.search(after)
    if other and _ANNOUNCE.search(before) and after[:other.start()].strip() in ("and", "&", "и", ","):
        return "bundle:" + title.casefold()
    if ((_ANNOUNCE.search(before) or not before.strip())
            and re.match(r"^(?:$|[:,!]|\s+(?:with|to|is here|launches|released|for|from|с|от)\b|\s+- )",
                         after, re.I)):
        return "release:" + model.group().casefold().replace("-", " ")
    if re.search(r"\b(?:for|для)\s+$", before, re.I):
        return ""
    return "related:" + title.casefold()


def official_copy(item, source):
    """Only direct, dated publisher announcements can supply a free card."""
    from urllib.parse import urlsplit
    if not (source.get("official") and source.get("type") in ("rss", "listing") and item.get("published")):
        return None
    try:
        feed = urlsplit(source.get("url") or "")
        link = urlsplit(item.get("url") or "")
    except ValueError:
        return None
    if (link.scheme != "https" or not link.hostname or link.username
            or link.hostname.removeprefix("www.") != (feed.hostname or "").removeprefix("www.")):
        return None
    title = " ".join((item.get("title") or "").translate(_DASH).split())
    if len(title) > 180 or len(title.split()) > 25 or re.search(r"https?://|[<>]|\.\.\.|…", title):
        return None
    kind = identity(item).partition(":")[0]
    if kind == "access":
        if re.search(r"\b(?:limits?|quotas?|лимит\w*)\b", title, re.I):
            headline = "Объявлены новые лимиты использования"
        else:
            headline = "Изменились условия доступа"
    elif kind in ("release", "bundle"):
        model = _MODEL.search(title)
        if not (_ANNOUNCE.search(title[:model.start()]) or
                re.match(r" (?:is here|released|launches)\b", title[model.end():], re.I)):
            return None
        headline = ("Представлена новая модель " if kind == "release" else "Представлены новые модели ") + (
            model.group() if kind == "release" else " и ".join(m.group() for m in _MODEL.finditer(title)))
    else:
        return None
    return [headline, "На сайте %s опубликован анонс «%s»." % (link.hostname, title)]
