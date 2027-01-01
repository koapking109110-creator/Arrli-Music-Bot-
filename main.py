
"""Run Arrli Music Bot on AoiNetwork using environment variables."""

import asyncio
import json
import logging
import os
import re
import shutil

import aiohttp

from telethon import TelegramClient, errors
from telethon.sessions import StringSession

from pytgcalls import PyTgCalls, filters
from pytgcalls.types import ChatUpdate, StreamEnded

from announcements import Announcements
from bot_api import BOT_NAME, Bot, BotError
from media import MediaRelay
from player import Player
from security import Security
from voice import Voice


LOG = logging.getLogger(__name__)

COMMANDS = {
    "start": "Open Arrli Music Bot",
    "help": "Show commands",
    "play": "Play audio in the group voice chat",
    "vplay": "Play video in the group voice chat",
    "queue": "Show queued songs",
    "pause": "Pause playback",
    "resume": "Resume playback",
    "loop": "Toggle repeat",
    "skip": "Play the next track",
    "stop": "Stop and clear the queue",
    "security": "Open group security settings",
}


def load_config():
    """Load configuration from AoiNetwork environment variables."""

    token = os.getenv("BOT_TOKEN", "").strip()
    api_id = os.getenv("API_ID", "").strip()
    api_hash = os.getenv("API_HASH", "").strip()
    string_session = os.getenv("STRING_SESSION", "").strip()
    owner_id = os.getenv("OWNER_ID", "").strip()

    missing = []

    if not token:
        missing.append("BOT_TOKEN")

    if not api_id:
        missing.append("API_ID")

    if not api_hash:
        missing.append("API_HASH")

    if not string_session:
        missing.append("STRING_SESSION")

    if missing:
        raise SystemExit(
            "Missing environment variables: " + ", ".join(missing)
        )

    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise SystemExit("BOT_TOKEN format is invalid.")

    if not api_id.isdigit() or int(api_id) <= 0:
        raise SystemExit("API_ID must be a valid number.")

    if not re.fullmatch(r"[0-9a-fA-F]{32}", api_hash):
        raise SystemExit("API_HASH must contain 32 hexadecimal characters.")

    if owner_id and not owner_id.isdigit():
        raise SystemExit("OWNER_ID must be a numeric Telegram user ID.")

    return {
        "token": token,
        "api_id": int(api_id),
        "api_hash": api_hash,
        "assistant_session": string_session,
        "owner_id": int(owner_id) if owner_id else None,
    }


def assistant_client(config):
    """Create the assistant Telegram client using StringSession."""

    return TelegramClient(
        StringSession(config["assistant_session"]),
        config["api_id"],
        config["api_hash"],
        flood_sleep_threshold=0,
    )


async def run(http):
    """Start the music bot."""

    config = load_config()

    for program in ("ffmpeg", "ffprobe"):
        if not shutil.which(program):
            raise SystemExit(
                f"{program} is missing. Enable the FFmpeg buildpack."
            )

    bot = Bot(http, config["token"])
    bot.identity = await bot.api("getMe")

    webhook = await bot.api("getWebhookInfo")

    if webhook.get("url"):
        raise SystemExit(
            "Bot webhook is active. Disable the webhook before running Arrli."
        )

    assistant = assistant_client(config)

    relay = MediaRelay()
    tasks = set()

    announcements = None
    security = None
    player = None
    calls = None

    try:
        await assistant.connect()

        if not await assistant.is_user_authorized():
            raise SystemExit(
                "STRING_SESSION is invalid or expired. Generate a new session."
            )

        account = await assistant.get_me()

        if not account or account.bot:
            raise SystemExit(
                "Assistant session must belong to a regular Telegram account."
            )

        calls = PyTgCalls(assistant)

        await relay.start()

        announcements = Announcements(
            bot,
            config.get("owner_id"),
        )

        security = Security(bot)

        player = Player(
            bot,
            Voice(
                bot,
                assistant,
                account.id,
                calls,
                relay,
            ),
            announcements,
        )

        @calls.on_update(filters.stream_end())
        async def stream_ended(_, update):
            group = player.groups.get(update.chat_id)

            playing = group.playing if group else None

            if playing:
                await player.finished(
                    update.chat_id,
                    playing,
                    bool(
                        update.stream_type & StreamEnded.Type.VIDEO
                    ),
                )

        @calls.on_update(
            filters.chat_update(
                ChatUpdate.Status.LEFT_CALL
                | ChatUpdate.Status.KICKED
                | ChatUpdate.Status.LEFT_GROUP
            )
        )
        async def call_ended(_, update):
            await player.disconnected(update.chat_id)

        await calls.start()

        await bot.quiet(
            "setMyCommands",
            commands=[
                {
                    "command": command,
                    "description": description,
                }
                for command, description in COMMANDS.items()
            ],
        )

        print(
            f"{BOT_NAME} is running as "
            f"@{bot.identity['username']}.",
            flush=True,
        )

        async def handle(update):
            try:
                if await announcements.handle(update):
                    return

                if await security.handle(update):
                    return

                await player.handle(update)

            except Exception:
                LOG.exception(
                    "Update %s failed",
                    update.get("update_id"),
                )

        async for update in bot.updates():
            task = asyncio.create_task(handle(update))

            tasks.add(task)
            task.add_done_callback(tasks.discard)

    finally:
        for task in tasks:
            task.cancel()

        if tasks:
            await asyncio.gather(
                *tasks,
                return_exceptions=True,
            )

        if player:
            await asyncio.gather(
                *(
                    player.leave(chat, group)
                    for chat, group in list(player.groups.items())
                ),
                return_exceptions=True,
            )

        if announcements:
            announcements.db.close()

        if security:
            security.close()

        if calls:
            try:
                await calls.stop()
            except Exception:
                LOG.exception("Could not stop PyTgCalls cleanly")

        if relay.runner:
            await relay.close()

        await assistant.disconnect()


async def main():
    os.umask(0o077)

    timeout = aiohttp.ClientTimeout(total=45)

    async with aiohttp.ClientSession(timeout=timeout) as http:
        await run(http)


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    try:
        asyncio.run(main())

    except KeyboardInterrupt:
        print("Arrli Music Bot stopped.")

    except BotError as error:
        raise SystemExit(
            f"Telegram Bot API error ({error.code}): {error}"
        ) from None

    except Exception:
        LOG.exception("Arrli startup failed")
        raise SystemExit(
            "Arrli failed to start. Check the logs above."
        ) from None
