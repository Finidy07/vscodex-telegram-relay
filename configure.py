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


async def configure():
    os.umask(0o077)
    settings.private_dir(settings.STATE)
    with (settings.STATE / "bot.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SetupError("Stop the relay service before pairing.") from None
        old = settings.load() if settings.CONFIG_FILE.exists() else None
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            token = settings.validate_token(getpass.getpass("BotFather token (hidden): ").strip())
        api = BotAPI(token)
        await api.check()
        challenge = secrets.token_urlsafe(18)
        print(f"Open @{api.username} in a PRIVATE chat. Send this command within 3 minutes:")
        print("/start " + challenge, flush=True)
        owner, next_update = await pair(api, challenge)
        config = settings.Settings(owner, api.bot_id, old.max_topics, old.timezone) if old else (
            settings.Settings(owner, api.bot_id))
        print(f"Bot @{api.username} • Telegram user ID {owner}")
        print("This account can control your VS Code tasks and receive updates from all projects.")
        if input("Save this pairing? [y/N] ").strip().lower() not in ("y", "yes"):
            raise SetupError("Pairing cancelled. No credentials were changed.")
        # Do not replay older commands from the Telegram batch that contained /start.
        store = Store(config.database)
        try:
            store.put("offset", next_update)
        finally:
            store.db.close()
        save(config, token)
        print(f"Paired. Private settings: {settings.CONFIG_FILE}")


if __name__ == "__main__":
    try:
        asyncio.run(configure())
    except SetupError as exc:
        sys.exit(str(exc))
    except ApiError as exc:
        sys.exit(f"Telegram error {exc.code}. Check the token and stop any other polling client.")
    except (TimeoutError, EOFError, KeyboardInterrupt):
        sys.exit("Pairing expired or cancelled. Run configure.py again.")
    except getpass.GetPassWarning:
        sys.exit("Open an interactive terminal for hidden token input.")
    except Exception as exc:
        sys.exit(f"Pairing failed ({type(exc).__name__}). Check network access and file permissions.")
