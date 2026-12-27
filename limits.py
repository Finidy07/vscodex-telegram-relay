"""Codex quota snapshots. Store only window details keyed by limitId and slot."""

from datetime import datetime, timezone

DISPLAY_TZ = timezone.utc
_SLOTS = {"primary": "Основное", "secondary": "Дополнительное"}


def _buckets(response):
    # The single-bucket view often duplicates one entry in the complete view.
    buckets = {}
    single = response.get("rateLimits")
    if isinstance(single, dict):
        key = single.get("limitId") or "codex"
        if isinstance(key, str):
            buckets[key] = single
    multiple = response.get("rateLimitsByLimitId")
    if isinstance(multiple, dict):
        for key, bucket in multiple.items():
            if isinstance(key, str) and key and isinstance(bucket, dict):
                buckets[key] = bucket
    return buckets


def _window(raw, old):
    if not isinstance(raw, dict):
        return None
    used = raw.get("usedPercent")
    if type(used) is not int or used < 0:
        return None
    minutes = raw.get("windowDurationMins", old.get("minutes"))
    reset = raw.get("resetsAt", old.get("reset") if minutes == old.get("minutes") else None)
    if type(reset) is not int or reset <= 0:
        reset = None
    else:
        try:
            datetime.fromtimestamp(reset, DISPLAY_TZ)
        except (OverflowError, OSError, ValueError):
            reset = None
    return {
        "remaining": max(0, 100 - used),
        "minutes": minutes if type(minutes) is int and minutes > 0 else None,
        "reset": reset,
    }


def _label(slot, window):
    minutes = window["minutes"]
    if not minutes:
        return _SLOTS[slot] + " окно"
    if minutes % 1440 == 0:
        return f"{minutes // 1440} дн."
    if minutes % 60 == 0:
        return f"{minutes // 60} ч"
    return f"{minutes} мин"


def _reset(window):
    if window["reset"] is None:
        return "время сброса неизвестно"
    date = datetime.fromtimestamp(window["reset"], DISPLAY_TZ)
    return f"сброс {date:%d.%m %H:%M %Z}"


def _name(key):
    return "Codex" if key == "codex" else key


def update(previous: dict, response: dict, now: int) -> tuple[dict, list[str]]:
    """Merge a read result or an updated event. First observation per window is silent."""
    state = {key: slots.copy() for key, slots in previous.items()}
    messages = []
    for key, bucket in _buckets(response).items():
        for slot in _SLOTS:
            old = state.get(key, {}).get(slot, {})
            current = _window(bucket.get(slot), old)
            if current is None:
                continue
            if old and old["reset"] and current["reset"]:
                if current["reset"] <= now and current["reset"] < old["reset"]:
                    continue  # Late update for an already expired window.
            state.setdefault(key, {})[slot] = current
            if not old or old["minutes"] != current["minutes"]:
                continue
            before, after = old["remaining"], current["remaining"]
            if before == after:
                continue
            title = f"{_name(key)} · {_label(slot, current)}"
            if after > before:
                text = f"🟢 {title}\nЛимит восстановился · {before}% → {after}%"
            elif old["reset"] and old["reset"] <= now and current["reset"] != old["reset"]:
                text = f"🔄 {title}\nНовое окно · осталось {after}%"
            else:
                levels = " → ".join(f"{n}%" for n in range(before, after - 1, -1))
                text = f"📉 {title}\nОстаток · {levels}"
            reset = _reset(current)
            messages.append(f"{text}\n{reset[0].upper()}{reset[1:]}")
    return state, messages


def render(state: dict) -> str:
    """Format the last observed values without predicting resets."""
    if not state:
        return "Лимиты пока неизвестны."
    sections = []
    for key in sorted(state, key=lambda k: (k != "codex", k)):
        lines = [_name(key)]
        for slot in _SLOTS:
            window = state[key].get(slot)
            if window:
                lines.append(f"{_label(slot, window)} · {window['remaining']}% · {_reset(window)}")
        sections.append("\n".join(lines))
    return "📊 Остаток лимитов\n\n" + "\n\n".join(sections)


def bars(state, compact=False):
    """Render a mobile-friendly snapshot, with no synthetic empty quota windows."""
    from formatting import literal
    sections = []
    for key in sorted(state, key=lambda k: (k != "codex", k)):
        for slot in _SLOTS:
            window = state[key].get(slot)
            if not window:
                continue
            percent = window["remaining"]
            fill = min(9, max(1, round(percent / 10))) if 0 < percent < 100 else percent // 10
            bar = "▰" * fill + "▱" * (10 - fill)
            title = {10080: "Неделя", 300: "Пять часов"}.get(window["minutes"], _label(slot, window))
            if key != "codex":
                title = literal(_name(key)) + " · " + title
            line = f"**{title}**   ·   **{percent}%**\n`{bar}`"
            if not compact:
                reset = _reset(window)
                line += "\n" + reset[0].upper() + reset[1:]
            sections.append(line)
    return "\n\n".join(sections) or "Данные о лимитах пока недоступны."
