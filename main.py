
"""Run Arrli Music Bot on AoiNetwork using environment variables."""

import asyncio
import getpass
import json
import logging
import os
import re
import shutil
import sys

import aiohttp
import qrcode
from pytgcalls import PyTgCalls, filters
from pytgcalls.types import ChatUpdate, StreamEnded
from telethon import TelegramClient, errors
from telethon.sessions import StringSession

from announcements import Announcements
from bot_api import BOT_NAME, ROOT, Bot, BotError
from media import MediaRelay
from player import Player
from security import Security
from voice import Voice


CONFIG = ROOT / "config.json"
SESSION = ROOT / "assistant"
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
    session_string = os.getenv("STRING_SESSION", "").strip()
    owner_id = os.getenv("OWNER_ID", "").strip()

    missing = []

    if not token:
        missing.append("BOT_TOKEN")

    if not api_id:
        missing.append("API_ID")

    if not api_hash:
        missing.append("API_HASH")

    if not session_string:
        missing.append("STRING_SESSION")

    if missing:
        raise SystemExit(
            "Missing Environment Variables: " + ", ".join(missing)
        )

    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise SystemExit("BOT_TOKEN is invalid.")

    if not api_id.isdigit() or int(api_id) <= 0:
        raise SystemExit("API_ID must be a valid number.")

    if not re.fullmatch(r"[0-9a-fA-F]{32}", api_hash):
        raise SystemExit("API_HASH must be a valid 32-character hash.")

    if owner_id and not owner_id.isdigit():
        raise SystemExit("OWNER_ID must be a numeric Telegram user ID.")

    return {
        "token": token,
        "api_id": int(api_id),
        "api_hash": api_hash,
        "assistant_session": session_string,
        "owner_id": int(owner_id) if owner_id else None,
    }


def assistant_client(config):
    """Use StringSession on hosted servers, file session locally."""

    session_string = config.get("assistant_session")

    if session_string:
        session = StringSession(session_string)
    else:
        session = str(SESSION)

    return TelegramClient(
        session,
        config["api_id"],
        config["api_hash"],
        flood_sleep_threshold=0,
    )


async def qr_sign_in(assistant):
    qr = await assistant.qr_login()

    while True:
        code = qrcode.QRCode(border=4)
        code.add_data(qr.url)

        print(
            "Open Telegram on your signed-in device, "
            "then Settings → Devices → Link Desktop Device."
        )

        code.print_ascii(tty=True)

        try:
            return await qr.wait()

        except (TimeoutError, errors.AuthTokenExpiredError):
            input(
                "QR expired. Press Enter for a fresh code, "
                "or Ctrl+C to stop. "
            )
            await qr.recreate()

        except errors.SessionPasswordNeededError:
            while True:
                password = getpass.getpass(
                    "Assistant two-step verification password: "
                )

                try:
                    return await assistant.sign_in(password=password)

                except errors.PasswordHashInvalidError:
                    print(
                        "Incorrect password. "
                        "Try again or press Ctrl+C to stop."
                    )


async def sign_in_assistant(assistant):
    await assistant.connect()

    if await assistant.is_user_authorized():
        return

    while True:
        method = input(
            "Assistant login [1 = QR, 2 = phone code]: "
        ).strip()

        if method == "1":
            await qr_sign_in(assistant)
            return

        if method == "2":
            await assistant.start(
                phone=lambda: input(
                    "Assistant phone number with country code: "
                ).strip(),
                code_callback=lambda: getpass.getpass(
                    "Telegram login code: "
                ).strip(),
                password=lambda: getpass.getpass(
                    "Assistant two-step verification password: "
                ),
            )
            return

        print("Enter 1 or 2.")


async def setup(http):
    """Local interactive setup. Not required on AoiNetwork."""

    saved = (
        json.loads(CONFIG.read_text())
        if CONFIG.exists()
        else {}
    )

    token = (
        getpass.getpass(
            "BotFather token (input hidden, Enter to keep saved token): "
        ).strip()
        or saved.get("token", "")
    )

    api_id = (
        input("Telegram API ID (Enter to keep saved ID): ").strip()
        or str(saved.get("api_id", ""))
    )

    api_hash = (
        getpass.getpass(
            "Telegram API hash (input hidden, Enter to keep saved hash): "
        ).strip()
        or saved.get("api_hash", "")
    )

    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise SystemExit("Enter the bot token from BotFather.")

    if (
        not re.fullmatch(r"[1-9][0-9]*", api_id)
        or not re.fullmatch(r"[0-9a-fA-F]{32}", api_hash)
    ):
        raise SystemExit(
            "Enter a valid API ID and API hash from my.telegram.org."
        )

    identity = await Bot(http, token).api("getMe")

    config = {
        **saved,
        "token": token,
        "api_id": int(api_id),
        "api_hash": api_hash,
    }

    assistant = assistant_client(config)

    try:
        await sign_in_assistant(assistant)

        account = await assistant.get_me()

        if not account or account.bot:
            raise SystemExit(
                "Sign in with a regular Telegram assistant account."
            )

        temp = CONFIG.with_suffix(".tmp")

        temp.write_text(
            json.dumps(config),
            encoding="utf-8",
        )

        temp.replace(CONFIG)

        print(
            f"Bot @{identity['username']} and assistant "
            f"{account.first_name} are ready. Run bash start.sh."
        )

    finally:
        await assistant.disconnect()


async def run(http):
    """Start Arrli using AoiNetwork environment variables."""

    config = load_config()

    for program in ("ffmpeg", "ffprobe"):
        if not shutil.which(program):
            raise SystemExit(
                f"{program} is missing. Install FFmpeg buildpack."
            )

    bot = Bot(http, config["token"])

    bot.identity = await bot.api("getMe")

    if (await bot.api("getWebhookInfo")).get("url"):
        raise SystemExit(
            "The bot already uses a webhook. "
            "Disable it before running Arrli."
        )

    assistant = assistant_client(config)

    relay = MediaRelay()
    tasks = set()

    try:
        await assistant.connect()

        if not await assistant.is_user_authorized():
            raise SystemExit(
                "Assistant String Session is invalid or expired. "
                "Generate a new STRING_SESSION."
            )

        account = await assistant.get_me()

        if not account or account.bot:
            raise SystemExit(
                "The assistant session must belong to "
                "a regular Telegram account."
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

            except Exception as error:
                LOG.warning(
                    "Update %s failed (%s)",
                    update.get("update_id"),
                    type(error).__name__,
                )

        try:
            async for update in bot.updates():
                task = asyncio.create_task(handle(update))

                tasks.add(task)
                task.add_done_callback(tasks.discard)

        finally:
            for task in tasks:
                task.cancel()

            await asyncio.gather(
                *tasks,
                return_exceptions=True,
            )

            await asyncio.gather(
                *(
                    player.leave(chat, group)
                    for chat, group in player.groups.items()
                )
            )

            announcements.db.close()
            security.close()

    finally:
        if relay.runner:
            await relay.close()

        await assistant.disconnect()


async def main():
    os.umask(0o077)

    if len(sys.argv) == 3 and sys.argv[1] == "owner":
        value = sys.argv[2]

        if not re.fullmatch(r"[1-9][0-9]{0,15}", value):
            raise SystemExit(
                "Usage: python main.py owner TELEGRAM_ID"
            )

        if not CONFIG.exists():
            raise SystemExit(
                "Owner ID must be set using OWNER_ID "
                "Environment Variable on AoiNetwork."
            )

        config = json.loads(CONFIG.read_text())

        config["owner_id"] = int(value)

        temp = CONFIG.with_suffix(".tmp")

        temp.write_text(
            json.dumps(config),
            encoding="utf-8",
        )

        temp.replace(CONFIG)

        print("Owner saved. Start Arrli again to apply it.")
        return

    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=45)
    ) as http:

        if sys.argv[1:] == ["setup"]:
            await setup(http)

        elif not sys.argv[1:]:
            await run(http)

        else:
            raise SystemExit(
                "Usage: python main.py [setup | owner TELEGRAM_ID]"
            )


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )

    try:
        asyncio.run(main())

    except KeyboardInterrupt:
        print("\nArrli Music Bot stopped.")

    except BotError as error:
        raise SystemExit(
            f"Telegram Bot API error ({error.code}): {error}"
        ) from None

    except Exception as error:
        raise SystemExit(
            f"Arrli could not start "
            f"({type(error).__name__}). "
            "Check setup and connectivity."
        ) from None
