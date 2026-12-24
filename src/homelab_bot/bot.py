"""Telegram bot: long polling (no inbound ports), locked to allowed user IDs."""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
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
from homelab_mcp.health import check_all, format_status
from homelab_mcp.server import build_registry, build_services

from .agent import AgentConfig, run_agent
from .media import chunk, extract_media

log = logging.getLogger("homelab_bot")

HELP = ("Ask me about the house: lights and sensors, downloads, what's coming up in Sonarr/Radarr, "
        "UniFi devices and clients, cameras.\n\n"
        "/status  check every service directly (works even if the AI is down)\n"
        "/actions  recent changes and their results\n"
        "/new  start a fresh conversation\n/whoami  show your Telegram user ID")


class SessionStore:
    """conversation key (chat, topic) -> agent session id, persisted so a restart keeps the conversation."""

    def __init__(self, path: Path):
        self.path = path
        try:
            self.data: dict[str, str] = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            self.data = {}

    def get(self, key) -> str | None:
        return self.data.get(str(key))

    def set(self, key, session_id: str | None) -> None:
        if session_id:
            self.data[str(key)] = session_id
        else:
            self.data.pop(str(key), None)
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


async def beat_once(ha, entity: str) -> str | None:
    """One heartbeat. Returns None when it landed, else a short reason."""
    from datetime import datetime, timezone

    from homelab_mcp.upstream import request_json
    auth = {"Authorization": f"Bearer {ha.cfg.token}"}
    try:
        if entity.startswith("input_datetime."):
            # A real helper: it survives HA restarts, unlike a state posted to /api/states.
            changed = await request_json(ha.client, "POST", f"{ha.cfg.url}/api/services/input_datetime/set_datetime",
                                         service="homeassistant", secrets=[ha.cfg.token], headers=auth,
                                         json={"entity_id": entity, "timestamp": int(time.time())})
            if not changed:
                return f"{entity} doesn't exist in Home Assistant (create it as a date-and-time helper)"
        else:
            await request_json(ha.client, "POST", f"{ha.cfg.url}/api/states/{entity}",
                               service="homeassistant", secrets=[ha.cfg.token], headers=auth,
                               json={"state": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                     "attributes": {"friendly_name": "Homelab bot heartbeat",
                                                    "device_class": "timestamp"}})
    except Exception as e:  # noqa: BLE001
        return str(e)[:200] or type(e).__name__
    return None


async def heartbeat(services, entity: str, interval_s: float = 300) -> None:
    """Keeps a heartbeat entity fresh in Home Assistant, so an HA automation can say if the bot dies."""
    last: str | None = None
    while True:
        err = await beat_once(services.ha, entity)
        if err != last:  # log changes only, not every 5 minutes
            if err:
                log.warning("heartbeat to Home Assistant failing: %s", err)
            elif last:
                log.info("heartbeat to Home Assistant working again")
            last = err
        await asyncio.sleep(interval_s)


class Watcher:
    """Checks every service on a timer and posts to the alert chat only when something changes.
    A service must fail twice in a row before it's reported, so one slow answer doesn't page anyone."""

    def __init__(self, bot: "Bot", chat_id: int, topic: int | None, interval_s: float):
        self.bot, self.chat_id, self.topic, self.interval = bot, chat_id, topic, interval_s
        self.fails: dict[str, int] = {}
        self.reported: set[str] = set()

    def diff(self, h: dict) -> tuple[list[str], list[str]]:
        down_now = {r["service"]: r.get("error", "") for r in h["results"] if not r["ok"]}
        for name in list(self.fails):
            if name not in down_now:
                self.fails.pop(name)
        for name in down_now:
            self.fails[name] = self.fails.get(name, 0) + 1
        newly = [f"{n}: {down_now[n]}" for n, c in self.fails.items() if c >= 2 and n not in self.reported]
        self.reported |= {n for n, c in self.fails.items() if c >= 2}
        back = sorted(n for n in self.reported if n not in down_now)
        self.reported -= set(back)
        return newly, back

    async def run(self, tg_bot) -> None:
        await asyncio.sleep(60)
        while True:
            try:
                if self.bot.store:
                    self.bot.store.expire_old()
                newly, back = self.diff(await self.bot.health())
                parts = []
                if newly:
                    parts.append("🔴 Not responding:\n" + "\n".join(newly))
                if back:
                    parts.append("🟢 Back: " + ", ".join(back))
                if parts:
                    await send_retry(tg_bot.send_message, self.chat_id, "\n\n".join(parts),
                                     message_thread_id=self.topic or None)
            except Exception:  # noqa: BLE001 - the watcher must never die
                log.exception("health watcher round failed")
            await asyncio.sleep(self.interval)


def conv_key(update: Update) -> str:
    """One agent conversation per chat, and per topic in forum groups."""
    msg = update.effective_message
    topic = msg.message_thread_id if msg is not None and getattr(msg, "is_topic_message", False) else 0
    return f"{update.effective_chat.id}:{topic or 0}"


def addressed_text(text: str, bot_username: str, bot_id: int, reply_to) -> str | None:
    """In a group, return the text with the @mention removed if the bot was addressed, else None."""
    mention = f"@{bot_username}"
    replied = bool(reply_to and reply_to.from_user and reply_to.from_user.id == bot_id)
    if mention.lower() not in text.lower() and not replied:
        return None
    return re.sub(re.escape(mention), "", text, flags=re.IGNORECASE).strip() or None


class Bot:
    def __init__(self, allowed: set[int], agent: AgentConfig, media_dir: str, state: SessionStore,
                 store: ActionStore | None = None, registry: ActionRegistry | None = None,
                 allowed_chats: set[int] | None = None, free_topics: set[str] | None = None,
                 services=None, problems: list[str] | None = None, llm_url: str | None = None,
                 approvers: set[int] | None = None):
        self.services = services
        # Who may press Approve. Defaults to everyone allowed; any allowed user may Cancel.
        self.approvers = approvers or set(allowed)
        self.problems = problems or []
        self.llm_url = llm_url
        self.allowed = allowed
        self.allowed_chats = allowed_chats or set()
        # "chat:topic" keys where the bot answers without an @mention (its own topic).
        self.free_topics = free_topics or set()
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
        if update.effective_user.id not in self.approvers:
            await q.answer("Only an approver can approve this.", show_alert=True)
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
        await update.effective_message.reply_text(
            f"Your Telegram user ID is {update.effective_user.id}. This chat/topic key is {conv_key(update)}.")

    async def help(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if self.is_allowed(update):
            await update.effective_message.reply_text(HELP)

    async def health(self) -> dict:
        h = await check_all(self.services, self.problems) if self.services else {"ok": True, "down": [], "results": [], "config_problems": self.problems}
        if self.llm_url:
            t0 = time.monotonic()
            try:
                async with httpx.AsyncClient(timeout=8) as c:
                    r = await c.get(self.llm_url)
                ok, err = r.status_code < 500, f"HTTP {r.status_code}"
            except httpx.HTTPError as e:
                ok, err = False, type(e).__name__
            h["results"].insert(0, {"service": "AI (codex-lb)", "ok": ok, "ms": round(1000 * (time.monotonic() - t0)),
                                    **({} if ok else {"error": err})})
            if not ok:
                h["down"].insert(0, "AI (codex-lb)")
                h["ok"] = False
        return h

    async def status(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.is_allowed(update):
            return
        msg = await send_retry(update.effective_message.reply_text, "⏳ Checking…")
        text = format_status(await self.health())
        await msg.edit_text(text[:4000])

    async def actions_cmd(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.is_allowed(update) or not self.store:
            return
        icons = {"done": "✅", "auto_done": "✅", "failed": "⚠️", "auto_failed": "⚠️", "cancelled": "❌",
                 "expired": "⌛", "pending": "⏳", "approved": "⏳"}
        self.store.expire_old()
        rows = self.store.recent(10)
        lines = [f"{icons.get(r['status'], '•')} {time.strftime('%b %d %H:%M', time.localtime(r['created']))} "
                 f"{r['summary'].splitlines()[0][:120]}" for r in rows]
        await update.effective_message.reply_text("\n".join(lines) or "No changes yet.")

    async def new(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if self.is_allowed(update):
            self.sessions.set(conv_key(update), None)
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
        msg = update.effective_message
        chat = update.effective_chat
        text = msg.text or ""
        if chat.type in ("group", "supergroup"):
            if self.allowed_chats and chat.id not in self.allowed_chats:
                return
            # In groups, only answer when @mentioned or replied to (works with BotFather privacy mode on),
            # or anything in the bot's own topic (needs privacy mode off).
            if conv_key(update) in self.free_topics:
                text = re.sub(re.escape(f"@{ctx.bot.username}"), "", text, flags=re.IGNORECASE).strip()
            else:
                text = addressed_text(text, ctx.bot.username, ctx.bot.id, msg.reply_to_message)
            if not text:
                if update.effective_user and update.effective_user.id in self.allowed:
                    log.info("not addressed in %s (add it to TELEGRAM_FREE_TOPICS to answer here)", conv_key(update))
                return
            if update.effective_user is None or update.effective_user.id not in self.allowed:
                log.info("ignored group message from non-allowed user")
                return
        elif not self.is_allowed(update):
            return
        key = conv_key(update)
        lock = self.locks.setdefault(key, asyncio.Lock())
        if lock.locked():
            await send_retry(msg.reply_text, "Still working on your last message, one moment.")
            return
        async with lock:
            # Instant acknowledgement, later replaced by the answer.
            try:
                placeholder = await send_retry(msg.reply_text, "⏳ On it…")
            except (TimedOut, NetworkError):
                placeholder = None
            stop = asyncio.Event()
            typing = asyncio.create_task(self._typing(chat, stop))
            started = time.time() - 1
            try:
                session = self.sessions.get(key)
                result = await run_agent(self.agent, text, session)
                if result.error and session and not result.text:
                    # A stale or expired session shouldn't wedge the chat: retry once fresh.
                    log.info("retrying without session after: %s", result.error)
                    result = await run_agent(self.agent, text, None)
            finally:
                stop.set()
                await typing
            if result.session_id:
                self.sessions.set(key, result.session_id)
            if result.error and not result.text:
                await self._deliver(msg, placeholder, [f"Something went wrong: {result.error[:500]}"])
                return
            out, photos = extract_media(result.text, self.media_dir)
            for p in photos:
                await send_retry(msg.reply_photo, p.read_bytes(), caption=p.stem[:200])
            await self._deliver(msg, placeholder, chunk(out or ("(sent)" if photos else "(no reply)")))
            await self.show_pending(msg, started)

    async def _deliver(self, msg, placeholder, parts: list[str]) -> None:
        """Put the first part into the placeholder (falling back to a new message), send the rest."""
        first, rest = parts[0], parts[1:]
        try:
            if placeholder is None:
                raise TimedOut("no placeholder")
            await send_retry(placeholder.edit_text, first)
        except Exception:
            await send_retry(msg.reply_text, first)
        for part in rest:
            await send_retry(msg.reply_text, part)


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
        reasoning_effort=os.environ.get("AGENT_REASONING_EFFORT") or None,
    )
    allowed_chats = {int(x) for x in os.environ.get("TELEGRAM_ALLOWED_CHAT_IDS", "").replace(" ", "").split(",") if x}
    free_topics = {x for x in os.environ.get("TELEGRAM_FREE_TOPICS", "").replace(" ", "").split(",") if x}
    state_dir = Path(os.environ.get("BOT_STATE_DIR", "/var/lib/homelab-mcp"))
    state_dir.mkdir(parents=True, exist_ok=True)
    # The bot executes approved actions itself, with the same service config the MCP server uses.
    store = registry = services = None
    problems: list[str] = []
    mcp_cfg = Path(os.environ.get("HOMELAB_MCP_CONFIG", "/etc/homelab-mcp/services.yaml"))
    if mcp_cfg.is_file():
        cfg = load_config(mcp_cfg, Path(os.environ.get("HOMELAB_MCP_ENV", "/etc/homelab-mcp/.env")))
        store = ActionStore(cfg.actions_db)
        services = build_services(cfg, httpx.AsyncClient(timeout=cfg.timeout))
        registry = build_registry(services)
        problems = cfg.problems
    else:
        log.warning("no %s: approval buttons disabled", mcp_cfg)
    bot = Bot(allowed, agent, os.environ.get("MEDIA_DIR", "/var/lib/homelab-mcp/snapshots"),
              SessionStore(state_dir / "sessions.json"), store, registry, allowed_chats, free_topics,
              services, problems, os.environ.get("AGENT_HEALTH_URL") or None,
              {int(x) for x in os.environ.get("TELEGRAM_APPROVER_IDS", "").replace(" ", "").split(",") if x})

    # Where the watcher posts: ALERT_CHAT="chat_id:topic", else the first free topic. Empty = no watcher.
    alert = os.environ.get("ALERT_CHAT") or next(iter(sorted(free_topics)), "")
    watcher = None
    if alert and os.environ.get("HEALTH_INTERVAL_MIN", "15") != "0":
        chat, _, topic = alert.partition(":")
        watcher = Watcher(bot, int(chat), int(topic) if topic and topic != "0" else None,
                          60 * float(os.environ.get("HEALTH_INTERVAL_MIN", "15")))

    background: list[asyncio.Task] = []  # keep references so the tasks aren't garbage-collected

    async def post_shutdown(application: Application) -> None:
        for t in background:
            t.cancel()
        await asyncio.gather(*background, return_exceptions=True)

    async def post_init(application: Application) -> None:
        if services and services.ha and os.environ.get("HA_HEARTBEAT", "1") != "0":
            background.append(asyncio.get_running_loop().create_task(
                heartbeat(services, os.environ.get("HA_HEARTBEAT_ENTITY", "input_datetime.homelab_bot_heartbeat"))))
        if watcher:
            background.append(asyncio.get_running_loop().create_task(watcher.run(application.bot)))
            log.info("health watcher on, every %.0f min", watcher.interval / 60)

    app = (Application.builder().token(token).concurrent_updates(True)
           .connect_timeout(20).read_timeout(30).write_timeout(30).pool_timeout(30)
           .get_updates_connect_timeout(20).get_updates_read_timeout(40)
           .post_init(post_init)
           .post_shutdown(post_shutdown)
           .build())
    app.add_error_handler(on_error)
    app.add_handler(CommandHandler("whoami", bot.whoami))
    app.add_handler(CommandHandler(["start", "help"], bot.help))
    app.add_handler(CommandHandler("new", bot.new))
    app.add_handler(CommandHandler("status", bot.status))
    app.add_handler(CommandHandler("actions", bot.actions_cmd))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, bot.message))
    app.add_handler(CallbackQueryHandler(bot.on_button))
    log.info("starting (agent=%s, allowed users=%d)", agent.kind, len(allowed))
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()
