"""Model and effort selection, scoped to one private topic and VS Code process."""
from dataclasses import dataclass, field
from pathlib import Path
import secrets
import time

from codex_link import project_window, request
from formatting import literal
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


def level(value):
    if value == "ultra":
        return "⚡ Ultra"
    label = EFFORTS.get(value)
    return f"{label} · {value}" if label else value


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
        if not self.model:
            text = "**Новый диалог**   ·   1 из 3\n\nВыберите модель"
            start = self.page * PAGE_SIZE
            for m in self.models[start:start+PAGE_SIZE]:
                rows.append([button(shorten(m["displayName"], 48), "model", m)])
            nav = []
            if self.page:
                nav.append(button("‹ Назад", "page", self.page - 1))
            if start + PAGE_SIZE < len(self.models):
                nav.append(button("Ещё ›", "page", self.page + 1))
            if nav:
                rows.append(nav)
            rows.append([button("Отмена", "cancel")])
        elif not self.effort:
            text = ("**Новый диалог**   ·   2 из 3\n\n" + literal(self.model["displayName"])
                    + "\nВыберите уровень рассуждения")
            for effort in self.model["efforts"]:
                mark = "  ★" if self.model["defaultEffort"] == effort else ""
                rows.append([button(level(effort) + mark, "level", effort)])
            if self.model["defaultEffort"]:
                text += "\n\n★ По умолчанию в Codex"
            rows.append([button("‹ Модель", "models"), button("Отмена", "cancel")])
        else:
            title = "**Подтвердите запуск**" if self.text else "**Новый диалог**   ·   3 из 3"
            text = title + "\n\n" + self.selection() + "\nТолько чтение"
            if self.text:
                text += "\n\n> " + literal(shorten(safe(self.text), 320))
                rows.append([button("Создать и запустить", "run")])
            else:
                text += "\n\nНажмите «Ответить» на это сообщение и напишите задачу."
            rows.append([button("Модель", "models"), button("Уровень", "levels")])
            rows.append([button("Отмена", "cancel")])
        self.mid = await tg.panel(topic, text, rows, self.mid)
        self.actions = actions

    async def launch(self):
        if await project_window(self.tid) != self.window:
            return "Окно проекта сменилось. " + EXPIRED
        try:
            result = await request(self.window, {"op": "new", "threadId": self.tid,
                                   "model": self.model["model"], "effort": self.effort, "text": self.text})
        except (OSError, ValueError):
            return UNCONFIRMED
        if result.get("ok") and result.get("threadId"):
            return "✓ **Диалог запущен**\n\n" + self.selection() + "\nОтвет появится в отдельной теме."
        if result.get("error") in ("unavailable", "mismatch", "catalog"):
            return "Codex не подтвердил модель и уровень. Задача не отправлена. Обновите выбор."
        return UNCONFIRMED


async def begin(bot, row):
    topic, tid = row["topic"], row["tid"]
    window = await project_window(tid)
    if not window:
        await bot.tg.send(topic, RESTART, CONTROLS)
        return
    try:
        result = await request(window, {"op": "models", "threadId": tid})
    except (OSError, ValueError):
        result = {}
    if not result.get("ok") or not result.get("models"):
        await bot.tg.send(topic, "Не удалось получить модели. " + RESTART, CONTROLS)
        return
    form = Picker(tid, window, result["models"])
    await form.render(bot.tg, topic)
    bot.new_prompts[topic] = form


async def tap(bot, row, data, mid):
    topic = row["topic"]
    form = bot.new_prompts.get(topic)
    if (not form or form.expires <= time.time() or form.tid != row["tid"]
            or form.mid != mid or data not in form.actions):
        await bot.tg.send(topic, EXPIRED, CONTROLS, True)
        return
    op, value = form.actions[data]
    if op in ("cancel", "run"):
        bot.new_prompts.pop(topic)
        status = await form.launch() if op == "run" else "Создание диалога отменено."
        await bot.tg.panel(topic, status, CONTROLS, mid)
        return
    if op == "page":
        form.page = value
    elif op in ("models", "model"):
        form.model, form.effort = value, None
    elif op in ("levels", "level"):
        form.effort = value
    await form.render(bot.tg, topic)


async def reply(bot, row, msg):
    topic = row["topic"]
    form = bot.new_prompts.get(topic)
    ref = msg.get("reply_to_message") or {}
    if (not form or ref.get("message_id") != form.mid or ref.get("message_thread_id") != topic
            or ref.get("from", {}).get("id") != bot.tg.bot_id or form.tid != row["tid"]):
        return False
    if form.expires <= time.time() or msg["date"] < time.time() - TTL:
        bot.new_prompts.pop(topic)
        await bot.tg.send(topic, EXPIRED, CONTROLS)
    elif not form.effort:
        await bot.tg.send(topic, "Сначала выберите модель и уровень рассуждения.", quiet=True)
    elif not msg["text"].strip() or len(msg["text"]) > 4096:
        await bot.tg.send(topic, "Пришлите от 1 до 4096 символов.", quiet=True)
    else:
        form.text = msg["text"]
        # The confirmation should be visible below the user's reply.
        form.mid = None
        await form.render(bot.tg, topic)
    return True
