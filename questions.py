"""Private question cards. Never turn permissions, credentials or tools into buttons."""
from dataclasses import dataclass, field
import json
import secrets
import time

import codex_link
import ui

from codex_link import STATE, active_sessions, live_action, request, Rejected
from formatting import literal
from storage import safe
from ui import shorten, CONTROLS

OPEN = "<send_user_message_question_reply>"
CLOSE = "</send_user_message_question_reply>"
STALE = "Вопрос уже закрыт или задача сменилась. Ответ не отправлен."
UNKNOWN = "Нет подтверждения доставки. Проверьте диалог в VS Code перед повтором."


def encoded(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def structured_reply(item_id, questions, answers):
    result = [{"questionItemId": encoded(["request_user_input_async", item_id, i]),
               "question": q["title"], "answer": answers[i]} for i, q in enumerate(questions)]
    return OPEN + "\n" + encoded(result) + "\n" + CLOSE


def pending(turn, questions):
    """Legacy history rewrites the IDs. Match the questions and later replies by title."""
    for item in reversed(turn["items"]):
        if item.get("type") == "agentMessage" and item.get("questions") == questions:
            return True
        if item.get("type") not in ("userMessage", "steeringUserMessage"):
            continue
        if (item.get("type") == "steeringUserMessage" and item.get("status") != "accepted"
                and not item.get("steerAcknowledged")):
            continue
        for part in item.get("content") or item.get("input") or []:
            text = part.get("text", "").strip()
            if text.startswith(OPEN) and text.endswith(CLOSE):
                try:
                    data = json.loads(text[len(OPEN):-len(CLOSE)])
                except ValueError:
                    continue
                for r in data if isinstance(data, list) else [data]:
                    if isinstance(r, dict) and any(r.get("question") == q["title"] for q in questions):
                        return False
    return False


@dataclass
class Card:
    tid: str
    turn: str
    questions: list
    binding: tuple | None = None
    rpc: str | None = None
    blocking: bool = False
    key: str = field(default_factory=lambda: secrets.token_hex(8))
    answers: list = field(default_factory=list)
    topic: int = 0
    mid: int = 0
    expires: float = field(default_factory=lambda: time.time() + 3600)

    def format(self):
        step = len(self.answers)
        prefix = f"q:{self.key}:{step}:"
        title = "🟠 **Codex ждёт ответа**" if self.blocking else "🟠 **Вопрос от Codex**"
        if step == len(self.questions):
            lines = ["**Проверить ответ**"]
            for q, answer in zip(self.questions, self.answers):
                lines.extend(["", literal(shorten(safe(q["title"]), 180)),
                              "> " + literal(shorten(safe(answer), 320))])
            if self.binding:
                button = "Отправить ответ"
            else:
                button = "Отправить в очередь"
                lines += ["", "Нет связи с активной задачей. Ответ пойдёт следующим сообщением."]
            return "\n".join(lines), [[(button, prefix + "send")], [("Изменить", prefix + "reset"),
                                                                   ("Отмена", prefix + "cancel")]]
        q = self.questions[step]
        if len(self.questions) > 1:
            title += f"   ·   {step + 1} из {len(self.questions)}"
        lines = [title, "", literal(safe(q["title"]))]
        rows = []
        for i, option in enumerate(q.get("options") or []):
            value = safe(option)
            desc = (q.get("descriptions") or {}).get(option)
            if desc or len(value) > 40:
                lines += ["", f"**{i+1}.**  " + literal(value)]
                if desc:
                    lines.append(literal(safe(desc)))
            rows.append([(f"{i+1}.  " + shorten(value, 38), prefix + str(i))])
        if q.get("free", True):
            rows.append([("✎ Свой ответ", prefix + "text")])
        if step:
            rows.append([("‹ Сначала", prefix + "reset")])
        return "\n".join(lines), rows

    async def deliver(self, codex):
        if self.rpc:
            packet = {"op": "answer", "key": self.rpc, "threadId": self.tid, "turnId": self.turn,
                      "answers": {q["id"]: answer for q, answer in zip(self.questions, self.answers)}}
            result = await request(self.binding[0], packet)
            return "✓ Ответ передан в Codex." if result.get("ok") else STALE
        turns = (await codex.turns(self.tid))["data"]
        if not turns or turns[0]["id"] != self.turn or not pending(turns[0], self.questions):
            return STALE
        current = (await active_sessions()).get(self.tid)
        if current != self.binding:
            return STALE
        if not self.binding:
            # This route is offered only by a separate, explicitly labelled queue button.
            text = "\n".join(f"Ответ на вопрос «{q['title']}» — {a}"
                             for q, a in zip(self.questions, self.answers))
            await codex.enqueue(self.tid, text)
            return "✓ Ответ добавлен в очередь. " + ui.load_status(await codex_link.ensure_loaded(self.tid))
        live = await request(self.binding[0], {"op": "async-id", "threadId": self.tid,
                                               "turnId": self.turn, "questions": self.questions})
        if not live.get("ok") or not live.get("id"):
            return STALE
        reply = structured_reply(live["id"], self.questions, self.answers)
        if len(reply) > 4096:
            return "Ответ слишком длинный. Ответьте в VS Code."
        status = await live_action(self.binding, "steer", self.tid, reply)
        return {"ok": "✓ Codex принял ответ.", "timeout": UNKNOWN}.get(status, STALE)


class Inbox:
    def __init__(self, bot):
        self.bot = bot
        self.cards = {}
        self.typing = {}

    def forget(self, topic):
        self.typing.pop(topic, None)
        self.cards = {k: c for k, c in self.cards.items() if c.topic != topic}

    async def show(self, card, reply=None):
        card.topic, card.mid = await self.bot.post(card.tid, *card.format(), reply=reply)
        self.cards[card.key] = card
        return card.topic, card.mid, int(time.time()), False

    async def history(self, tid, turn, questions, reply=None):
        if not pending(turn, questions):
            return
        binding = (await active_sessions()).get(tid)
        if binding and binding[1] != turn["id"]:
            return
        return await self.show(Card(tid, turn["id"], questions, binding), reply)

    async def poll(self):
        for key, card in list(self.cards.items()):
            if card.expires <= time.time():
                self.cards.pop(key, None)
        store = self.bot.s
        if not store.get("relay", True):
            return
        for path in (STATE / "bridge").glob("*.sock"):
            try:
                payload = await request(path, {"op": "questions"})
            except (OSError, ValueError):
                continue
            for raw in payload.get("pending", []):
                tid, turn = raw["threadId"], raw["turnId"]
                key = "rpc:" + raw["key"]
                row = store.dialog(tid)
                if (not row or row["muted"] or store.seen(tid, key) or not raw["questions"]
                        or any(q.get("isSecret") is not False for q in raw["questions"])):
                    continue
                fields = []
                for q in raw["questions"]:
                    choices = q.get("options") or []
                    fields.append(dict(id=q["id"], title=q["question"], free=q["isOther"] or not choices,
                                       options=[o["label"] for o in choices],
                                       descriptions={o["label"]: o["description"] for o in choices}))
                card = Card(tid, turn, fields, (path, turn), raw["key"], raw["isBlocking"])
                store.mark(tid, key, await self.show(card))

    async def edit(self, card):
        card.mid = await self.bot.tg.panel(card.topic, *card.format(), card.mid)
        self.typing.pop(card.topic, None)

    async def tap(self, row, data, mid):
        fields = data.split(":", 3)
        if len(fields) != 4:
            return
        _, key, step, op = fields
        card = self.cards.get(key)
        topic = row["topic"]
        if (not card or card.expires <= time.time() or row["tid"] != card.tid or card.topic != topic
                or card.mid != mid or str(len(card.answers)) != step):
            await self.bot.tg.send(topic, "Эта кнопка устарела. Проверьте последний вопрос.", CONTROLS, True)
            return
        if op == "reset":
            self.cards.pop(key, None)
            card.key = secrets.token_hex(8)
            self.cards[card.key] = card
            card.answers.clear()
        elif op == "cancel":
            self.cards.pop(key, None)
            self.typing.pop(topic, None)
            await self.bot.tg.panel(topic, "**Ответ отменён**\n\nМожно ответить в VS Code.", CONTROLS, mid)
            return
        elif len(card.answers) == len(card.questions):
            if op != "send":
                return
            self.cards.pop(key, None)
            try:
                result = await card.deliver(self.bot.codex)
            except (OSError, Rejected, ValueError, KeyError):
                result = UNKNOWN
            summary = "\n\n".join(literal(shorten(safe(q["title"]), 180)) + "\n> " + literal(shorten(safe(a), 320))
                                     for q, a in zip(card.questions, card.answers))
            await self.bot.tg.panel(topic, "**" + result + "**\n\n" + summary, CONTROLS, card.mid)
            return
        else:
            q = card.questions[len(card.answers)]
            opts = q.get("options") or []
            if op == "text" and q.get("free", True):
                self.typing[topic] = (key, time.time() + 600)
                await self.bot.tg.send(topic, "**Свой ответ**\n\nПришлите текст в эту тему в течение 10 минут. "
                                      "Перед отправкой в Codex вы сможете его проверить.", quiet=True)
                return
            if not op.isdecimal() or int(op) >= len(opts):
                return
            card.answers.append(opts[int(op)])
        await self.edit(card)

    async def text(self, row, msg):
        topic = row["topic"]
        target = self.typing.pop(topic, None)
        reply = msg.get("reply_to_message") or {}
        card = None
        if reply:
            card = next((c for c in self.cards.values() if c.topic == topic and
                         c.mid == reply.get("message_id") and reply.get("from", {}).get("id") == self.bot.tg.bot_id), None)
        elif target and target[1] > time.time():
            card = self.cards.get(target[0])
        if not card or card.tid != row["tid"] or card.topic != topic or card.expires <= time.time():
            return False
        step = len(card.answers)
        if (step >= len(card.questions) or not card.questions[step].get("free", True)
                or msg["date"] < time.time() - 600 or not msg["text"].strip()):
            await self.bot.tg.send(topic, "Выберите вариант под вопросом.", quiet=True)
            return True
        card.answers.append(msg["text"].strip())
        await self.edit(card)
        return True
