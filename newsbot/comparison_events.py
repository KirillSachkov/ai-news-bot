"""Lossy event labels for the private weekly report. Never used for delivery."""
import hashlib
import re

from . import events


# Require a subject and an action. Only controlled labels and bounded
# model identifiers or a fingerprint of a product/version pair may be stored.
_TOPICS = (
    ("browser", r"алис[ау]|яндекс|yandex", r"(?:управл|агент|control).{0,30}(?:браузер|browser)|браузер.{0,30}агент"),
    ("constitution", r"claude", r"(?:обнов|измен|updat|revis).{0,35}(?:constitution|конституци)"),
    ("project_messaging", r"\bclaude\b",
     r"\b(?:claude(?: code| apps?)? (?:adds?|now supports|introduces?|rolls? out) cross[ -]project messaging|"
     r"(?:adds?|introduces?|launches?|rolls? out) cross[ -]project messaging (?:to|in|for) claude|"
     r"claude(?: code)? (?:теперь )?(?:может |умеет |позволяет )?(?:обмен\w*|отправля\w*) сообщени\w* между проектами|"
     r"(?:claude(?: code)? проектам|проекты claude(?: code)?) (?:теперь )?(?:разрешили|позволили|могут|научились) "
     r"(?:общаться|переписываться|обмениваться сообщениями) (?:между собой|друг с другом))\b"),
    ("patient", r"чат-бот|chatbot|chatgpt|\bllms?\b",
     r"(?:медицинск|medical advice).{0,90}(?:спор|возраж|resistance)|push .{0,52}medical advice"),
    ("planning", r"черн[ыо]|cherny|claude code", r"roadmap|software singularity|планировани|программную сингулярность"),
    ("workflow", r"черн[ыо]|cherny", r"облачн|в облаке|\bin the cloud\b|cloud sessions"),
    ("interview", r"claude code", r"fridman|фридман|lex f\..{0,95}video"),
    ("competition", r"\bastra\b", r"конкурс|compete for|contest"),
    ("stock_assistant", r"ecomerate", r"акци[ий]|stock|invest"),
    ("preinstall", r"смартфон|телефон", r"предустан\w*.{0,40}(?:нейросет|ии-ассистент)"),
)
_RULES = [(key, re.compile(topic, re.I), re.compile(action, re.I)) for key, topic, action in _TOPICS]

_PRODUCT = re.compile(r"\b(?:chatgpt|codex|claude(?: code)?|copilot|gemini|cursor|grok|"
                      r"perplexity|sora|notebooklm|deepseek|qwen|mistral)\b", re.I)
_ACTIONS = {
    "sound": r"(?:sound|audio) generation|generat\w* (?:sounds?|audio)|генера\w* (?:звука|аудио)|создавать звуковые эффекты",
    "reset": r"(?:reset|сброс|обнули).{0,35}(?:лимит|limit)|(?:лимит|limit).{0,35}(?:reset|сброс)",
    "increase": r"(?:doubl|rais|increas|удво|увелич|повыс).{0,30}(?:лимит|limit)",
    "price_cut": r"(?:cut|lower|reduc|сниз|сниж).{0,30}(?:цен|price|стоимост)",
    "outage": r"\boutage\b|массов\w* сбой",
    "restored": r"(?:outage|сбой).{0,28}(?:resolved|устран)|работа восстановлена|service restored",
}
_ACTIONS = {key: re.compile(value, re.I) for key, value in _ACTIONS.items()}


_RELEASE = re.compile(
    r"\b(?:released?|releases|launched|launches|introduc(?:es|ing)|unveils|вышла?|"
    r"выпустил[аи]?|представил[аи]?)\s+([a-z][a-z0-9]{2,20})[ -]v?(\d{1,3}(?:\.\d{1,3}){1,3})[.!]?$", re.I)


def event_label(text, summary=""):
    title = " ".join(re.sub(r"https?://\S+", "", text[:1200]).split())
    context = title + " " + (summary or "")[:750]
    labels = {key for key, subject, action in _RULES if subject.search(context) and action.search(context)}
    products = sorted(set(_PRODUCT.findall(title.casefold())))
    if products:
        actions = {key for key, action in _ACTIONS.items() if action.search(title)}
        if "restored" in actions:
            actions.discard("outage")
        labels.update(action + ":" + "+".join(products) for action in actions)
    lead = re.split(r"\s+[—–-]\s+|[.!?]\s", title, maxsplit=1)[0]
    lead = re.sub(r"\bпоказал[аи]?\b", "представили", lead, flags=re.I)
    models = events.model_keys(lead)
    if models:
        if re.search(r"\b(?:гайд\w*|руководств\w*|guide|how to|tutorial)\b", lead, re.I):
            labels.update("guide:" + name for name in models if re.fullmatch(r"[a-z0-9._]{3,48}", name))
        else:
            # Other identities can contain the entire headline. Discard them.
            key = events.identity({"title": lead})
            if re.fullmatch(r"(?:release|bundle):[a-z0-9._+]{3,80}", key):
                labels.add(key)
    elif not labels and not re.search(r"\b(?:may|might|could|will|not|не|может|слух\w*)\b", lead, re.I):
        # New product names are untrusted. Keep a short fingerprint of a
        # strict name + version pair only after an explicit release verb.
        match = _RELEASE.search(lead)
        if match:
            name = match[1].casefold() + "-" + match[2]
            labels.add("product:" + hashlib.sha256(name.encode()).hexdigest()[:16])
    if len(labels) > 1 or labels and re.search(
            r"\b(?:rumou?rs?|unconfirmed|слух\w*|якобы|не подтверд\w*|опроверг\w*|denies|not|never)\b",
            title[:180], re.I):
        return "ambiguous"
    return next(iter(labels), "")
