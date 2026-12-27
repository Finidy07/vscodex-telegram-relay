#!/usr/bin/python3
"""Private, button-driven Telegram companion for VS Code in WSL."""
import asyncio
import fcntl
import logging
import os
import secrets
import signal
import sys
import time

from codex_link import STATE, Observer, Rejected, active_sessions, live_action, ensure_loaded
import limits
import i18n
from i18n import tr
from storage import PAGE_SIZE, Store, name, safe, visible, public_items, fingerprint, after_steer
from formatting import literal
import ui
import new_dialog
from questions import Inbox
from ui import HOME, PANEL, CONTROLS
from telegram_api import Telegram, ApiError, authorized
import settings


LIFETIME = 600
RETRY_LOOKUP = {"offline", "busy", "cold", "project"}


def now():
    return int(time.time())


class Bot:
    def __init__(self, tg, codex, store):
        self.tg, self.codex, self.s = tg, codex, store
        self.select_language(store.get("language", "ru"))
        self.drafts = {}
        self.new_prompts = {}
        self.topic_lock = asyncio.Lock()
        self.quota_lock = asyncio.Lock()
        self.pages = {}
        self.watch = {}
        self.retry_scan = {}
        self.pending_loads = {}
        self.load_lock = asyncio.Lock()
        self.started = now()
        self.home = None

        self.retry_topics = 0
        self.inbox = Inbox(self)

    def forget(self, tid, topic):
        self.pending_loads.pop(tid, None)
        self.s.unbind(tid, topic)
        self.inbox.forget(topic)
        self.new_prompts.pop(topic, None)
        self.drafts = {k: v for k, v in self.drafts.items() if v[1] != topic}

    async def trim(self):
        # Caller holds topic_lock across delivery, deletion and unbinding.
        if not self.home or self.retry_topics > now():
            return
        rooms = [r for r in self.s.recent(bound=True) if r["topic"] != self.home]
        for old in reversed(rooms[self.s.max_topics:]):
            try:
                await self.tg.remove_topic(old["topic"])
            except (ApiError, OSError, RuntimeError) as exc:
                logging.warning("Topic cleanup postponed (%s)", type(exc).__name__)
                self.retry_topics = now() + 60
                break
            self.forget(old["tid"], old["topic"])

    async def refresh_names(self):
        async with self.topic_lock:
            await self.trim()
            for row in self.s.recent(bound=True):
                topic = row["topic"]
                key = "label:" + str(topic)
                label = ui.label(row)
                if topic == self.home or self.s.get(key) == label:
                    continue
                try:
                    await self.tg.rename(topic, label)
                    self.s.put(key, label)
                except ApiError as exc:
                    if exc.missing_topic:
                        self.forget(row["tid"], topic)
                    else:
                        logging.warning("Topic rename postponed (%s)", exc.code)

    async def post(self, tid, body, rows=None, quiet=False, *, reply=None):
        async with self.topic_lock:
            for attempt in range(2):
                row = self.s.dialog(tid)
                topic = row["topic"]
                if not topic:
                    label = ui.label(row)
                    topic = await self.tg.topic(label)
                    self.s.db.execute("UPDATE dialogs SET topic=? WHERE tid=?", (topic, tid))
                    self.s.put("label:" + str(topic), label)
                try:
                    target = reply.get("mid") if reply and reply["topic"] == topic else None
                    mid = await self.tg.send(topic, body, rows, quiet, reply_to=target)
                except ApiError as exc:
                    if not exc.missing_topic or attempt:
                        raise
                    self.forget(tid, topic)
                    continue
                self.s.touch(tid)
                await self.trim()
                return topic, mid

    async def panel(self, topic, text, rows, source=None):
        # Only edit a dedicated panel, never a delivered answer, alert or user prompt.
        key = "panel:" + str(topic)
        previous = source if source and source == self.s.get(key) else None
        mid = await self.tg.panel(topic, text, rows, previous)
        self.s.put(key, mid)

    @staticmethod
    def select_language(code):
        i18n.set_language(code)
        ui.refresh_buttons()

    @staticmethod
    def control_title():
        return tr("Codex · Управление и лимиты", "Codex · Controls and limits")

    async def language_menu(self, topic, source=None):
        await self.panel(topic, "🌐 **English / Русский**\n\nChoose your language · Выберите язык",
                         [[("English", "language:en"), ("Русский", "language:ru")]], source)

    async def sync_control_title(self):
        title = self.control_title()
        if self.home and self.s.get("control_title") != title:
            try:
                await self.tg.rename(self.home, title)
                self.s.put("control_title", title)
            except (ApiError, OSError):
                logging.warning("Could not rename the control topic")

    async def setup(self):
        self.home = self.s.get("control")
        if not self.home:
            self.home = await self.tg.topic(self.control_title())
            self.s.put("control", self.home)
            self.s.put("control_title", self.control_title())
        await self.sync_control_title()
        await self.scan(initial=True)
        if not self.s.get("language"):
            await self.language_menu(self.home)
        elif self.s.get("panel_language") != i18n.language():
            await self.panel(self.home, ui.dashboard(self.s, await active_sessions()), HOME)
            self.s.put("panel_language", i18n.language())
        logging.info("Telegram ready. Private topics enabled. Observer online.")

    def index(self, data):
        for row in data:
            if row.get("source") == "vscode" and not row.get("parentThreadId"):
                self.s.remember(row["id"], name(row), row["updatedAt"])

    async def scan(self, initial=False):
        stamp = now()
        page = await self.codex.threads()
        if self.pages.get(0) != page.get("nextCursor"):
            self.pages.clear()
        self.pages[0] = page.get("nextCursor")
        self.index(page["data"])
        active = await active_sessions()
        new_store = not self.s.get("initialized")
        cutoff = self.s.get("last_scan", self.started)
        # The app server can drop an active turn before its last items reach the history index.
        self.watch = {tid: until for tid, until in self.watch.items() if until > stamp}
        self.watch.update({tid: stamp + 90 for tid in active})
        for row in self.s.recent(bound=True):
            until = row["touched"] // 1000000 + 90
            if until > stamp:
                self.watch.setdefault(row["tid"], until)
        targets = dict.fromkeys([*(m["id"] for m in reversed(page["data"])),
                                 *self.watch, *self.retry_scan])
        for tid in targets:
            row = self.s.dialog(tid)
            if not row:
                continue
            scanned, updated = row["scanned"], row["updated"]
            if tid not in self.watch and tid not in self.retry_scan:
                if scanned is None and updated < cutoff - (3600 if new_store else 10):
                    continue
                if not initial and scanned == updated and updated < stamp - 20:
                    continue
            seed, since, due, delay = self.retry_scan.get(tid, (new_store, cutoff, 0, 4))
            if stamp < due:
                continue
            try:
                await self.observe(row, seed, since)
            except (Rejected, ApiError, OSError, ValueError, KeyError) as exc:
                self.retry_scan[tid] = seed, since, stamp + delay, min(300, delay * 2)
                logging.warning("Dialog …%s deferred (%s %s)", tid[-6:], type(exc).__name__,
                                getattr(exc, "code", ""))
                continue
            self.retry_scan.pop(tid, None)
            self.s.db.execute("UPDATE dialogs SET scanned=? WHERE tid=?", (updated, tid))
        self.s.put("last_scan", stamp)
        self.s.put("initialized", True)

    async def observe(self, row, initial, cutoff):
        tid = row["tid"]
        head = self.s.get("head:" + tid)
        cursor = None
        turns = []
        while True:
            page = await self.codex.turns(tid, cursor)
            stop = False
            for turn in page["data"]:
                if initial:
                    # At installation seed only the latest turn. Never export past conversations.
                    turns.append((turn, False))
                    stop = True
                    break
                same = head == turn["id"]
                if not same and (turn.get("startedAt") or 0) < cutoff - 10:
                    # Reopening an older thread must not post its historical answers.
                    if not turns:
                        turns.append((turn, (turn.get("completedAt") or 0) >= cutoff))
                    stop = True
                    break
                turns.append((turn, True))
                if same:
                    stop = True
                    break
            cursor = page.get("nextCursor")
            if stop or not cursor:
                break
        for turn, send in reversed(turns):
            follow = self.s.get("follow:" + tid)
            first = after_steer(turn, follow)
            for key, body, item in public_items(turn):
                if self.s.seen(tid, key):
                    continue
                receipt = None
                reply = follow if item is first else None
                if (send or reply) and not row["muted"] and self.s.get("relay", True):
                    if item.get("questions") and turn is turns[0][0]:
                        receipt = await self.inbox.history(tid, turn, item["questions"], reply=reply)
                    else:
                        quiet = not reply and body.startswith(("**💬", "**💡", "**📋", "**✍️"))
                        buttons = None if quiet else CONTROLS
                        if item.get("phase") == "final_answer" and body.rstrip().endswith("?"):
                            body = body.replace("**✅ Ответ**", "🟠 **Вопрос от Codex**", 1)
                            buttons = [[(tr("✎ Ответить", "✎ Reply"), "reply"), (tr("☰ Управление", "☰ Controls"), "controls")]]
                        topic, mid = await self.post(tid, ui.dialog_message(row, body), buttons,
                                                     quiet=quiet, reply=reply)
                        if type(mid) is int:
                            receipt = (topic, mid, now(), quiet)
                self.s.mark(tid, key, receipt)
                if reply and self.s.get("follow:" + tid) == reply:
                    self.s.put("follow:" + tid, None)
            self.s.put("head:" + tid, turn["id"])

    async def quota(self):
        async with self.quota_lock:
            snapshot = await self.codex.quota()
            state, changes = limits.update(self.s.get("quota", {}), snapshot, now())
            if changes and self.s.get("alerts", True):
                await self.tg.send(self.home, "\n\n".join(changes), PANEL)
            self.s.put("quota", state)
            self.s.put("quota_at", now())
            return tr("**Лимиты Codex**   ·   ", "**Codex limits**   ·   ") + ui.clock(now()) + "\n\n" + limits.bars(state)

    async def periodic(self, op, seconds):
        while True:
            try:
                await op()
            except Exception as e:
                if self.codex.reader.done() or self.codex.proc.returncode is not None:
                    raise RuntimeError("Observer closed") from None
                logging.warning("%s failed (%s), will retry", op.__name__, type(e).__name__)
            await asyncio.sleep(seconds)

    async def dialogs(self, topic, offset=0, source=None):
        dialogs = self.s.recent(offset)
        if len(dialogs) <= PAGE_SIZE and self.pages:
            number = max(self.pages)
            if self.pages[number]:
                page = await self.codex.threads(self.pages[number])
                self.pages[number + 1] = page.get("nextCursor")
                self.index(page["data"])
                dialogs = self.s.recent(offset)
        active = await active_sessions()
        rows = []
        for d in dialogs[:PAGE_SIZE]:
            mark = "🟢" if d["tid"] in active else "↗" if d["topic"] else "＋"
            rows.append([(mark + "  " + ui.label(d, 40), ui.destination(d))])
        nav = []
        if offset:
            nav.append((tr("‹ Назад", "‹ Back"), f"dialogs:{max(0,offset-PAGE_SIZE)}"))
        if len(dialogs) > PAGE_SIZE:
            nav.append((tr("Ещё ›", "More ›"), f"dialogs:{offset+PAGE_SIZE}"))
        if nav:
            rows.append(nav)
        title = tr("**Диалоги**", "**Chats**") + f"   ·   {offset // PAGE_SIZE + 1}"
        info = (tr("↗  Открыть тему     ＋  Создать тему", "↗  Open topic     ＋  Create topic") if dialogs else tr("Нет доступных диалогов.", "No chats available."))
        await self.panel(topic, title + "\n\n" + info, rows + [[(tr("‹ Главная", "‹ Home"), "menu")]], source)

    def draft(self, topic, tid, action, binding, text="", mid=None):
        self.drafts = {k: v for k, v in self.drafts.items() if v[0] > now()}
        key = secrets.token_hex(8)
        self.drafts[key] = (now() + LIFETIME, topic, tid, action, binding, text, mid)
        return key

    async def compose(self, row, msg):
        topic, tid = row["topic"], row["tid"]
        text = msg["text"].strip()
        if not text or len(text) > 4096 or msg["date"] < now() - LIFETIME:
            await self.tg.send(topic, tr("Пришлите свежее сообщение от 1 до 4096 символов.", "Send a new message of 1 to 4096 characters."), PANEL)
            return
        binding = (await active_sessions()).get(tid)
        key = self.draft(topic, tid, "write", binding, text, msg.get("message_id"))
        choices = [[(tr("В очередь", "Add to queue"), "enqueue:" + key), (tr("Отмена", "Cancel"), "cancel:" + key)]]
        if binding:
            choices.insert(0, [(tr("⚡ Скорректировать сейчас", "⚡ Steer now"), "steer:" + key)])
        hint = tr("Задача выполняется", "Task in progress") if binding else tr("Доступна очередь", "Ready to queue")
        preview = literal(ui.shorten(safe(text), 160))
        await self.tg.send(topic, f"**{hint}**   ·   " + tr("10 мин", "10 min") + f"\n\n> {preview}", choices, True)

    async def load_dialog(self, tid, submitted=None):
        """Defer only a lookup that failed before a resume RPC was sent."""
        async with self.load_lock:
            self.pending_loads.pop(tid, None)
            state = await ensure_loaded(tid)
            if state in RETRY_LOOKUP:
                try:
                    ids = tuple(q["id"] for q in await self.codex.queued(tid))
                except (OSError, Rejected, ValueError, KeyError):
                    ids = ()
                if ids and (submitted is None or submitted in ids):
                    self.pending_loads[tid] = (now() + LIFETIME, ids)
            return ui.load_status(state, tid in self.pending_loads)

    async def retry_loads(self):
        for tid in list(self.pending_loads):
            async with self.load_lock:
                pending = self.pending_loads.get(tid)
                if not pending:
                    continue
                expires, expected = pending
                if now() >= expires:
                    self.pending_loads.pop(tid, None)
                    continue
                try:
                    ids = tuple(q["id"] for q in await self.codex.queued(tid))
                except (OSError, Rejected, ValueError, KeyError):
                    continue
                if tid not in self.pending_loads:
                    continue
                # A changed queue invalidates this request. Never retry a resume with an unknown outcome.
                self.pending_loads.pop(tid)
                if ids != expected or now() >= expires:
                    continue
                state = await ensure_loaded(tid)
                if state in RETRY_LOOKUP and self.s.dialog(tid)["topic"]:
                    self.pending_loads[tid] = pending

    async def apply(self, topic, tid, op, key):
        draft = self.drafts.get(key)
        if not draft or draft[1:3] != (topic, tid) or draft[0] < now():
            return tr("Кнопка устарела. Пришлите сообщение заново.", "This button has expired. Send the message again.")
        _, _, _, kind, binding, text, mid = draft
        if op == "cancel":
            self.drafts.pop(key)
            return tr("Отменено.", "Cancelled.")
        if kind == "write" and op in ("enqueue", "steer"):
            if op == "steer" and not binding:
                return tr("Нет привязки к текущей задаче. В очередь ничего не отправлено.", "No active task is linked. Nothing was queued.")
        elif kind != op or op != "stop":
            return tr("Неверная кнопка.", "Invalid button.")
        self.drafts.pop(key)
        if op == "enqueue":
            submitted = await self.codex.enqueue(tid, text)
            return tr("🕓 Добавлено в очередь. ", "🕓 Added to queue. ") + await self.load_dialog(tid, submitted)
        if op == "steer":
            # Install the marker before the RPC. A reply can arrive before its acknowledgement.
            previous = self.s.get("follow:" + tid)
            marker = {"turn": binding[1], "hash": fingerprint(text), "topic": topic, "mid": mid}
            self.s.put("follow:" + tid, marker)
            self.watch[tid] = now() + 90
        result = await live_action(binding, op, tid, text)
        if op == "steer" and result not in ("ok", "timeout"):
            if self.s.get("follow:" + tid) == marker:
                self.s.put("follow:" + tid, previous)
        if result == "ok":
            return tr("⚡ Codex принял корректировку.", "⚡ Codex accepted your correction.") if op == "steer" else tr("⏹ Codex принял запрос остановки.", "⏹ Codex accepted your stop request.")
        if result == "timeout":
            return tr("Нет подтверждения от VS Code. Проверьте диалог перед повтором. Очередь не менялась.", "No confirmation from VS Code. Check the chat before retrying. The queue is unchanged.")
        return tr("Текущая задача сменилась или недоступна. В очередь ничего не отправлено.", "The task changed or is unavailable. Nothing was queued.")

    async def buttons(self, topic, row, data, source=None):
        op, _, arg = data.partition(":")
        if op == "language" and not arg:
            await self.language_menu(topic, source)
        elif op == "language" and arg in ("en", "ru"):
            self.s.put("language", arg)
            self.select_language(arg)
            await self.sync_control_title()
            await self.panel(topic, ui.dashboard(self.s, await active_sessions()), HOME, source)
            self.s.put("panel_language", arg)
        elif op == "menu":
            await self.panel(topic, ui.dashboard(self.s, await active_sessions()), HOME, source)
        elif op == "dialogs" and arg.isdecimal():
            await self.dialogs(topic, int(arg), source)
        elif op == "active":
            live = await active_sessions()
            rows = []
            for key in live:
                d = self.s.dialog(key)
                if d:
                    rows.append([("🟢  " + ui.label(d, 40), ui.destination(d))])
            text = tr("**В работе**", "**Active**") + (f"   ·   {len(rows)}" if rows else tr("\n\nАктивных задач пока не видно.", "\n\nNo active tasks found."))
            await self.panel(topic, text, rows + [[(tr("Обновить", "Refresh"), "active"), (tr("‹ Главная", "‹ Home"), "menu")]], source)
        elif op == "limits":
            snapshot = await self.quota()
            await self.panel(topic, snapshot, [[(tr("Обновить", "Refresh"), "limits"), (tr("‹ Главная", "‹ Home"), "menu")]], source)
        elif op in ("settings", "relay", "alerts"):
            if op != "settings":
                self.s.put(op, not self.s.get(op, True))
            await self.panel(topic, *ui.settings(self.s), source)
        elif op == "open" and arg.isdecimal():
            d = self.s.find(index=int(arg))
            if d:
                active = d["tid"] in await active_sessions()
                target, mid = await self.post(d["tid"], *ui.controls(d, active))
                self.s.put("panel:" + str(target), mid)
                if topic in (None, self.home) or self.s.find(topic=topic):
                    await self.panel(topic, tr("**Тема открыта**\n\n", "**Topic opened**\n\n") + literal(ui.label(d)),
                                     [[(tr("Перейти в тему ↗", "Open topic ↗"), f"topic:{target}")]] + PANEL, source)
        elif row:
            tid = row["tid"]
            if op in ("controls", "mute"):
                if op == "mute":
                    self.s.db.execute("UPDATE dialogs SET muted=1-muted WHERE tid=?", (tid,))
                d = self.s.dialog(tid)
                await self.panel(topic, *ui.controls(d, tid in await active_sessions()), source)
            elif op == "reply":
                await self.tg.send(topic, tr(
                    "**Ответ для Codex**\n\nНапишите сообщение в эту тему и выберите способ отправки.",
                    "**Reply to Codex**\n\nEnter your message in this topic and choose how to send it."), quiet=True)
            elif op == "load":
                await self.tg.send(topic, await self.load_dialog(tid), CONTROLS)
            elif op == "history":
                page = await self.codex.turns(tid)
                recent = [text for t in reversed(page["data"]) for _, text in visible(t)]
                await self.tg.send(topic, ui.history(row, recent), CONTROLS)
            elif op == "queue":
                queued = await self.codex.queued(tid)
                lines = [literal(safe(" ".join(i.get("text", "") for i in q["input"]))[:150]) for q in queued[:8]]
                await self.tg.send(topic, tr("**В очереди**", "**Queued**") + f"   ·   {len(queued)}" + "".join("\n• " + l for l in lines),
                                   CONTROLS)
            elif op == "stop" and not arg:
                binding = (await active_sessions()).get(tid)
                if not binding:
                    await self.tg.send(topic, tr("Активная задача не найдена.", "No active task found."), PANEL)
                    return
                key = self.draft(topic, tid, "stop", binding)
                await self.tg.send(topic, tr("Остановить текущую задачу в этом диалоге?", "Stop the current task in this chat?"),
                                   [[(tr("Да, остановить", "Yes, stop"), "stop:" + key), (tr("Отмена", "Cancel"), "cancel:" + key)]])
            elif op == "new":
                await new_dialog.begin(self, row)
            elif op == "pick":
                await new_dialog.tap(self, row, data, source)
            elif op in ("steer", "enqueue", "stop", "cancel"):
                try:
                    result = await self.apply(topic, tid, op, arg)
                except Rejected:
                    result = tr("Codex отклонил запрос. Проверьте диалог в VS Code.", "Codex rejected the request. Check the chat in VS Code.")
                except (OSError, ValueError, KeyError):
                    result = tr("Нет подтверждения доставки. Проверьте диалог в VS Code перед повтором.", "Delivery unconfirmed. Check the chat in VS Code before retrying.")
                await self.tg.send(topic, result, [[(tr("☰ Управление", "☰ Controls"), "controls")]], True)

    async def handle(self, update):
        if not authorized(update, self.tg.owner, self.tg.bot_id):
            return
        query = update.get("callback_query")
        msg = query["message"] if query else update["message"]
        topic = msg.get("message_thread_id")
        async with self.topic_lock:
            row = self.s.find(topic=topic) if topic else None
            if row and (query or msg.get("text")):
                self.s.touch(row["tid"])
        if query:
            try:
                await self.tg.call("answerCallbackQuery", callback_query_id=query["id"])
            except ApiError:
                return
            if row and query.get("data", "").startswith("q:"):
                await self.inbox.tap(row, query["data"], msg["message_id"])
            elif row or topic in (None, self.home, 1):
                await self.buttons(topic, row, query.get("data", ""), msg["message_id"])
        elif msg.get("text"):
            if topic not in (None, self.home, 1) and not row:
                return
            command = msg["text"].split("@")[0].strip()
            if command in ("/start", "/language"):
                await self.language_menu(topic)
            elif not row or command == "/menu":
                await self.panel(topic, ui.dashboard(self.s, await active_sessions()), HOME)
            elif await new_dialog.reply(self, row, msg):
                return
            elif not await self.inbox.text(row, msg):
                await self.compose(row, msg)

    async def poll(self):
        delay = 1
        while True:
            try:
                events = await self.tg.call("getUpdates", offset=self.s.get("offset", 0), timeout=10)
                for update in events:
                    if update["update_id"] < self.s.get("offset", 0):
                        continue
                    # At-most-once action delivery. Never automatically repeat a prompt after a crash.
                    self.s.put("offset", update["update_id"] + 1)
                    await self.handle(update)
                delay = 1
            except Exception as exc:
                if isinstance(exc, ApiError) and exc.code in (401, 409):
                    raise
                logging.warning("Input failed (%s), will retry", type(exc).__name__)
                await asyncio.sleep(delay)
                delay = min(60, delay * 2)


async def main():
    os.umask(0o077)
    config = settings.load()
    limits.DISPLAY_TZ = settings.ZoneInfo(config.timezone)
    settings.private_dir(STATE)
    instance = (STATE / "bot.lock").open("a")
    fcntl.flock(instance, fcntl.LOCK_EX | fcntl.LOCK_NB)
    tg = Telegram(settings.validate_token(settings.private_read(settings.TOKEN)), config.owner_id)
    await tg.check(expected_id=config.bot_id)
    observer = Observer()
    bot = Bot(tg, observer, Store(config.database, config.max_topics))
    quit_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, quit_event.set)
    tasks = []
    try:
        await observer.open()
        await bot.setup()
        tasks = [asyncio.create_task(job) for job in (
            bot.poll(), bot.periodic(bot.scan, 4), bot.periodic(bot.quota, 60),
            bot.periodic(bot.refresh_names, 60), bot.periodic(bot.inbox.poll, 3),
            bot.periodic(bot.retry_loads, 5), quit_event.wait())]
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await observer.close()
        bot.s.db.close()
        instance.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        asyncio.run(main())
    except settings.SetupError as err:
        logging.error("%s", err)
        sys.exit(78)
    except Exception as err:
        code = err.code if isinstance(err, ApiError) else None
        logging.error("Service stopped (%s %s)", type(err).__name__, code or "")
        sys.exit(78 if code in (401, 403, 409) else 1)
