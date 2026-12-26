"""Conservative headline identities for releases and their follow-ups."""
import re
from datetime import date, timedelta

from .score import uncertain_event, parody

_DASH = str.maketrans("‐‑‒–—−", "------")
_MODEL = re.compile(
    r"\b(?:gpt|gemini|claude|llama|grok|qwen|deepseek(?:[ -]r)?|kimi[ -]k|minimax[ -]m|glm|mistral|nano banana)"
    r"(?:[ -](?:opus|sonnet|haiku|fable|mythos|small|large|live))?[ -]?v?\d+(?:\.\d+)*(?:[a-z])?"
    r"(?:[ -](?:astra|sol|neon|pro|flash|lite|mini|nano|max|ultra|codex|thinking|instant|preview|"
    r"opus|sonnet|haiku|turbo|plus|code|cyber|\d+b|a\d+b)){0,4}(?:-\d{4}(?:\d{4})?)?\b|\bclaude[ -](?:fable|mythos)(?: preview)?\b"
    r"|\b(?:opus|sonnet|haiku) [4-9]\.\d+\b|\bgpt[ -]ada\b"
    r"|\bgemini helium(?: for cyber)?\b", re.I)
_ANNOUNCE = re.compile(
    r"\b(?:introducing|introduces?|unveils?|announces?|launches|launched|releases|released|"
    r"ships|debuts?|meet|вышла?|выпустил[аи]?|представил[аи]?|выкатил[аи]?)\s+"
    r"(?:(?:our|the|new|model|модель|новую|сверхбыстрая|нейросеть)\s+)*$", re.I)
_CAUTION = re.compile(r"\?|\b(?:may|might|could|would|if|will|not|never|denies|expected|leaks?|"
                      r"soon|next year|delayed|planned|plans to|speculative|parody|satire|возможно|может|не|якобы)\b", re.I)
_FOLLOWUP = re.compile(r"\b(?:how to|guide|tutorial|review|explained|training course|benchmark|comparison|"
                        r"outage|incident|disruption|degraded|resolved|errors|postmortem|"
                        r"как|обзор|инструкци\w*|сбой|восстанов\w*)\b", re.I)


_ACCESS = re.compile(
    r"\b(?:(?:increas(?:e[sd]?|ing)|rais(?:e[sd]?|ing)|doubl(?:e[sd]?|ing)|reduc(?:e[sd]?|ing)|"
    r"lower(?:ed|s)?|higher|new|updat(?:e[sd]?|ing)) (?:\w+ ){0,4}(?:limits?|quotas?)|"
    r"(?:limits?|quotas?) (?:are |have been )?(?:increased|raised|doubled|reduced|lowered|updated)|"
    r"now available (?:for|to|on|in)|(?:expands?|expanded|opens?|opened|extends?|extended) access to|"
    r"доступн\w* (?:всем|для)|(?:повысил\w*|снизил\w*|увеличил\w*) лимит\w*)\b", re.I)


def _model_key(name):
    key = re.sub(r"[ -]", "", re.sub(r"(?<=\d)[ -](?=\d)", "_", name.casefold()))
    return "claude" + key if key.startswith(("opus", "sonnet", "haiku")) else key


_PAIR = re.compile(r"\s*(?:(?:, )?(?:and|и|&)|,)\s+(.+)$", re.I)
_VARIANT = re.compile(r"(gpt[ -]?\d+(?:\.\d+)*)[ -](mini|nano|astra|sol)", re.I)


def model_keys(title):
    """Only explicit model names and versions, without surrounding prose."""
    return {_model_key(match.group()) for match in _MODEL.finditer(normalized_title(title))}


def _bundle_names(model, after):
    """Parse explicit lists and known shorthand pairs. Never treat arbitrary prose as a model."""
    editions = re.split(r":|\.\s|\s+-\s|,\s+(?:calling|priced|debuts?)\b|\s+\(|\s+(?:for|with|для)\b|\s+at\b(?=.*\bpric)",
                        after, maxsplit=1, flags=re.I)[0]
    pair = _PAIR.fullmatch(editions.rstrip(".! "))
    if not pair:
        return ()
    name, other = model.group(), pair.group(1)
    names = [name]
    while candidate := _MODEL.match(other):
        names.append(candidate.group())
        rest = other[candidate.end():]
        if not rest:
            return names
        pair = _PAIR.fullmatch(rest)
        if not pair:
            return ()
        other = pair.group(1)
    if len(names) > 1:
        return ()
    variant = _VARIANT.fullmatch(name)
    if variant and {variant.group(2).casefold(), other.casefold()} in ({"mini", "nano"}, {"astra", "sol"}):
        return name, variant.group(1) + " " + other
    if re.fullmatch(r"claude (?:fable|mythos)", name, re.I) and re.fullmatch(
            r"(?:mythos|fable) \d+(?:\.\d+)*", other, re.I):
        return name, "Claude " + other
    return ()


def normalized_title(title):
    return " ".join((title or "").translate(_DASH).split())


def identity(item):
    """Typed keys never participate in loose entity or word-set matching."""
    title = normalized_title(item.get("title"))
    change = quota_change(item)
    if change:
        if not change["reset"]:
            return "access:" + title.casefold().rstrip(".!")
        prefix = "reset:again:" if repeated_reset(change, item) else "reset:"
        if general_reset(change):
            return prefix + (change["before"] or change["after"]).casefold()
        return prefix + title.casefold().rstrip(".!")
    model = _MODEL.search(title)
    access = _ACCESS.search(title)
    if not (model or access or re.search(r"\b(outage|incident|disruption|degraded|resolved|сбой)\b", title, re.I)):
        return feature_identity(title) if feature_report(item) else ""
    # A comparison inside the announcement can describe the new model.
    context = title
    if model and _ANNOUNCE.search(title[:model.start()]):
        context = re.sub(r"\b(?:benchmark(?= gains\b)|как(?= (?:Claude|GPT|Gemini)\b))", "", title, flags=re.I)
    if _FOLLOWUP.search(context):
        return "followup:" + title.casefold()
    if uncertain_event(item) or parody(title) or _CAUTION.search(title):
        return "tentative:" + title.casefold()
    if access:
        availability = _MODEL.sub(lambda match: _model_key(match.group()), title.casefold())
        return "access:" + availability.replace(" is now available ", " now available ").rstrip(".!")
    if not model:
        return ""
    before, after = title[:model.start()], title[model.end():]
    if not re.search(r"\b(?:for|для)\s+$", before, re.I) and re.search(
            r"\b(?:third[ -]party|quantization|gguf|fine[ -]?tune[ds]?|квантизаци\w*)\b", title, re.I):
        return "followup:" + title.casefold()
    if (not before and re.fullmatch(r" (?:open )?weights (?:are out|released)[.!]?", after, re.I)
            or _ANNOUNCE.search(before) and re.fullmatch(r" (?:open )?weights[.!]?", after, re.I)):
        return "release:" + _model_key(model.group()) + ":weights"
    if not before and re.fullmatch(r" (?:is out[.!]?|Update|Release)", after, re.I):
        return "release:" + _model_key(model.group())
    names = _bundle_names(model, after)
    if names and _ANNOUNCE.search(before):
        return "bundle:" + "+".join(sorted(_model_key(name) for name in names))
    if _MODEL.search(after) and _PAIR.fullmatch(after):
        return "related:" + title.casefold()
    if model.group().casefold().startswith("nano banana ") and re.fullmatch(
            r" and a (?:fresh )?new image experience[.!]?", after, re.I):
        after = ""
    if ((_ANNOUNCE.search(before) or not before.strip())
            and re.match(r"^(?:$|[:,!]|\.(?: |$)|\s+(?:with|to|is here|launches|released|for|from|с|от)\b|\s+- )",
                         after, re.I)):
        return "release:" + _model_key(model.group())
    if re.search(r"\b(?:for|для)\s+$", before, re.I):
        return ""
    return "related:" + title.casefold()


def publisher_link(item, source):
    """Match the article to its feed, including the optional www prefix."""
    from urllib.parse import urlsplit
    try:
        feed = urlsplit(source.get("url") or "")
        link = urlsplit(item.get("url") or "")
    except ValueError:
        return None
    if (link.scheme != "https" or not link.hostname or link.username
            or link.hostname.removeprefix("www.") != (feed.hostname or "").removeprefix("www.")):
        return None
    return link


def official_copy(item, source):
    """Only direct, dated publisher announcements can supply a free card."""
    if not (source.get("official") and source.get("type") in ("rss", "listing") and item.get("published")):
        return None
    link = publisher_link(item, source)
    if not link:
        return None
    title = normalized_title(item.get("title"))
    if len(title) > 180 or len(title.split()) > 25 or re.search(r"https?://|[<>]|\.\.\.|…", title):
        return None
    key = identity(item)
    if key.endswith(":weights"):
        return None  # Published weights are not a new model; the editor writes this card.
    kind = key.partition(":")[0]
    if kind == "access":
        if re.search(r"\b(?:limits?|quotas?|лимит\w*)\b", title, re.I):
            headline = "Объявлены новые лимиты использования"
        else:
            headline = "Изменились условия доступа"
    elif kind in ("release", "bundle"):
        model = _MODEL.search(title)
        if source.get("name") == "deepseek_updates" and model:
            return ["DeepSeek опубликовала обновление для " + model.group(),
                    "В журнале изменений DeepSeek появилась запись «%s»." % title]
        if not (_ANNOUNCE.search(title[:model.start()]) or
                re.match(r" (?:is here|released|launches)\b", title[model.end():], re.I)):
            return None
        headline = ("Представлена новая модель " if kind == "release" else "Представлены новые модели ") + (
            model.group() if kind == "release" else " и ".join(_bundle_names(model, title[model.end():])))
    else:
        return None
    return [headline, "На сайте %s опубликован анонс «%s»." % (link.hostname, title)]


def launch_report(item):
    """Prioritize assessment only. A link supplied by a reader cannot confirm a launch."""
    title = normalized_title(item.get("title"))
    model = _MODEL.search(title)
    if not model or not identity(item).startswith(("release:", "bundle:")):
        return False
    # DeepSeek suffixes encode the build day. Allow timezone differences.
    build = re.fullmatch(r"DeepSeek.+-(\d{4})", model.group(), re.I)
    if build:
        try:
            day = date.fromisoformat((item.get("published") or "")[:10])
        except ValueError:
            return False
        if not any((day + timedelta(days=d)).strftime("%m%d") == build[1] for d in (-1, 0, 1)):
            return False
    if item.get("source_group") in ("media", "ru", "ai_lab"):
        return bool(_ANNOUNCE.search(title[:model.start()]) or
                    re.fullmatch(r" (?:is out|is here|released)[.!]?", title[model.end():], re.I))
    if item.get("source_group") != "community":
        return False
    owners = {"deepseek": "deepseek-ai", "qwen": "qwen", "glm": "zai-org",
              "kimi": "moonshotai", "mistral": "mistralai", "llama": "meta-llama",
              "minimax": "minimaxai"}
    name = model.group().lower()
    owner = next((org for prefix, org in owners.items() if name.startswith(prefix)), None)
    return bool(owner and (item.get("url") or "").lower().rstrip("/") ==
                "https://huggingface.co/%s/%s" % (owner, name.replace(" ", "-")))


_PRODUCT = re.compile(r"\b(?:ChatGPT|Codex|Claude(?: Code)?|Gemini|Copilot|Cursor|Grok|NotebookLM|Perplexity|DeepSeek|Qwen|Sora)\b", re.I)
_FEATURE = re.compile(
    r"\b(?:adds?|added|introduces?|rolls? out|brings|gets|gains|now supports|can now|"
    r"now lets|ships|new feature|generation (?:in|for)|editing (?:in|for)|"
    r"добавил[аи]?|получил[аи]?|научил\w*|теперь|появил\w*|запустил[аи]?)\b", re.I)


_QUOTA_PRODUCT = r"(?:Codex|ChatGPT|Claude(?: Code)?|Gemini)"
_QUOTA_ACTION = re.compile(
    r"(?P<maker>OpenAI|Anthropic|Google) (?:(?P<again>снова |повторно |again )?(?P<reset>сбросил[аи]?|обнулил[аи]?|восстановил[аи]?|"
    r"has reset|resets?|restored)|удвоил[аи]?|увеличил[аи]?|урезал[аи]?|снизил[аи]?|"
    r"double[sd]|raise[sd]|increase[sd]|reduce[sd]|cuts?) "
    rf"(?:(?:лимиты (?:в |для )?|(?:usage |rate )?limits for )(?P<after>{_QUOTA_PRODUCT})|"
    rf"(?P<before>{_QUOTA_PRODUCT}) (?:usage limits|rate limits|limits|usage(?= for )))"
    r"(?P<detail>.*)", re.I)
_OWNERS = {"codex": "openai", "chatgpt": "openai", "claude": "anthropic",
           "claude code": "anthropic", "gemini": "google"}
_QUOTA_DOUBT = re.compile(r"\b(?:опроверг\w*|фейк\w*|ошибочн\w*|отменил\w*|якобы|"
                          r"неподтвержд\w*|назад|вспомина\w*|ранее|denied|false|hoax|fake|incorrect|retract\w*|"
                          r"yesterday|last week|вчера|на прошлой неделе)\b", re.I)


_RELATIVE_TIME = (
    r"(?:только что|сегодня|сейчас|(?P<half>полчаса назад)|(?P<hour>час назад|an? hour ago)|"
    r"(?P<count>[1-9]\d?) (?:(?P<minutes>минут[уы]? назад|minutes? ago)|час(?:а|ов)? назад|hours? ago))")
_RECENT_TIME = re.compile("^" + _RELATIVE_TIME + "[, ]+", re.I)
_TIME_SUFFIX = re.compile("[, ]+" + _RELATIVE_TIME + "$", re.I)


def reset_statement(description, product):
    return re.fullmatch(
            r"пользователи (?:получат|получили) дополнительный объ[её]м работы(?: с ии-агентом)?|"
            rf"(?:всем )?пользователям (?:(?:уже|снова|повторно) )?(?:сбросили|обнулили) лимиты(?: (?:в )?{re.escape(product.casefold())})?|"
            r"(?:all )?(?:users|subscribers) (?:get|received) a fresh quota(?: for the holidays)?|"
            r"(?:usage )?limits (?:were|have been) reset for (?:every account|everyone|all users)",
            description.rstrip(".!")) is not None


def quota_delay_hours(item):
    """Apply a relative time only when it introduces the reset itself."""
    if not item.get("summary"):
        return 0
    change = quota_change(item)
    if not change or not change["reset"]:
        return 0
    product = change["before"] or change["after"]
    # A preceding story about running out of quota may have its own date.
    # Leave ambiguous reports to the editor instead of expiring them unseen.
    description = normalized_title(item["summary"]).casefold()
    first = re.split(r"[.!?]", description, maxsplit=1)[0].strip()
    when = _RECENT_TIME.match(first) or _TIME_SUFFIX.search(first)
    if not when:
        return 0
    first = (first[:when.start()] + first[when.end():]).strip()
    if not reset_statement(first, product) and first != normalized_title(item["title"]).casefold().rstrip(".!"):
        return 0
    if when["count"]:
        return int(when["count"]) / (60 if when["minutes"] else 1)
    if when["half"]:
        return 0.5
    return 1 if when["hour"] else 0


_REPEAT_RESET = re.compile(
    r"\b(?:снова|повторно|во второй раз) (?:сбросил\w*|обнулил\w*|восстановил\w*) лимиты|"
    r"(?:^|\b(?:это|состоялся|произош[её]л) )(?:уже )?(?:второй|повторный) сброс\b|"
    r"\b(?:limits (?:were |have been )?reset again|(?:this is|completed) (?:the |a )?second reset)\b", re.I)


def repeated_reset(change, item):
    return bool(change["again"] or _REPEAT_RESET.search(item.get("summary") or ""))


def quota_change(item):
    """Prioritize a reported provider action, excluding plans and personal quota timers."""
    if item.get("source_group") not in {"ru", "media", "ai_lab"}:
        return None
    title = normalized_title(item.get("title")).rstrip(".!")
    match = _QUOTA_ACTION.fullmatch(title)
    if not match or uncertain_event(item):
        return None
    summary = normalized_title(item.get("summary")).rstrip(".!")
    text = title + " " + _TIME_SUFFIX.sub("", _RECENT_TIME.sub("", summary))
    if parody(text) or _CAUTION.search(text) or _QUOTA_DOUBT.search(text):
        return None
    maker = match["maker"]
    product = match["before"] or match["after"]
    if _OWNERS.get(product.lower()) != maker.lower():
        return None
    detail = match["detail"]
    if not detail or re.match(r" (?:for|until|on|на|для|до)\b", detail, re.I) or re.fullmatch(
            r" и (?:пообещал[аи]?|планирует) повторить сброс (?:в выходные|завтра|на праздниках)", detail, re.I):
        return match
    return None


def doubled_allowance(item):
    """Distinguish a provider doubling access from reported consumption."""
    return bool(re.search(r"\bdouble[sd]\b", item.get("title") or "", re.I) and quota_change(item))


def general_reset(change):
    detail = change["detail"].casefold()
    return detail in ("", " для всех", " для всех пользователей", " for everyone",
                      " for all", " for all users", " for all subscribers") or detail.startswith(" и ")


def reset_notice(item, source):
    """Accept only a complete statement about users in the publisher's own feed."""
    reset = quota_change(item)
    if (not reset or not reset["reset"] or not general_reset(reset)
            or source.get("type") != "rss" or not item.get("published")):
        return None
    link = publisher_link(item, source)
    if not link or link.netloc != link.hostname:
        return None
    maker, product = reset["maker"], reset["before"] or reset["after"]
    # A teaser can end with a link back to the same article. Neither a repeated
    # headline nor an isolated verb confirms the scope of a reset.
    description = _RECENT_TIME.sub("", normalized_title(item.get("summary"))).casefold()
    title = normalized_title(item.get("title")).casefold()
    if description.endswith(title):
        description = re.sub(r" подробнее на [\w .-]+ ?:$", "", description[:-len(title)].strip())
    description = _TIME_SUFFIX.sub("", description.rstrip(".!"))
    if not reset_statement(description, product):
        return None
    text = f"По сообщению {link.hostname}, компания {maker} восстановила доступный объём работы в {product}."
    detail = reset["detail"].casefold()
    if detail.startswith(" и "):
        when = detail.partition("сброс ")[2]
        text += f" Ещё один сброс ожидается {when}."
    again = "снова " if repeated_reset(reset, item) else ""
    event = f"{maker} resets {product} usage limits" + (" again" if again else "")
    return dict(score=8, verdict="send", rubric="industry", event=event,
                title_ru=f"В {product} {again}сбросили лимиты", summary_ru=text)


def feature_report(item):
    """Protect product changes for assessment, never certify a user-submitted title."""
    title = normalized_title(item.get("title"))
    if quota_change(item):
        return True
    rollout = re.search(r"\b(?:launches|unveils) .+? (?:in|for|to) ", title, re.I)
    return bool(_PRODUCT.search(title) and (_FEATURE.search(title) or rollout)
                and not (_FOLLOWUP.search(title) or _CAUTION.search(title)
                         or parody(title) or uncertain_event(item)))


_CAPABILITIES = (
    (r"(?:sound|audio) generation", "генерация звука"),
    (r"image generation", "генерация изображений"),
    (r"video generation", "генерация видео"),
    (r"image editing", "редактирование изображений"),
    (r"web search", "поиск в интернете"),
    (r"screen sharing", "демонстрация экрана"))


def feature_identity(title):
    products = sorted(set(_PRODUCT.findall(title.casefold())))
    capabilities = [name for pattern, name in _CAPABILITIES if re.search(pattern, title, re.I)]
    remainder = _PRODUCT.sub("", title)
    for pattern, _ in _CAPABILITIES:
        remainder = re.sub(pattern, "", remainder, flags=re.I)
    # Keep platform, tier, version and other qualifiers as distinct changes.
    if capabilities and not re.sub(
            r"\b(?:openai|google|anthropic|adds|introduces|in|to|and|for|now|supports)\b|[ ,&.!]", "",
            remainder, flags=re.I):
        return "feature:" + "+".join(products + capabilities)
    return "feature:" + title.casefold()


def feature_notice(item):
    """Attribute a concrete capability to the linked publication, even on a low fit score."""
    from urllib.parse import urlsplit
    title = normalized_title(item.get("title"))
    summary = item.get("summary") or ""
    if not (item.get("extra") or {}).get("feature_article"):
        return None
    if not feature_report(item) or parody(summary) or not re.search(
            r"\b(?:can now|now supports|now lets|is now available)\b", summary, re.I):
        return None
    try:
        link = urlsplit(item.get("url") or "")
    except ValueError:
        return None
    if link.scheme != "https" or link.netloc not in {
            "community.openai.com", "openai.com", "www.anthropic.com", "claude.com",
            "blog.google", "github.blog", "cursor.com", "www.perplexity.ai"}:
        return None
    products = list(dict.fromkeys(_PRODUCT.findall(title)))
    if not all(name.casefold() in summary.casefold() for name in products):
        return None
    for pattern, capability in _CAPABILITIES:
        if re.search(pattern, title, re.I) and re.search(pattern, summary, re.I):
            return dict(score=8, verdict="send", rubric="release", event=title,
                        title_ru="Новая возможность в " + " и ".join(products),
                        summary_ru="В публикации на %s описана новая функция – %s." % (link.hostname, capability),
                        feature_notice=True)
    return None


def subject(title, key):
    """Distinguish concrete follow-ups from other news about the same product."""
    if key.startswith(("release:", "bundle:")):
        return "launch"
    if re.search(r"\b(?:guide|tutorial|how to|гайд\w*|руководств\w*|инструкци\w*)\b", title, re.I):
        return "guide"
    if re.search(r"\b(?:podcast|interview|подкаст\w*|интервью)\b", title, re.I):
        return "interview"
    if re.search(r"\b(?:gateway|шлюз\w*)\b", title, re.I):
        return "gateway"
    if re.search(r"\b(?:shadow company|agent teams|team structure|self.organiz\w*|команд\w* агент\w*|самоорганизац\w*)\b", title, re.I):
        return "organization"
    if re.search(r"\b(?:workflow\w*|how .{1,72} (?:uses|works|changed)|the way \w+ works|"
                 r"как .{1,40} (?:работает|использует)|при[её]мы работы)\b", title, re.I):
        return "workflow"
    return ""


# Only concrete methods in the copy can distinguish a new practical article
# from an older general announcement. A headline like "Guide to X" cannot.
_METHODS = {
    "checks": r"claude\.md|agents\.md|time limits?|провер[ок]\w*|лимит\w* (?:по )?времен\w*",
    "prompt": r"prompting|system prompt|промпт\w*|системн\w* инструкци\w*",
    "sessions": r"cloud|autonomous sessions?|облак\w*|облачн\w*|автономн\w* сесси\w*",
    "review": r"(?:code|pr) review|reviewing (?:prs|pull requests)|ревью|пул.реквест\w*",
    "gateway": r"gateway|шлюз\w*",
    "automation": r"browser control|управл\w* браузер\w*",
}


def methods(text):
    return {name for name, pattern in _METHODS.items()
            if re.search(r"\b(?:" + pattern + r")\b", text, re.I)}


def independent_followup(new, previous):
    """Keep unknown cases and previously reported methods in the editor's list."""
    return (new["subject"] in {"guide", "workflow", "gateway"} and new["methods"]
            and previous["subject"] in {"launch", "organization", "interview"}
            and not (new["event"] and new["event"] == previous["event"])
            and new["methods"].isdisjoint(previous["methods"])
            and new["url"] != previous["url"])
