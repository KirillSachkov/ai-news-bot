"""Persistent owner preferences shared by the editor and free scorer."""
import json
import re

TOPICS = {
    "криптограф": ("криптограф", "cryptograph", "encryption", "шифрован"),
    "математ": ("математ", "mathematic", "conjecture", "theorem", "теорем", "гипотез"),
    "взлом": ("взлом", "data breach", "supply chain compromise", "кибератак", "ransomware"),
    "инвест": ("инвест", "раунд", "funding", "investment", "valuation"),
    "лимит": ("лимит", "quota", "rate limit", "usage limit", "allowance"),
    "подпис": ("подпис", "subscription", "pricing", "billing", "тариф"),
    "локальн": ("локальн", "local model", "on-device", "ollama", "gguf"),
    "агент": ("агент", "agent", "claude code", "codex"),
    "видео": ("видео", "video", "veo ", "sora "),
    "голос": ("голос", "речи", "voice", "speech", "audio", "аудио"),
    "модел": ("модел", "llm", "model", "gpt-", "gemini", "claude", "deepseek"),
    "разработ": ("разработ", "программи", "coding", "developer", "github", "кодинг"),
    "исследован": ("исследован", "эксперимент", "research", "benchmark", "assessment"),
    "контекст": ("контекст", "context", "token budget"),
}
TOPIC_NAMES = {"агент":"Агенты", "лимит":"Лимиты", "контекст":"Контекст", "инвест":"Инвестиции",
               "математ":"Математика", "криптограф":"Криптография", "взлом":"Взломы",
               "локальн":"Локальные", "подпис":"Подписки", "видео":"Видео", "голос":"Голос",
               "модел":"Модели", "разработ":"Разработка", "исследован":"Исследования"}
MODES = (("less", r"меньше|реже|неинтерес|не присыла|не показыва"),
         ("urgent", r"сразу|срочно"), ("digest", r"дайджест|подборк|тихо"),
         ("normal", r"обычно|обычн[уюая]+ лент"),
         ("more", r"больше|чаще|интерес|следи|присылай|показывай"))
LABELS = {"normal":"обычно", "less":"реже", "more":"чаще", "urgent":"сразу", "digest":"в подборку", "editor":"учитывать при оценке"}


def rules(store):
    return json.loads(store.kv_get("interest_rules", "[]")) if store else []


def save(store, text):
    entries = []
    for clause in re.split(r"[.!?;\n]+", text[:800]):
        clause = clause.strip()
        if not clause:
            continue
        words = clause.lower()
        mode = next((m for m, rx in MODES if re.search(rx, words)), "editor")
        terms = [term for root, synonyms in TOPICS.items() if root in words for term in synonyms]
        terms.extend(re.findall(r"\b[a-z][a-z0-9-]{2,}\b", words))
        if "только если" in words or "кроме" in words:
            mode = "editor"
        entries.append({"text":clause, "mode":mode, "terms":terms})
    previous = rules(store)
    if not entries or len(entries) + len(previous) > 24:
        return []
    history = json.loads(store.kv_get("interest_history", "[]"))
    store.kv_set("interest_history", json.dumps((history + [previous])[-10:], ensure_ascii=False))
    store.kv_set("interest_rules", json.dumps(previous + entries, ensure_ascii=False))
    return entries


def undo(store):
    history = json.loads(store.kv_get("interest_history", "[]"))
    if not history:
        return False
    store.kv_set("interest_rules", json.dumps(history.pop(), ensure_ascii=False))
    store.kv_set("interest_history", json.dumps(history, ensure_ascii=False))
    return True


def priority(entries, item):
    text = " ".join(str(item.get(k) or "") for k in ("title", "summary")).lower()
    if entries:
        from .events import quota_change
        if quota_change(item):
            text += " usage limit"
    return next((r["mode"] for r in reversed(entries) if r["mode"] != "editor"
                 and any(term in text for term in r["terms"])), None)


def author_sources(base, store):
    authors = json.loads(store.kv_get("author_handles", "[]"))
    disabled = set(json.loads(store.kv_get("muted_sources", "[]")))
    existing = {s.get("handle") for s in base}
    return [s for s in base if s["name"] not in disabled] + [
        {"name":"author_" + actor, "type":"bsky_user", "group":"author", "handle":actor,
         "weight":1.3, "editorial_lane":"practical", "freshness_hours":48, "limit":12}
        for actor in authors if actor not in existing and "author_" + actor not in disabled]


def update_sources(store, sources, cmd, arg):
    if cmd in ("/follow", "/unfollow"):
        key = "author_handles"
        arg = arg.lower().lstrip("@")
        if len(arg) > 253 or not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", arg):
            return "Укажи Bluesky handle, например /follow simonwillison.net."
        base = next((s for s in sources if s.get("type") == "bsky_user" and s.get("handle") == arg), None)
        if base:
            key, arg, add = "muted_sources", base["name"], cmd == "/unfollow"
        else:
            add = cmd == "/follow"
    else:
        key = "muted_sources"
        all_names = {s["name"] for s in sources}
        all_names.update("author_" + a for a in json.loads(store.kv_get("author_handles","[]")))
        if arg not in all_names:
            return "Укажи имя из /sources."
        add = cmd == "/sourceoff"
    values = set(json.loads(store.kv_get(key, "[]")))
    if add:
        if len(values) >= 120 and arg not in values:
            return "Достигнут лимит списка."
        values.add(arg)
    else:
        values.discard(arg)
    store.kv_set(key, json.dumps(sorted(values)))
    return "Список источников обновлён."
