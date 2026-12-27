#!/usr/bin/python3
"""Pair one Telegram owner using a short-lived private /start command."""
import asyncio
import fcntl
import getpass
import json
import os
import secrets
import sys
import warnings

import settings
import i18n
from i18n import tr
from storage import Store
from settings import SetupError
from telegram_api import BotAPI, ApiError, authorized


async def pair(api, challenge):
    offset = 0
    async with asyncio.timeout(180):
        while True:
            for update in await api.call("getUpdates", offset=offset, timeout=10):
                offset = update["update_id"] + 1
                msg = update.get("message", {})
                owner = msg.get("from", {}).get("id")
                if (type(owner) is int and owner > 0 and not update.get("callback_query")
                        and authorized(update, owner, api.bot_id)
                        and msg.get("text") == "/start " + challenge):
                    return owner, offset


def save(config, token):
    settings.private_dir(settings.CONFIG)
    settings.private_write(settings.TOKEN, settings.validate_token(token) + "\n")
    settings.private_write(settings.CONFIG_FILE,
        f"owner_id = {config.owner_id}\nbot_id = {config.bot_id}\n"
        f"max_topics = {config.max_topics}\ntimezone = {json.dumps(config.timezone)}\n")


def choose_language():
    while True:
        value = input("Language / Язык   [1] English   [2] Русский   [1]: ").strip().lower()
        if value in ("", "1", "en", "english"):
            return "en"
        if value in ("2", "ru", "русский"):
            return "ru"
        print("Enter 1 or 2. Введите 1 или 2.")


async def configure():
    os.umask(0o077)
    i18n.set_language(choose_language())
    settings.private_dir(settings.STATE)
    with (settings.STATE / "bot.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SetupError(tr("Перед привязкой остановите службу бота.", "Stop the relay service before pairing.")) from None
        old = settings.load() if settings.CONFIG_FILE.exists() else None
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            token = settings.validate_token(getpass.getpass(tr(
                "Токен от BotFather (скрытый ввод): ", "BotFather token (hidden): ")).strip())
        api = BotAPI(token)
        await api.check()
        challenge = secrets.token_urlsafe(18)
        print(tr(f"Откройте личный чат с @{api.username}. В течение 3 минут отправьте команду",
                 f"Open @{api.username} in a private chat. Send this command within 3 minutes."))
        print("/start " + challenge, flush=True)
        owner, next_update = await pair(api, challenge)
        config = settings.Settings(owner, api.bot_id, old.max_topics, old.timezone) if old else (
            settings.Settings(owner, api.bot_id))
        print(tr(f"Бот @{api.username} • ID пользователя Telegram {owner}",
                 f"Bot @{api.username} • Telegram user ID {owner}"))
        print(tr("Этот аккаунт сможет управлять задачами VS Code и получать сообщения из всех проектов.",
                 "This account can control your VS Code tasks and receive updates from all projects."))
        confirm = input(tr("Сохранить привязку? [д/Н] ", "Save this pairing? [y/N] "))
        if confirm.strip().lower() not in ("y", "yes", "д", "да"):
            raise SetupError(tr("Привязка отменена. Данные не изменены.",
                                "Pairing cancelled. No credentials were changed."))
        # Do not replay older commands from the Telegram batch that contained /start.
        store = Store(config.database)
        try:
            store.put("offset", next_update)
            store.put("language", i18n.language())
        finally:
            store.db.close()
        save(config, token)
        print(tr("Привязка завершена. Файл настроек", "Pairing complete. Private settings"), settings.CONFIG_FILE)


if __name__ == "__main__":
    try:
        asyncio.run(configure())
    except SetupError as exc:
        sys.exit(str(exc))
    except ApiError as exc:
        sys.exit(tr(f"Ошибка Telegram {exc.code}. Проверьте токен и остановите другие службы получения сообщений.",
                    f"Telegram error {exc.code}. Check the token and stop any other polling client."))
    except (TimeoutError, EOFError, KeyboardInterrupt):
        sys.exit(tr("Время истекло или привязка отменена. Запустите configure.py ещё раз.",
                    "Pairing expired or cancelled. Run configure.py again."))
    except getpass.GetPassWarning:
        sys.exit(tr("Откройте интерактивный терминал для скрытого ввода токена.",
                    "Open an interactive terminal for hidden token input."))
    except Exception as exc:
        sys.exit(tr(f"Ошибка привязки ({type(exc).__name__}). Проверьте сеть и права на файлы.",
                    f"Pairing failed ({type(exc).__name__}). Check network access and file permissions."))
