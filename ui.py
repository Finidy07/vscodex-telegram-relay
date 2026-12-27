"""Private Telegram views. Callback data uses local IDs, never dialog text."""
from datetime import datetime
from formatting import literal
import limits

HOME = [[("Диалоги", "dialogs:0"), ("⚡ В работе", "active")],
        [("◫ Лимиты", "limits"), ("⚙ Настройки", "settings")]]
PANEL = [[("Диалоги", "dialogs:0"), ("⌂ Главная", "menu")]]
CONTROLS = [[("☰ Управление", "controls"), ("История", "history")]]


def shorten(text, width):
    text = " ".join(text.split())
    return text if len(text) <= width else text[:width-1].rstrip() + "…"


def label(row, width=65):
    project, sep, title = row["title"].partition(" · ")
    if not sep:
        return shorten(project, width)
    project = shorten(project, min(16, width // 3))
    return project + sep + shorten(title, width - len(project) - len(sep))


def clock(ts):
    return datetime.fromtimestamp(ts, limits.DISPLAY_TZ).strftime("%H:%M %Z")


def dashboard(s, active):
    topics = s.recent(bound=True)
    lines = ["**Codex**   ·   VS Code  /  WSL", "",
             f"Темы   **{len(topics)} из {s.max_topics}**"]
    if active:
        lines[-1] += f"      В работе   **{len(active)}**"
    if topics:
        lines.append("")
        for row in topics:
            mark = "🟢" if row["tid"] in active else "🔕" if row["muted"] else "▫️"
            lines.append(mark + "  " + literal(label(row, 43)))
    else:
        lines.append("Выберите диалог, чтобы открыть его в Telegram.")
    if state := s.get("quota"):
        lines += ["", limits.bars(state, compact=True)]
        if ts := s.get("quota_at"):
            lines.append("Обновлено в " + clock(ts))
    return "\n".join(lines)


def settings(s):
    def flag(k):
        return "🟢" if s.get(k, True) else "⚪"
    return ("**Настройки**\n\nНажмите на переключатель, чтобы изменить уведомления.\n\n"
            f"В Telegram остаются **{s.max_topics} последних тем**. "
            "Когда появится следующая, бот удалит самую старую вместе с сообщениями. "
            "Переписка в VS Code сохранится.",
            [[(flag("relay") + " Ответы и ход работы", "relay")],
             [(flag("alerts") + " Изменения лимитов", "alerts")],
             [("‹ Главная", "menu")]])


def controls(row, active):
    hint = ("🟢 Задача выполняется\n\nОтправьте уточнение и нажмите **Скорректировать сейчас**."
            if active else "Нажмите **В очередь** после ввода текста. Бот загрузит диалог в открытом проекте VS Code. "
            "Если в очереди уже есть сообщения, загрузка запустит их обработку.")
    rows = [[("История", "history"), ("Очередь", "queue")],
            [("＋ Новый диалог", "new"), ("🔔 Включить" if row["muted"] else "🔕 Тишина", "mute")]]
    if active:
        rows.append([("Остановить задачу", "stop")])
    else:
        rows.append([("↥ Загрузить в Codex", "load")])
    return "**" + literal(label(row)) + "**\n\n" + hint, rows + PANEL


def destination(row):
    return f"topic:{row['topic']}" if row["topic"] else f"open:{row['idx']}"


def load_status(state, waiting=False):
    return {
        "resumed": "Диалог загружен в Codex.",
        "active": "Задача выполняется.",
        "idle": "Диалог уже загружен в Codex.",
        "cold": "После запуска адаптер ещё не видит проект. Откройте любой диалог Codex этого проекта в VS Code.",
        "project": "Откройте любой диалог Codex из нужного проекта в VS Code.",
        "offline": "Нет связи с адаптером. Откройте окно VS Code в WSL с нужным проектом.",
        "busy": "Адаптер сейчас занят.",
        "stale": "Диалог недоступен. Проверьте его состояние в VS Code.",
        "rejected": "Адаптер отклонил проверку. После обновления выполните Developer: Reload Window в VS Code.",
        "ambiguous": "Подходят несколько окон VS Code. Выберите диалог в нужном окне.",
    }.get(state, "Загрузка не подтверждена. Проверьте очередь перед повторной отправкой.") + (
        "\n\nСообщение уже в очереди. В течение 10 минут я проверю подключение и загружу диалог автоматически."
        if waiting else "")


def dialog_message(row, body):
    """Keep the original event fingerprint independent of Telegram presentation."""
    heading, separator, text = body.partition("\n\n")
    if not separator or heading not in (
            "**💬 Ход работы**", "**✅ Ответ**", "**✍️ Промежуточный ответ**", "🟠 **Вопрос от Codex**"):
        return body
    name = row["title"].partition(" · ")[2] or row["title"]
    return f"{heading}\n> {literal(shorten(name, 70))}\n\n{text}"


def history(row, recent, limit=6000):
    """Trim the oldest text first, keeping the heading and dialog name together."""
    messages = []
    for body in reversed(recent[-3:]):
        message = dialog_message(row, body)
        if len(message) > limit:
            heading, _, text = message.partition("\n\n")
            room = limit - len(heading) - 3
            if room > 0:
                messages.append(heading + "\n\n…" + text[-room:])
            break
        messages.append(message)
        limit -= len(message) + 2
    return "\n\n".join(reversed(messages)) or "Ответов пока нет."
