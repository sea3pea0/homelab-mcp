"""Telegram bot: long polling (no inbound ports), locked to allowed user IDs."""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import time
from pathlib import Path

import httpx

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.error import NetworkError, RetryAfter, TimedOut
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from homelab_mcp.actions import ActionRegistry, ActionStore, execute_approved
from homelab_mcp.config import load_config, load_dotenv
from homelab_mcp.server import build_registry, build_services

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


async def send_retry(fn, *args, attempts: int = 3, **kwargs):
    """Telegram is ~1 s away from Hawaii and occasionally times out: retry sends a couple of times."""
    for i in range(attempts):
        try:
            return await fn(*args, **kwargs)
        except RetryAfter as e:
            await asyncio.sleep(float(getattr(e, "retry_after", 2)) + 0.5)
        except (TimedOut, NetworkError) as e:
            if i == attempts - 1:
                raise
            log.warning("telegram send failed (%s), retrying", type(e).__name__)
            await asyncio.sleep(2 * (i + 1))
    return None


async def on_error(update: object, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    err = ctx.error
    if isinstance(err, (TimedOut, NetworkError)):
        log.warning("telegram network error: %s", type(err).__name__)
    else:
        log.error("unhandled error: %s", type(err).__name__, exc_info=err)


def _fmt_result(result) -> str:
    text = json.dumps(result, default=str) if not isinstance(result, str) else result
    return text if len(text) <= 600 else text[:600] + "…"


class Bot:
    def __init__(self, allowed: set[int], agent: AgentConfig, media_dir: str, state: SessionStore,
                 store: ActionStore | None = None, registry: ActionRegistry | None = None):
        self.allowed = allowed
        self.agent = agent
        self.media_dir = media_dir
        self.sessions = state
        self.store = store
        self.registry = registry
        self.locks: dict[int, asyncio.Lock] = {}

    async def show_pending(self, msg, since: float) -> None:
        """Put Approve/Cancel buttons under every change the agent proposed during this run."""
        if not self.store:
            return
        for a in self.store.unshown_pending(since):
            mins = max(1, round((a["expires"] - time.time()) / 60))
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Approve", callback_data=f"a:{a['id']}"),
                                        InlineKeyboardButton("❌ Cancel", callback_data=f"c:{a['id']}")]])
            await send_retry(msg.reply_text, f"Approve this change?\n\n{a['summary']}\n\n(expires in {mins} min)",
                             reply_markup=kb)

    async def on_button(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        q = update.callback_query
        if not self.is_allowed(update):
            await q.answer("Not allowed.", show_alert=True)
            return
        try:
            kind, aid = q.data.split(":", 1)
        except (AttributeError, ValueError):
            await q.answer()
            return
        if not self.store or not self.registry:
            await q.answer("Actions aren't configured.", show_alert=True)
            return
        row = self.store.get(aid)
        summary = row["summary"] if row else "(unknown action)"
        who = f"tg:{update.effective_user.id}"
        if kind == "c":
            ok = self.store.claim(aid, "cancelled", who)
            await q.answer("Cancelled." if ok else "Already decided or expired.")
            await q.edit_message_text(f"{'❌ Cancelled' if ok else '⌛ Already decided or expired'}: {summary}")
            return
        if kind != "a":
            await q.answer()
            return
        if not self.store.claim(aid, "approved", who):
            await q.answer("Already decided or expired.", show_alert=True)
            await q.edit_message_text(f"⌛ Already decided or expired: {summary}")
            return
        await q.answer("Running…")
        await q.edit_message_text(f"⏳ Running: {summary}")
        ok, result = await execute_approved(self.registry, self.store, aid)
        await q.edit_message_text(f"{'✅ Done' if ok else '⚠️ Failed'}: {summary}\n\n{_fmt_result(result)}")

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
            started = time.time() - 1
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
                await send_retry(msg.reply_text, f"Something went wrong: {result.error[:500]}")
                return
            text, photos = extract_media(result.text, self.media_dir)
            for p in photos:
                await send_retry(msg.reply_photo, p.read_bytes(), caption=p.stem[:200])
            for part in chunk(text or ("(sent)" if photos else "(no reply)")):
                await send_retry(msg.reply_text, part)
            await self.show_pending(msg, started)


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
    # The bot executes approved actions itself, with the same service config the MCP server uses.
    store = registry = None
    mcp_cfg = Path(os.environ.get("HOMELAB_MCP_CONFIG", "/etc/homelab-mcp/services.yaml"))
    if mcp_cfg.is_file():
        cfg = load_config(mcp_cfg, Path(os.environ.get("HOMELAB_MCP_ENV", "/etc/homelab-mcp/.env")))
        store = ActionStore(cfg.actions_db)
        registry = build_registry(build_services(cfg, httpx.AsyncClient(timeout=cfg.timeout)))
    else:
        log.warning("no %s: approval buttons disabled", mcp_cfg)
    bot = Bot(allowed, agent, os.environ.get("MEDIA_DIR", "/var/lib/homelab-mcp/snapshots"),
              SessionStore(state_dir / "sessions.json"), store, registry)

    app = (Application.builder().token(token).concurrent_updates(True)
           .connect_timeout(20).read_timeout(30).write_timeout(30).pool_timeout(30)
           .get_updates_connect_timeout(20).get_updates_read_timeout(40)
           .build())
    app.add_error_handler(on_error)
    app.add_handler(CommandHandler("whoami", bot.whoami))
    app.add_handler(CommandHandler(["start", "help"], bot.help))
    app.add_handler(CommandHandler("new", bot.new))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, bot.message))
    app.add_handler(CallbackQueryHandler(bot.on_button))
    log.info("starting (agent=%s, allowed users=%d)", agent.kind, len(allowed))
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()
