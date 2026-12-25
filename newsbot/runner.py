"""The live loop: poll sources and Telegram updates without blocking either.

Runs on a personal machine (launchd/cron/systemd) with long polling, so no
public webhook and no server are needed.

Two threads, because one could not do both jobs:

  * the main thread owns Telegram - long polling, commands, buttons, and every
    outgoing message, so sends are never interleaved;
  * a worker thread owns collection, on two cadences: a short one for the
    handful of sources worth watching minute by minute, and the long one for
    everything else.

Before this split a fetch blocked the update loop for one to four minutes, so
the bot went deaf exactly while it was busiest - and no amount of tuning the
intervals could produce "tell me the moment it happens".
"""

from __future__ import annotations

import re
import threading
import time
import traceback
import queue
from datetime import datetime, timedelta, timezone

from . import pipeline, render, preferences, reader, comparison
from .store import Store, utc_now

HELP = (
    "Новости приходят автоматически. Оцени их кнопками или сохрани через «Напишу пост»."
    "\nКейсы приходят с идеями для постов. Вечером собираю пропущенные сюжеты в одно сообщение."
    "\n«Черновик» выдаёт текст в этом чате. Перешли пропуск со ссылкой для сверки."
    "\n/feed – все новости и фильтр «Мои темы»"
    "\n/ideas – архив практических идей · /saved – для постов"
    "\n/digest – подборка · /last – история"
    "\n/profile – интересы. Напиши пожелание обычным сообщением. /undo отменит последнее изменение."
    "\n/settings – частота · /pause · /resume · /mute 2"
    "\n/status – доставка · /weekly – сверка · /coverage – охват · /sources – источники"
)
MENU = [[("Лента", "/feed"), ("Идеи", "/ideas"), ("Для постов", "/saved")],
        [("Настройки", "/settings"), ("Мои интересы", "/profile")]]
LIMITS = {"learning": ("Обучение по оценкам", 0, 1),
          "ordinary_sound": ("Звук обычных новостей", 0, 1),
          "max_per_day": ("Обычные", 0, 30), "breaking_max_per_day": ("Срочные", 0, 10),
          "digest_items": ("Подборка", 1, 10), "digest_hour_msk": ("Час МСК", 0, 23)}


def controls(rows):
    return {"inline_keyboard":[[{"text":label, "callback_data":cmd} for label, cmd in row] for row in rows]}


class Runner:
    def __init__(self, tg, store, sources, cfg, llm=None, verbose=True):
        self.tg = tg
        self.store = store
        self.base_sources = list(sources)
        self.sources = preferences.author_sources(sources, store)
        import json
        self.cfg = {**cfg, **json.loads(store.kv_get("delivery_settings", "{}"))}
        self.cfg["inactive_owner_sources"] = json.loads(store.kv_get("muted_sources","[]"))
        self.llm = llm
        self.verbose = verbose
        self.chat_id = store.kv_get("chat_id")

        self._stop = threading.Event()
        self._worker = None
        self._worker_store = None
        self._worker_editor = llm
        self._last_stats = None
        self._fetch_lock = threading.Lock()
        self.next_fetch = 0.0
        self.next_fast = 0.0
        self._wake = threading.Event()
        self._next_prune = 0
        self._next_evening = 0
        self._digest_requested = threading.Event()
        self._digest_busy = False
        self._results = queue.Queue()

    # ------------------------------------------------------------------ utils
    def log(self, message):
        if self.verbose:
            stamp = datetime.now().strftime("%H:%M:%S")
            print("[%s] %s" % (stamp, message), flush=True)

    def is_paused(self):
        if self.store.kv_get("paused") == "1":
            return True
        muted = self.store.kv_get("muted_until")
        if muted:
            try:
                until = datetime.fromisoformat(muted)
            except ValueError:
                return False
            if until.tzinfo is None:
                until = until.replace(tzinfo=timezone.utc)
            return datetime.now(timezone.utc) < until
        return False

    def fast_sources(self):
        """Sources worth checking every couple of minutes.

        Kept deliberately small: these are polled ~40x more often than the rest,
        and only pay off for feeds that actually break news.
        """
        return [s for s in self.sources
                if s.get("tier") == "fast" and s.get("enabled", True)]

    # --------------------------------------------------------------- fetching
    def _collect(self, store, sources, label, fast=False):
        if not sources:
            return None
        with self._fetch_lock:
            started = time.time()
            stats = pipeline.collect(store, sources, self.cfg, verbose=False)
            rank = pipeline.rerank_pending(store, self.sources, self.cfg, self._worker_editor,
                                           verbose=False, fast=fast)
            stats["editor"] = rank
            took = time.time() - started
            stats["seconds"] = round(took, 2)
            stats["overdue_fast"] = took > float(self.cfg.get("fast_interval_seconds", 90))
            store.record_collection(datetime.fromtimestamp(started, timezone.utc).isoformat(timespec="seconds"),
                                    label, stats)
        if stats["new"] or stats["failed"]:
            self.log("%s: new=%d ok=%d failed=%d unchanged=%d (%.1fs)"
                     % (label, stats["new"], stats["ok"], stats["failed"],
                        stats.get("skipped_unchanged", 0), took))
        self._last_stats = stats
        return stats

    def _worker_loop(self):
        """Collection runs here so the Telegram loop never waits on the network."""
        store = self._worker_store
        fast_interval = float(self.cfg.get("fast_interval_seconds", 90))
        full_interval = float(self.cfg.get("fetch_interval_seconds", 900))

        while not self._stop.is_set():
            try:
                now = time.time()
                fast = self.fast_sources()
                if self._digest_requested.is_set():
                    self._digest_requested.clear()
                    stats = self._collect(store, self.sources, "digest")
                    self._results.put(("digest", stats))
                    self.next_fetch = time.time() + full_interval
                elif now >= self.next_fetch:
                    self.next_fetch = now + full_interval
                    self.next_fast = now + fast_interval
                    self._collect(store, self.sources, "full fetch")
                    self._results.put(("full", self._last_stats))
                    store.expire_pending(float(self.cfg.get("queue_ttl_hours", 6)))
                    store.prune_stories()
                elif fast and now >= self.next_fast:
                    self.next_fast = now + fast_interval
                    self._collect(store, fast, "fast lane", fast=True)
            except Exception:
                self.log("fetch worker error:\n%s" % traceback.format_exc())
                if self._digest_busy:
                    self._results.put(("digest_error", None))
                self._stop.wait(30)
            self._wake.wait(2)
            self._wake.clear()

    def start_worker(self):
        # Schedule the first cycles before the thread exists, or the worker
        # would start a full sweep at the same moment as the opening blocking
        # one and both would crawl the same 50 sources.
        now = time.time()
        self.next_fetch = 0.0  # Initial full sweep also belongs to the worker.
        self.next_fast = now + float(self.cfg.get("fast_interval_seconds", 90))
        self._worker = threading.Thread(target=self._worker_loop,
                                        name="fetch", daemon=True)
        self._worker.start()

    def fetch_now(self):
        """Blocking collection, for /digest and the first run only."""
        return self._collect(self._worker_store or self.store, self.sources,
                             "fetch on demand")

    def finish_collections(self):
        """Only the Telegram thread sends replies, including async /digest."""
        while True:
            try:
                label, stats = self._results.get_nowait()
            except queue.Empty:
                return
            if self.chat_id and stats and not self.is_paused():
                pipeline.bootstrap(self.store, self.tg, self.chat_id, self.sources,
                                   stats, self.cfg, verbose=self.verbose, llm=self.llm)
            if label.startswith("digest"):
                self._digest_busy = False
                if label == "digest_error":
                    self.tg.send_message(self.chat_id, "Сбор завершился ошибкой. Проверю источники в следующем обходе.")
                elif self.is_paused():
                    self.tg.send_message(self.chat_id, "Сбор завершён. Доставка на паузе; /resume снимет её.")
                elif not (self.send_digest() if self.cfg.get("digest_mode") else self.maybe_deliver(force=True)):
                    self.tg.send_message(self.chat_id, "Сбор завершён: новых записей %s. Сейчас нет кандидата для отправки; причины — /status."
                                         % (stats or {}).get("new", 0))

    # -------------------------------------------------------------- delivering
    def send_digest(self, day=None):
        if not self.chat_id or self.is_paused():
            return 0
        if not self.store.kv_get("digest_queue"):
            last_send_id = self.store.last_send_id()
            chosen = pipeline.select_due(self.store, self.sources, self.cfg, llm=self.llm, digest=True)
            if not self.store.reserve_digest([row for _, _, row in chosen], day, last_send_id=last_send_id):
                return 0
        return self.send_reserved()

    def send_reserved(self):
        from .telegram import InvalidCard, RejectedMessage
        import json
        live = bool(self.cfg.get("ordinary_interval_seconds"))
        sent = 0
        while True:
            claim = self.store.claim_digest_card(live_cfg=self.cfg if live else None)
            if claim is None:
                return sent
            row, silent = claim
            if pipeline.too_old_to_send(row, self.cfg):
                self.store.finish_digest(False, discard="stale")
                continue
            kind = json.loads(self.store.kv_get("digest_inflight")).get("kind", "digest")
            mode = preferences.priority(preferences.rules(self.store), row)
            if ((kind in ("breaking", "news", "idea") and mode == "digest")
                    or (kind in ("breaking", "idea") and mode in ("less", "normal"))):
                self.store.finish_digest(False, discard="pending")
                continue
            if mode == "digest":
                silent = True
            if kind == "news" and not self.cfg.get("ordinary_sound"):
                silent = True
            row = pipeline.prepare_delivery(self.store, row, self.verbose, cfg=self.cfg)
            if pipeline.too_old_to_send(row, self.cfg):
                self.store.finish_digest(False, discard="stale")
                continue
            if kind == "breaking" and pipeline.item_age_hours(row) > min(12, float(self.cfg.get("max_age_hours", 6))):
                self.store.finish_digest(False, discard="pending")
                continue
            verdict = pipeline.get_verdict(self.store, row["nid"])
            if render.original_only(verdict):
                if mode == "less" or kind in ("breaking", "idea"):
                    self.store.finish_digest(False, discard="pending")
                    continue
                silent = True
            text = render.item_card(row, verdict, breaking=kind == "breaking")
            if text and kind == "idea":
                silent = True
                text = "💡 <b>Идея для поста</b>\n\n" + text + "\n\n" + reader.angle(row)
            if not text:
                self.store.finish_digest(False, discard="pending")
                continue
            try:
                self.tg.send_message(self.chat_id, text,
                    keyboard=render.feedback_keyboard(row["nid"], item=row, verdict=verdict), silent=silent)
            except InvalidCard as exc:
                self.store.finish_digest(False, discard="rejected")
                self.log("invalid digest card nid=%s: %s" % (row["nid"], exc))
                continue
            except RejectedMessage:
                self.store.finish_digest(False)
                raise
            self.store.finish_digest(True)
            sent += 1

    def evening_roundup(self):
        from .telegram import InvalidCard, RejectedMessage
        now = datetime.now(reader.LOCAL)
        day = now.date().isoformat()
        if (not self.cfg.get("evening_items") or now.hour < self.cfg.get("evening_hour", 20)
                or self.store.kv_get("last_digest_day") == day or self.store.kv_get("digest_queue")
                or self.store.kv_get("digest_inflight") or time.monotonic() < self._next_evening):
            return
        self._next_evening = time.monotonic() + 300
        last_id = self.store.last_send_id()
        selected = pipeline.select_due(self.store, self.sources, self.cfg, llm=self.llm, digest=True, evening=True)
        lines = ["🌙 <b>Вечерняя подборка · %s</b>" % now.strftime("%d.%m")]
        rows, buttons, titles = [], [], []
        for _, _, row in selected:
            row = pipeline.prepare_delivery(self.store, row, self.verbose, cfg=self.cfg)
            verdict = pipeline.get_verdict(self.store, row["nid"])
            copy = render.article_copy(row, verdict)
            link = render.source_link(row["url"])
            if not copy or not link or pipeline.too_old_to_send(row, self.cfg):
                continue
            number = str(len(rows)+1) + ". "
            title, paragraphs = copy
            if (row.get("extra") or {}).get("author_article"):
                title += " · " + row["published"][:10]
            titles.append(title)
            detail = paragraphs[0] if len(paragraphs[0]) <= 220 or (verdict or {}).get("translated_lead") else ""
            line = "<b>" + number + render.esc(title) + "</b>"
            if detail:
                line += "\n" + render.esc(detail)
            button = [render.save_button(row["nid"], number), *render.article_buttons(row, verdict)]
            if len(link) > 400:
                button.append({"text":"Источник", "url":row["url"]})
            else:
                line += "\n" + link
            rows.append(row)
            lines.append(line)
            buttons.append(button)
        if any(pipeline.too_old_to_send(row, self.cfg) for row in rows):
            return
        if not self.store.reserve_digest(rows, day, kind="evening", last_send_id=last_id):
            return
        try:
            try:
                self.tg.send_message(self.chat_id, "\n\n".join(lines),
                                     keyboard={"inline_keyboard":buttons}, silent=True)
            except InvalidCard:
                # A definite rejection permits a compact retry without URL buttons or anchors.
                if any(pipeline.too_old_to_send(row, self.cfg) for row in rows):
                    self.store.finish_digest(False)
                    return
                plain = [lines[0]]
                for number, (row, title) in enumerate(zip(rows, titles), 1):
                    source = row["url"] if len(row["url"].encode("utf-16-le")) <= 1000 else "Источник через /saved"
                    plain.append("%d. %s\n%s" % (number, render.esc(title), render.esc(source)))
                self.tg.send_message(self.chat_id, "\n\n".join(plain),
                                     keyboard={"inline_keyboard":[[b[0]] for b in buttons]}, silent=True)
        except RejectedMessage:
            self.store.finish_digest(False)
            raise
        self.store.finish_digest(True)

    def weekly_report(self):
        if time.monotonic() >= self._next_prune:
            comparison.prune(self.store)
            self._next_prune = time.monotonic() + 900
        if (not self.chat_id or not comparison.channels(self.cfg) or self.is_paused()
                or not self.store.kv_get("bootstrap_done") or not self.store.kv_get("comparison_updated")
                or not self.cfg.get("weekly_report", True)):
            return
        due = self.store.kv_get("weekly_due")
        if due and utc_now() < due:
            return
        # Reserve the week before sending. On timeout /weekly is still available.
        self.store.kv_set("weekly_due", (datetime.now(timezone.utc)+timedelta(days=7)).isoformat())
        if due:
            for part in render.message_parts(comparison.report(self.store)):
                self.tg.send_message(self.chat_id, part, silent=True)

    def scheduled_digest(self):
        if not self.chat_id or not self.cfg.get("digest_mode") or self.is_paused() or not self.store.kv_get("bootstrap_done"):
            return
        if self.cfg.get("ordinary_interval_seconds"):
            return self.evening_roundup()
        now = datetime.now(timezone(timedelta(hours=3)))
        day = now.date().isoformat()
        if self.store.kv_get("digest_queue") or (now.hour >= self.cfg.get("digest_hour_msk", 19)
                and self.store.kv_get("last_digest_day") != day):
            self.send_digest(day)

    def ordinary_due(self):
        return (not self.cfg.get("ordinary_interval_seconds") or
                time.time() >= float(self.store.kv_get("next_ordinary_check", "0")))

    def maybe_deliver(self, force=False):
        if not self.chat_id:
            return 0
        if self.is_paused() and (not force or self.cfg.get("ordinary_interval_seconds")):
            return 0
        interval = self.cfg.get("ordinary_interval_seconds")
        if interval:
            if not self.store.kv_get("bootstrap_done"):
                return 0
            if self.store.kv_get("digest_queue"):
                return self.send_reserved()
            if self.store.kv_get("digest_inflight"):
                return 0
            due = self.ordinary_due()
            last_send_id = self.store.last_send_id()
            chosen = pipeline.select_due(self.store, self.sources, self.cfg, llm=self.llm, ordinary=due, automatic=True)
            if due and not (chosen and chosen[0][2].get("_idea")):
                self.store.kv_set("next_ordinary_check", time.time() + interval)
            if not chosen:
                return 0
            _, breaking, row = chosen[0]
            kind = "breaking" if breaking else "idea" if row.get("_idea") else "news"
            if self.store.reserve_digest([row], kind=kind, last_send_id=last_send_id):
                return self.send_reserved()
            return 0
        chosen = pipeline.select_due(self.store, self.sources, self.cfg, force=force,
                                     llm=self.llm)
        if not chosen:
            return 0
        sent = pipeline.deliver(self.tg, self.store, self.chat_id, chosen, self.cfg,
                                verbose=self.verbose, sources=self.sources)
        if sent:
            breaking = len([c for c in chosen if c[1]])
            self.log("delivered %d item(s)%s"
                     % (sent, " (%d breaking)" % breaking if breaking else ""))
        return sent

    # --------------------------------------------------------------- updates
    def _authorized(self, chat_id):
        """Only the owner drives the bot.

        Anyone who finds the bot's name can open a chat with it; without this
        check a stranger could pause it, mute it for a day, or burn API credit
        with /digest.
        """
        if not self.chat_id:
            return True  # first contact claims ownership
        return str(chat_id) == str(self.chat_id)

    def handle_message(self, message):
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        text = (message.get("text") or "").strip()
        if not chat_id:
            return
        if not self._authorized(chat_id):
            self.log("ignored message from chat_id=%s (not the owner)" % chat_id)
            try:
                self.tg.send_message(
                    chat_id, "Это личный бот. Он отвечает только своему владельцу.")
            except Exception:
                pass
            return
        if not self.chat_id:
            self.chat_id = chat_id
            self.store.kv_set("chat_id", chat_id)
            self.log("learned chat_id=%s" % chat_id)
            # First contact: do not dump the backlog that accumulated before the
            # operator was reachable.
            if not self.store.kv_get("bootstrap_done"):
                pipeline.bootstrap(
                    self.store, self.tg, chat_id, self.sources,
                    {"sources": len(self.sources), "ok": 0, "fetched": 0},
                    self.cfg, verbose=self.verbose, llm=self.llm)
                self.next_fetch = 0.0

        if (message.get("forward_origin") or message.get("forward_date")
                or re.match(r"https?://", text)):
            reply, topics = comparison.forwarded(self.store, message, self.cfg)
            buttons = [[(preferences.TOPIC_NAMES[t]+" чаще", "more|" + t)] for t in topics[:3]]
            for part in render.message_parts(reply):
                self.tg.send_message(chat_id, part, keyboard=controls(buttons) if buttons else None, silent=True)
            return
        command = text.split()[0].split("@")[0].lower() if text else ""
        if command in ("/start", "/help"):
            self.tg.send_message(chat_id, "Привет. Я присылаю новости по ИИ и разработке.\n\n" + HELP,
                                 keyboard=controls(MENU))
        elif command in ("/feed", "/ideas", "/saved"):
            text, keyboard = reader.page(self.store, self.sources, self.cfg, command[1:])
            self.tg.send_message(chat_id, text, keyboard=keyboard, silent=True)
        elif command == "/status":
            text = render.status_text(self.store, self.cfg, chat_id,
                                      fast=len(self.fast_sources()), sources=self.sources)
            if self.llm and getattr(self.llm, "provider", None) == "aitunnel":
                usage = self.llm.usage_today()
                text += ("\nAITUNNEL · %s · %s · сегодня %s/%s попыток, учтено %.3f ₽" % (
                    render.esc(self.llm.model), "включён" if self.llm.enabled else "без ключа",
                    usage["attempts"], self.llm.daily_calls, usage["cost_rub"]))
                if usage["month_limit_rub"] is not None:
                    text += ("\nЗа месяц UTC учтено %.3f ₽, в резерве %.3f ₽, лимит %s ₽." %
                             (usage["month_cost_rub"], usage["month_reserved_rub"], usage["month_limit_rub"]))
            for part in render.message_parts(text):
                self.tg.send_message(chat_id, part)
        elif command in ("/follow", "/unfollow", "/sourceon", "/sourceoff"):
            message = preferences.update_sources(self.store, self.base_sources, command, text.partition(" ")[2].strip())
            import json
            self.sources = preferences.author_sources(self.base_sources, self.store)
            self.cfg["inactive_owner_sources"] = json.loads(self.store.kv_get("muted_sources","[]"))
            self.tg.send_message(chat_id, message)
        elif command == "/control":
            from .store import canonical_url
            from urllib.parse import urlsplit
            from datetime import date
            fields = text.split()
            try:
                url = canonical_url(fields[1])
                location = urlsplit(url)
                if location.scheme not in ("https","http") or not location.hostname or len(url)>2048:
                    raise ValueError()
                day = date.fromisoformat(fields[2]) if len(fields)>2 else datetime.now(timezone(timedelta(hours=3))).date()
                reference = fields[3][:60] if len(fields)>3 else ""
                self.store.db.execute("INSERT OR REPLACE INTO control_events VALUES (?,?,?)",
                                      (url,day.isoformat(),reference))
                self.store.db.commit()
                self.tg.send_message(chat_id, "Сохранил контрольное событие для /coverage.")
            except (ValueError, IndexError):
                self.tg.send_message(chat_id, "/control URL_первоисточника [ГГГГ-ММ-ДД] [канал]")
        elif command == "/weekly":
            for part in render.message_parts(comparison.report(self.store)):
                self.tg.send_message(chat_id, part, silent=True)
        elif command == "/coverage":
            for part in render.message_parts(render.coverage(self.store)):
                self.tg.send_message(chat_id, part)
        elif command == "/delivery":
            action = text.partition(" ")[2].strip()
            if self.store.kv_get("digest_inflight") and action in ("received","retry"):
                self.store.finish_digest(action == "received")
                self.tg.send_message(chat_id,"Статус доставки обновлён.")
            else:
                self.tg.send_message(chat_id,"При неопределённой доставке проверь чат. /delivery received подтверждает получение; /delivery retry возвращает записи в очередь.")
        elif command == "/profile":
            rules = preferences.rules(self.store)
            lines = ["Агенты и инструменты разработки, тарифы, лимиты, исследования и заметные события."]
            lines.extend("• %s (%s)" % (render.esc(r["text"]), preferences.LABELS[r["mode"]]) for r in rules)
            for part in render.message_parts("\n".join(lines)):
                self.tg.send_message(chat_id, part)
        elif command == "/undo":
            result = preferences.undo(self.store)
            self.tg.send_message(chat_id, "Вернул предыдущие интересы." if result else "История изменений пуста.")
        elif command == "/settings":
            import json
            limits = dict(LIMITS)
            if comparison.channels(self.cfg):
                limits["weekly_report"] = ("Сверка раз в неделю", 0, 1)
            if self.cfg.get("ordinary_interval_seconds"):
                del limits["digest_hour_msk"]
                limits.update(ideas_per_day=("Идеи", 0, 4), evening_items=("Вечером", 0, 4),
                              evening_hour=("Час UTC+8", 0, 23))
            args = text.split()[1:]
            saved = json.loads(self.store.kv_get("delivery_settings", "{}"))
            if len(args) == 2 and args[0] in limits and re.fullmatch("[0-9]{1,2}", args[1]):
                _, low, high = limits[args[0]]
                if low <= int(args[1]) <= high:
                    saved[args[0]] = int(args[1])
                    self.store.kv_set("delivery_settings", json.dumps(saved))
                    self.cfg.update(saved)
                    self._next_evening = 0
            lines = ["Доставка приостановлена" if self.is_paused() else "Доставка включена",
                     "Срочно – со звуком до 12 ч. Обычно – по интервалу. Тихо – вечером и в /feed.",
                     "Напиши «Лимиты сразу», «Агенты обычно» или «Инвестиции тихо». Правила в /profile.",
                     "Лимиты за 24 часа. Ноль отключает рассылку соответствующего типа."]
            rows = [[("Возобновить", "/resume")] if self.is_paused() else
                    [("Пауза", "/pause"), ("Тишина 2 ч", "/mute 2"), ("8 ч", "/mute 8")]]
            for key, (label, low, high) in limits.items():
                current = self.cfg.get(key, low)
                if key in ("weekly_report", "learning"):
                    current = int(self.cfg.get(key, True))
                    action = "Отключить" if current else "Включить"
                    name = "недельный отчёт" if key == "weekly_report" else "обучение"
                    rows.append([(action + " " + name, "/settings %s %d" % (key, 1-current))])
                    continue
                lines.append("%s · %s" % (label, current if high > 1 else "да" if current else "нет"))
                if key == "ordinary_sound":
                    toggle = "Выключить звук" if current else "Включить звук"
                    rows.append([(toggle + " обычных новостей", "/settings ordinary_sound %d" % (1-current))])
                    continue
                steps = [(label + sign, "/settings %s %d" % (key, value))
                         for sign, value in ((" −", current-1), (" +", current+1)) if low <= value <= high]
                if steps:
                    rows.append(steps)
            self.tg.send_message(chat_id, "\n".join(lines), keyboard=controls(rows), silent=True)
        elif command == "/prefer" or (text and not text.startswith("/")):
            value = text.partition(" ")[2] if command == "/prefer" else text
            changed = preferences.save(self.store, value)
            self.tg.send_message(chat_id, ("Запомнил. /undo отменит это изменение.\n" +
                "\n".join("• %s — %s" % (preferences.LABELS[r["mode"]], render.esc(r["text"])) for r in changed))
                if changed else "Напиши короткое правило. В профиле помещается до 24 правил.")
        elif command == "/sources":
            for part in render.message_parts(render.sources_text(self.store, self.sources)):
                self.tg.send_message(chat_id, part)
        elif command == "/last":
            rows = self.store.recent_sent(10)
            articles = []
            for row in rows:
                verdict = pipeline.get_verdict(self.store, row["nid"])
                articles.append((row, verdict, render.item_card(row, verdict)))
            if not any(text for _, _, text in articles):
                self.tg.send_message(chat_id, "Пока нет готовых постов в истории.")
            for row, verdict, article in articles:
                if article:
                    keyboard = render.feedback_keyboard(row["nid"], item=row, verdict=verdict,
                                                        rated=bool(row.get("feedback")))
                    self.tg.send_message(chat_id, article, keyboard=keyboard)
        elif command == "/digest":
            if self._digest_busy:
                self.tg.send_message(chat_id, "Сбор уже запрошен. Сообщу результат.")
            else:
                self._digest_busy = True
                self._digest_requested.set()
                self._wake.set()
                self.tg.send_message(chat_id, "Собираю свежее… Команды и оценки доступны.")
        elif command == "/pause":
            self.store.kv_set("paused", "1")
            self.tg.send_message(chat_id, "Пауза. /resume чтобы возобновить.")
        elif command == "/resume":
            self.store.kv_set("paused", "0")
            self.store.kv_set("muted_until", "")
            self.tg.send_message(chat_id, "Возобновил.")
        elif command == "/mute":
            parts = text.split()
            hours = 2.0
            if len(parts) > 1:
                try:
                    import math
                    hours = float(parts[1].replace(",", "."))
                    hours = max(0.05, min(168, hours)) if math.isfinite(hours) else 2.0
                except ValueError:
                    hours = 2.0
            until = (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat(timespec="seconds")
            self.store.kv_set("muted_until", until)
            self.tg.send_message(chat_id, "Тишина на %.1f ч." % hours)
        else:
            self.tg.send_message(chat_id, HELP)

    def handle_callback(self, callback):
        data = callback.get("data") or ""
        callback_id = callback.get("id")
        message = callback.get("message") or {}
        chat_id = (message.get("chat") or {}).get("id")
        message_id = message.get("message_id")
        if not self.chat_id or not chat_id or not self._authorized(chat_id):
            self.tg.answer_callback(callback_id, "Это личный бот.")
            return
        commands = {cmd for row in MENU for _, cmd in row} | {"/pause", "/resume", "/mute 2", "/mute 8"}
        if data in commands or re.fullmatch(r"/settings [a-z_]+ [0-9]{1,2}", data):
            self.tg.answer_callback(callback_id, "")
            self.handle_message({"chat":{"id":chat_id}, "text":data})
            return
        if data.startswith("more|") and data[5:] in preferences.TOPIC_NAMES:
            topic = preferences.TOPIC_NAMES[data[5:]]
            rule = topic + " чаще"
            existing = preferences.rules(self.store)
            saved = (existing and existing[-1]["text"] == rule) or preferences.save(self.store, rule)
            self.tg.answer_callback(callback_id, rule + " · /undo для отмены" if saved else "Нет места для правила")
            return
        action = re.fullmatch(r"(draft|facts)[|]([1-9][0-9]{0,17})", data)
        if action:
            nid = int(action.group(2))
            row = self.store.item(nid)
            pipeline.ensure_verdict_table(self.store)
            verdict = pipeline.get_verdict(self.store, nid)
            if (not row or not reader.visible(row, self.cfg, reader.blocked_sources(self.sources, self.cfg))
                    or (row["status"] != "sent" and (verdict or {}).get("verdict") != "send")):
                self.tg.answer_callback(callback_id, "Нет готового текста")
                return
            if action.group(1) == "facts":
                facts = render.facts_card(row, verdict)
                self.tg.answer_callback(callback_id, "Факты" if facts else "Нет фрагментов")
                for part in render.message_parts(facts):
                    self.tg.send_message(chat_id, part, silent=True)
                return
            post = render.item_card(row, verdict, draft=True)
            self.tg.answer_callback(callback_id, "Черновик только для тебя" if post else "Нет готового текста")
            if post:
                self.tg.send_message(chat_id, post, silent=True)
            return
        if re.fullmatch(r"remove[|][1-9][0-9]{0,17}", data):
            self.store.remove_bookmark(int(data.split("|")[1]))
            self.tg.answer_callback(callback_id, "Убрал из списка")
            if message_id:
                text, keyboard = reader.page(self.store, self.sources, self.cfg, "saved")
                self.tg.edit_text(chat_id, message_id, text, keyboard=keyboard)
            return
        if re.fullmatch(r"save[|]-?[1-9][0-9]{0,17}", data):
            result = reader.save(self.store, self.sources, self.cfg, int(data.split("|")[1]))
            self.tg.answer_callback(callback_id, result)
            return
        page = re.fullmatch(r"page[|](feed|mine|ideas|archive|saved)[|]([0-9]{1,18})[|]([0-9]{1,9})", data)
        if page and message_id:
            self.tg.answer_callback(callback_id, "")
            section, anchor, offset = page.groups()
            text, keyboard = reader.page(self.store, self.sources, self.cfg, section, int(anchor), int(offset))
            self.tg.edit_text(chat_id, message_id, text, keyboard=keyboard)
            return
        parts = data.split("|")
        if len(parts) != 3 or parts[0] not in ("fb","why") or parts[1] not in ("g", "b", "k", "t", "v", "a", "r"):
            self.tg.answer_callback(callback_id, "Не понял команду")
            return
        verdict = {"g":"good", "b":"bad", "k":"known", "t":"offtopic",
                   "v":"vague", "a":"ad", "r":"repeat"}[parts[1]]
        try:
            nid = int(parts[2])
        except ValueError:
            self.tg.answer_callback(callback_id, "Битая ссылка на новость")
            return

        row = self.store.item(nid)
        if not row or row.get("status") != "sent":
            self.tg.answer_callback(callback_id, "Новость не найдена")
            return
        if parts[0] == "why":
            if row.get("feedback") != "bad" or verdict not in ("offtopic","vague","ad","repeat"):
                self.tg.answer_callback(callback_id, "Причина уже учтена")
                return
            self.store.set_feedback(nid, verdict)
            if self.cfg.get("learning") and verdict == "offtopic":
                rubric = (pipeline.get_verdict(self.store, nid) or {}).get("rubric")
                self.store.bump_weight("rubric", rubric, -0.35)
            self.tg.answer_callback(callback_id,"Причину сохранил")
            return
        if row.get("feedback"):
            self.tg.answer_callback(callback_id, "Уже оценено: %s"
                                    % render.VERDICT_LABEL.get(row["feedback"], ""))
            return

        # Terms are recomputed here rather than read from the verdict: the
        # heuristic keyword set is what the term weights are keyed by, and
        # without this the keyword half of the learning loop never fired.
        from . import score as scoring

        blob = "%s %s" % (row.get("title") or "", row.get("summary") or "")
        keywords = list(scoring._keyword_hits(blob.lower()).keys())
        self.store.set_feedback(nid, verdict, keywords)
        # learn: nudge this source and the terms the model/heuristic reacted to
        delta = 0.25 if verdict == "good" else -0.35
        if self.cfg.get("learning", True) and verdict == "known":
            self.store.bump_weight("late", row["source"], -0.25)
        elif self.cfg.get("learning", True):
            self.store.bump_weight("source", row["source"], delta)
            if verdict == "good":
                rubric = (pipeline.get_verdict(self.store, nid) or {}).get("rubric")
                self.store.bump_weight("rubric", rubric, 0.25)
            for term in keywords[:8]:
                self.store.bump_weight("kw", term, delta * 0.6)

        self.tg.answer_callback(
            callback_id, {"good":"Спасибо, учёл", "known":"Учёл задержку источника"}.get(verdict,"Учёл оценку"))

        if message_id:
            try:
                keyboard = render.remaining_keyboard(message.get("reply_markup"), nid)
                if verdict == "bad" and any(b.get("callback_data") in ("draft|%s" % nid, "facts|%s" % nid)
                                            for line in keyboard["inline_keyboard"] for b in line):
                    for choices in ((("t","Не моя тема"), ("v","Мало фактов")), (("a","Реклама"), ("r","Повтор"))):
                        keyboard["inline_keyboard"].append([
                            {"text":label, "callback_data":"why|%s|%s" % (code,nid)} for code,label in choices])
                self.tg.edit_keyboard(chat_id, message_id, keyboard)
            except Exception:
                pass
        self.log("feedback nid=%s verdict=%s source=%s" % (nid, verdict, row["source"]))

    def channel_post(self, message):
        chat = message.get("chat") or {}
        channel_id = chat.get("id")
        if comparison.handle(chat.get("username")) in comparison.channels(self.cfg):
            return
        if (chat.get("type") != "channel" or channel_id not in self.cfg.get("authorized_channel_ids", [])
                or message.get("forward_origin") or message.get("has_protected_content")):
            return
        text = (message.get("text") or message.get("caption") or "").strip()
        handle = chat.get("username")
        if not text or not handle or not message.get("date") or not message.get("message_id"):
            return
        source = "publisher:" + str(channel_id)
        url = "https://t.me/%s/%s" % (handle,message["message_id"])
        item = {"uid":source + ":" + str(message["message_id"]), "title":text.splitlines()[0][:150],
                "summary":text[:1400], "url":url, "source":source, "source_group":"publisher",
                "published":datetime.fromtimestamp(message["date"], timezone.utc).isoformat(), "extra":{}}
        if pipeline.is_fresh_enough(item, self.cfg):
            nid = self.store.add_item(item)
            if nid:
                self.store.assign_story(nid,item["title"],text,source,"publisher")
                self.store.touch_source_ok(source,"publisher")

    def poll_updates(self):
        offset = self.store.kv_get("update_offset")
        offset = int(offset) if offset else None
        try:
            updates = self.tg.get_updates(offset=offset, timeout=int(
                self.cfg.get("poll_timeout_seconds", 25)))
        except Exception as exc:
            self.log("getUpdates failed: %s" % exc)
            time.sleep(5)
            return
        for update in updates or []:
            offset = update["update_id"] + 1
            try:
                if "message" in update:
                    self.handle_message(update["message"])
                elif "channel_post" in update:
                    self.channel_post(update["channel_post"])
                elif "callback_query" in update:
                    self.handle_callback(update["callback_query"])
            except Exception:
                self.log("update handling failed:\n%s" % traceback.format_exc())
            # Persist per update: a crash mid-batch used to replay the whole
            # batch, including the commands already acted on.
            self.store.kv_set("update_offset", offset)

    # ------------------------------------------------------------------- loop
    def run(self):
        fast = self.fast_sources()
        self.log("runner started; chat_id=%s; llm=%s; sources=%d (fast lane: %d)"
                 % (self.chat_id or "not learned yet",
                    "on" if (self.llm and self.llm.enabled) else "off (heuristic only)",
                    len(self.sources), len(fast)))
        self.log("live: fast lane every %ss, full sweep every %ss, max age %sh"
                 % (self.cfg.get("fast_interval_seconds", 90),
                    self.cfg.get("fetch_interval_seconds", 900),
                    self.cfg.get("max_age_hours", 6)))
        # One blocking sweep first, so /digest-worthy state exists immediately
        # and bootstrap has real numbers; the worker takes over after that.
        self._worker_store = Store(self.store.path)
        if self.llm and hasattr(self.llm, "store"):
            from copy import copy
            self._worker_editor = copy(self.llm)
            self._worker_editor.store = self._worker_store
        self.start_worker()
        if comparison.channels(self.cfg):
            threading.Thread(target=comparison.monitor, args=(self.store.path, self.cfg, self._stop),
                             name="comparison", daemon=True).start()
        try:
            while True:
                # Separate guards: a card that fails to render or send must not
                # also make the bot deaf to /pause and the rating buttons.
                try:
                    self.finish_collections()
                    self.maybe_deliver()
                    self.scheduled_digest()
                    self.weekly_report()
                except KeyboardInterrupt:
                    raise
                except Exception:
                    self.log("delivery error:\n%s" % traceback.format_exc())
                try:
                    self.poll_updates()
                except KeyboardInterrupt:
                    raise
                except Exception:
                    self.log("loop error:\n%s" % traceback.format_exc())
                    time.sleep(10)
        except KeyboardInterrupt:
            self.log("stopped by user")
        finally:
            self._stop.set()
            self._wake.set()
            if self._worker:
                self._worker.join(timeout=5)
