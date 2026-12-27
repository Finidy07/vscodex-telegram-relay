"""Model and effort selection, scoped to one private topic and VS Code process."""
from dataclasses import dataclass, field
from pathlib import Path
import secrets
import time

from codex_link import project_window, request
from formatting import literal
from i18n import tr
from storage import safe
from ui import CONTROLS, shorten

PAGE_SIZE = 9
TTL = 600
RESTART = ("Откройте исходный диалог в VS Code. Если вы только что обновили бота, "
           "перезагрузите окно редактора через Developer: Reload Window.")
EXPIRED = "Выбор устарел. Нажмите «Новый диалог» ещё раз."
UNCONFIRMED = "Запуск не подтверждён. Перед повтором проверьте список диалогов в VS Code."
EFFORTS = {
    "none": "Без рассуждения", "minimal": "Минимальный", "low": "Низкий",
    "medium": "Средний", "high": "Высокий", "xhigh": "Очень высокий",
    "max": "Максимальный", "persistent": "Длительный",
}


def restart_hint():
    return tr(RESTART, "Open the original chat in VS Code. If you just updated the bot, "
                       "run Developer: Reload Window in VS Code.")


def expired():
    return tr(EXPIRED, "This selection has expired. Tap “New chat” again.")


def unconfirmed():
    return tr(UNCONFIRMED, "Couldn’t confirm that the chat started. Check your chats in VS Code before retrying.")


def level(value):
    if value == "ultra":
        return "⚡ Ultra"
    label = EFFORTS.get(value)
    if not label:
        return value
    english = {"none": "No reasoning", "xhigh": "Extra high", "max": "Maximum"}
    return tr(f"{label} · {value}", english.get(value, value.capitalize()))


@dataclass
class Picker:
    tid: str
    window: Path
    models: list
    expires: float = field(default_factory=lambda: time.time() + TTL)
    mid: int | None = None
    model: dict | None = None
    effort: str | None = None
    text: str = ""
    page: int = 0
    actions: dict = field(default_factory=dict)

    def selection(self):
        return f"**{literal(self.model['displayName'])}**   ·   {literal(level(self.effort))}"

    async def render(self, tg, topic):
        # A fresh set per view makes forward, back and double-tap callbacks one-shot.
        nonce = secrets.token_hex(7)
        actions = {}

        def button(label, op, value=None):
            data = f"pick:{nonce}:{op}:{len(actions)}"
            actions[data] = (op, value)
            return label, data

        rows = []
        cancel = tr("Отмена", "Cancel")
        if not self.model:
            text = tr("**Новый диалог**   ·   1 из 3\n\nВыберите модель",
                      "**New chat**   ·   1 of 3\n\nChoose a model")
            start = self.page * PAGE_SIZE
            for m in self.models[start:start+PAGE_SIZE]:
                rows.append([button(shorten(m["displayName"], 48), "model", m)])
            nav = []
            if self.page:
                nav.append(button(tr("‹ Назад", "‹ Back"), "page", self.page - 1))
            if start + PAGE_SIZE < len(self.models):
                nav.append(button(tr("Ещё ›", "More ›"), "page", self.page + 1))
            if nav:
                rows.append(nav)
            rows.append([button(cancel, "cancel")])
        elif not self.effort:
            text = (tr("**Новый диалог**   ·   2 из 3", "**New chat**   ·   2 of 3")
                    + "\n\n" + literal(self.model["displayName"])
                    + "\n" + tr("Выберите уровень рассуждения", "Choose the reasoning effort"))
            for effort in self.model["efforts"]:
                mark = "  ★" if self.model["defaultEffort"] == effort else ""
                rows.append([button(level(effort) + mark, "level", effort)])
            if self.model["defaultEffort"]:
                text += "\n\n★ " + tr("По умолчанию в Codex", "Codex default")
            rows.append([button(tr("‹ Модель", "‹ Model"), "models"), button(cancel, "cancel")])
        else:
            title = (tr("**Подтвердите запуск**", "**Confirm new chat**") if self.text
                     else tr("**Новый диалог**   ·   3 из 3", "**New chat**   ·   3 of 3"))
            text = title + "\n\n" + self.selection() + "\n" + tr("Только чтение", "Read-only")
            if self.text:
                text += "\n\n> " + literal(shorten(safe(self.text), 320))
                rows.append([button(tr("Создать и запустить", "Create and start"), "run")])
            else:
                text += "\n\n" + tr("Нажмите «Ответить» на это сообщение и напишите задачу.",
                                  "Tap “Reply” on this message and describe your task.")
            rows.append([button(tr("Модель", "Model"), "models"), button(tr("Уровень", "Effort"), "levels")])
            rows.append([button(cancel, "cancel")])
        self.mid = await tg.panel(topic, text, rows, self.mid)
        self.actions = actions

    async def launch(self):
        if await project_window(self.tid) != self.window:
            return tr("Окно проекта сменилось. ", "The project window changed. ") + expired()
        try:
            result = await request(self.window, {"op": "new", "threadId": self.tid,
                                   "model": self.model["model"], "effort": self.effort, "text": self.text})
        except (OSError, ValueError):
            return unconfirmed()
        if result.get("ok") and result.get("threadId"):
            return (tr("✓ **Диалог запущен**", "✓ **Chat started**") + "\n\n" + self.selection()
                    + "\n" + tr("Ответ появится в отдельной теме.", "The reply will appear in a separate topic."))
        if result.get("error") in ("unavailable", "mismatch", "catalog"):
            return tr("Codex не подтвердил модель и уровень. Задача не отправлена. Обновите выбор.",
                      "Codex couldn’t confirm the model and reasoning effort. Your task wasn’t sent. Choose again.")
        return unconfirmed()


async def show(bot, topic, form):
    await form.render(bot.tg, topic)
    bot.s.mark_form(form.tid, topic, form.mid)


async def begin(bot, row):
    topic, tid = row["topic"], row["tid"]
    window = await project_window(tid)
    if not window:
        await bot.tg.send(topic, restart_hint(), CONTROLS)
        return
    try:
        result = await request(window, {"op": "models", "threadId": tid})
    except (OSError, ValueError):
        result = {}
    if not result.get("ok") or not result.get("models"):
        await bot.tg.send(topic, tr("Не удалось получить модели. ", "Couldn’t load the models. ") + restart_hint(), CONTROLS)
        return
    form = Picker(tid, window, result["models"])
    await show(bot, topic, form)
    bot.new_prompts[topic] = form


async def tap(bot, row, data, mid):
    topic = row["topic"]
    form = bot.new_prompts.get(topic)
    if (not form or form.expires <= time.time() or form.tid != row["tid"]
            or form.mid != mid or data not in form.actions):
        await bot.tg.send(topic, expired(), CONTROLS, True)
        return
    op, value = form.actions[data]
    if op in ("cancel", "run"):
        bot.new_prompts.pop(topic)
        status = await form.launch() if op == "run" else tr("Создание диалога отменено.", "New chat canceled.")
        await bot.tg.panel(topic, status, CONTROLS, mid)
        return
    if op == "page":
        form.page = value
    elif op in ("models", "model"):
        form.model, form.effort = value, None
    elif op in ("levels", "level"):
        form.effort = value
    await show(bot, topic, form)


async def reply(bot, row, msg):
    topic = row["topic"]
    form = bot.new_prompts.get(topic)
    ref = msg.get("reply_to_message") or {}
    if (form and form.tid == row["tid"] and form.expires > time.time() and form.effort
            and not form.text and not ref):
        await bot.tg.send(topic, tr("Ответьте на приглашение «Новый диалог» через «Ответить» или отмените создание диалога. Текст не отправлен.",
                                    "Reply directly to the new chat prompt or cancel it first. Your text was not sent."), quiet=True)
        return True
    if (not form or ref.get("message_id") != form.mid or ref.get("message_thread_id") != topic
            or ref.get("from", {}).get("id") != bot.tg.bot_id or form.tid != row["tid"]):
        return False
    if form.expires <= time.time() or msg["date"] < time.time() - TTL:
        bot.new_prompts.pop(topic)
        await bot.tg.send(topic, expired(), CONTROLS)
    elif not form.effort:
        await bot.tg.send(topic, tr("Сначала выберите модель и уровень рассуждения.",
                                    "Choose a model and reasoning effort first."), quiet=True)
    elif not msg["text"].strip() or len(msg["text"]) > 4096:
        await bot.tg.send(topic, tr("Пришлите от 1 до 4096 символов.",
                                    "Send between 1 and 4,096 characters."), quiet=True)
    else:
        form.text = msg["text"]
        # The confirmation should be visible below the user's reply.
        form.mid = None
        await show(bot, topic, form)
    return True
