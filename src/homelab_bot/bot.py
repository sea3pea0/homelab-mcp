"""Telegram bot: long polling (no inbound ports), locked to allowed user IDs."""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from pathlib import Path

from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from homelab_mcp.config import load_dotenv

from .agent import AgentConfig, run_agent
from .media import chunk, extract_media

log = logging.getLogger("homelab_bot")

HELP = ("Ask me about the house: lights and sensors, downloads, what's coming up in Sonarr/Radarr, "
        "UniFi devices and clients, cameras.\n\n"
        "/new  start a fresh conversation\n/whoami  show your Telegram user ID")


class SessionStore:
    """chat_id -> agent session id, persisted so a restart keeps the conversation."""

    def __init__(self, path: Path):
        self.path = path
        try:
            self.data: dict[str, str] = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            self.data = {}

    def get(self, chat_id: int) -> str | None:
        return self.data.get(str(chat_id))

    def set(self, chat_id: int, session_id: str | None) -> None:
        if session_id:
            self.data[str(chat_id)] = session_id
        else:
            self.data.pop(str(chat_id), None)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data))
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)


class Bot:
    def __init__(self, allowed: set[int], agent: AgentConfig, media_dir: str, state: SessionStore):
        self.allowed = allowed
        self.agent = agent
        self.media_dir = media_dir
        self.sessions = state
        self.locks: dict[int, asyncio.Lock] = {}

    def is_allowed(self, update: Update) -> bool:
        user = update.effective_user
        ok = bool(user) and user.id in self.allowed
        if not ok:
            log.warning("ignored message from user %s", user.id if user else "?")
        return ok

    async def whoami(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        # Answered for anyone, so setup doesn't need another bot. Reveals nothing else.
        await update.effective_message.reply_text(f"Your Telegram user ID is {update.effective_user.id}")

    async def help(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if self.is_allowed(update):
            await update.effective_message.reply_text(HELP)

    async def new(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if self.is_allowed(update):
            self.sessions.set(update.effective_chat.id, None)
            await update.effective_message.reply_text("Started a fresh conversation.")

    async def _typing(self, chat, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await chat.send_action(ChatAction.TYPING)
            except Exception:  # cosmetic only
                pass
            try:
                await asyncio.wait_for(stop.wait(), 4.5)
            except asyncio.TimeoutError:
                pass

    async def message(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.is_allowed(update):
            return
        msg = update.effective_message
        chat_id = update.effective_chat.id
        lock = self.locks.setdefault(chat_id, asyncio.Lock())
        if lock.locked():
            await msg.reply_text("Still working on your last message, one moment.")
            return
        async with lock:
            stop = asyncio.Event()
            typing = asyncio.create_task(self._typing(update.effective_chat, stop))
            try:
                session = self.sessions.get(chat_id)
                result = await run_agent(self.agent, msg.text, session)
                if result.error and session and not result.text:
                    # A stale or expired session shouldn't wedge the chat: retry once fresh.
                    log.info("retrying without session after: %s", result.error)
                    result = await run_agent(self.agent, msg.text, None)
            finally:
                stop.set()
                await typing
            if result.session_id:
                self.sessions.set(chat_id, result.session_id)
            if result.error and not result.text:
                await msg.reply_text(f"Something went wrong: {result.error[:500]}")
                return
            text, photos = extract_media(result.text, self.media_dir)
            for p in photos:
                with p.open("rb") as f:
                    await msg.reply_photo(f, caption=p.stem[:200])
            for part in chunk(text or ("(sent)" if photos else "(no reply)")):
                await msg.reply_text(part)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="homelab-bot")
    p.add_argument("--env-file", default=os.environ.get("HOMELAB_BOT_ENV", "bot.env"))
    args = p.parse_args(argv)
    logging.basicConfig(stream=sys.stderr, level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # its URLs contain the bot token

    load_dotenv(Path(args.env_file))
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    allowed = {int(x) for x in os.environ.get("TELEGRAM_ALLOWED_USER_IDS", "").replace(" ", "").split(",") if x}
    if not token:
        sys.exit("TELEGRAM_BOT_TOKEN is not set")
    if not allowed:
        log.warning("TELEGRAM_ALLOWED_USER_IDS is empty: only /whoami will answer")

    agent = AgentConfig(
        kind=os.environ.get("AGENT_KIND", "codex"),
        binary=os.environ.get("AGENT_BIN", "codex"),
        workdir=os.environ.get("AGENT_WORKDIR", "/opt/homelab-mcp/agent"),
        timeout=float(os.environ.get("AGENT_TIMEOUT", "240")),
        model=os.environ.get("AGENT_MODEL") or None,
    )
    state_dir = Path(os.environ.get("BOT_STATE_DIR", "/var/lib/homelab-mcp"))
    state_dir.mkdir(parents=True, exist_ok=True)
    bot = Bot(allowed, agent, os.environ.get("MEDIA_DIR", "/var/lib/homelab-mcp/snapshots"),
              SessionStore(state_dir / "sessions.json"))

    app = Application.builder().token(token).concurrent_updates(True).build()
    app.add_handler(CommandHandler("whoami", bot.whoami))
    app.add_handler(CommandHandler(["start", "help"], bot.help))
    app.add_handler(CommandHandler("new", bot.new))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, bot.message))
    log.info("starting (agent=%s, allowed users=%d)", agent.kind, len(allowed))
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()
