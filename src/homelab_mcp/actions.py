"""Write actions: every change is proposed, stored, and executed only after policy or a human tap allows it.

The MCP server can only *propose*. Approval happens in the Telegram bot (a button only allow-listed
users can press), which then executes the stored action itself. There is no MCP tool that approves,
so the agent can never approve its own action.
"""
from __future__ import annotations

import fnmatch
import json
import secrets
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from .upstream import UpstreamError

Executor = Callable[[dict[str, Any]], Awaitable[Any]]


@dataclass
class ActionSpec:
    name: str                       # e.g. "ha.light.turn_on", "sonarr.queue_remove"
    execute: Executor
    always_confirm: bool = False    # True: auto policy can never skip the tap
    default_disabled: bool = False  # True: off unless listed in actions.enable


class ActionRegistry:
    def __init__(self) -> None:
        self.specs: dict[str, ActionSpec] = {}
        self.dynamic: list[tuple[str, Callable[[str], ActionSpec | None]]] = []

    def add(self, spec: ActionSpec) -> None:
        self.specs[spec.name] = spec

    def add_prefix(self, prefix: str, factory: Callable[[str], ActionSpec | None]) -> None:
        """For families like ha.<domain>.<service> that can't be listed up front."""
        self.dynamic.append((prefix, factory))

    def get(self, name: str) -> ActionSpec | None:
        if name in self.specs:
            return self.specs[name]
        for prefix, factory in self.dynamic:
            if name.startswith(prefix):
                return factory(name)
        return None


@dataclass
class ActionPolicy:
    auto: list[str] = field(default_factory=list)      # glob patterns that run without a tap
    enable: list[str] = field(default_factory=list)    # opt-in for default_disabled actions
    disable: list[str] = field(default_factory=list)   # glob patterns that are refused outright
    expire_minutes: int = 15

    @staticmethod
    def _match(name: str, patterns: list[str]) -> bool:
        return any(fnmatch.fnmatchcase(name, p) for p in patterns)

    def decide(self, spec: ActionSpec) -> str:
        if self._match(spec.name, self.disable):
            return "disabled"
        if spec.default_disabled and not self._match(spec.name, self.enable):
            return "disabled"
        if not spec.always_confirm and self._match(spec.name, self.auto):
            return "auto"
        return "confirm"


SCHEMA = """
CREATE TABLE IF NOT EXISTS actions (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  params TEXT NOT NULL,
  summary TEXT NOT NULL,
  status TEXT NOT NULL,          -- pending | approved | done | failed | cancelled | expired | auto_done | auto_failed
  created REAL NOT NULL,
  expires REAL NOT NULL,
  decided_by TEXT,
  decided_at REAL,
  result TEXT,
  shown INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS actions_status ON actions(status, created);
"""


class ActionStore:
    """SQLite shared by the MCP server (writes proposals) and the bot (approves and executes)."""

    def __init__(self, path: str | Path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.executescript(SCHEMA)

    def _db(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        return db

    def create(self, name: str, params: dict, summary: str, status: str, ttl_s: float) -> str:
        aid = secrets.token_hex(4)
        now = time.time()
        with self._db() as db:
            db.execute("INSERT INTO actions (id,name,params,summary,status,created,expires) VALUES (?,?,?,?,?,?,?)",
                       (aid, name, json.dumps(params), summary, status, now, now + ttl_s))
        return aid

    def get(self, aid: str) -> dict | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM actions WHERE id=?", (aid,)).fetchone()
        if not row:
            return None
        d = dict(row)
        d["params"] = json.loads(d["params"])
        return d

    def claim(self, aid: str, new_status: str, who: str) -> bool:
        """Atomically move pending -> approved/cancelled. False if already decided or expired."""
        now = time.time()
        with self._db() as db:
            cur = db.execute("UPDATE actions SET status=?, decided_by=?, decided_at=? "
                             "WHERE id=? AND status='pending' AND expires>?", (new_status, who, now, aid, now))
            if cur.rowcount == 0:
                db.execute("UPDATE actions SET status='expired' WHERE id=? AND status='pending' AND expires<=?",
                           (aid, now))
            return cur.rowcount == 1

    def finish(self, aid: str, status: str, result: Any) -> None:
        with self._db() as db:
            db.execute("UPDATE actions SET status=?, result=? WHERE id=?",
                       (status, json.dumps(result, default=str)[:4000], aid))

    def expire_old(self) -> int:
        """Mark proposals nobody answered in time as expired, so they don't linger as 'pending'."""
        with self._db() as db:
            return db.execute("UPDATE actions SET status='expired' WHERE status='pending' AND expires<=?",
                              (time.time(),)).rowcount

    def unshown_pending(self, since: float) -> list[dict]:
        """Pending proposals created since `since` that the bot hasn't shown buttons for yet; marks them shown."""
        with self._db() as db:
            rows = db.execute("SELECT * FROM actions WHERE status='pending' AND shown=0 AND created>=? "
                              "ORDER BY created", (since,)).fetchall()
            for r in rows:
                db.execute("UPDATE actions SET shown=1 WHERE id=?", (r["id"],))
        return [dict(r) for r in rows]

    def recent(self, limit: int = 20) -> list[dict]:
        with self._db() as db:
            rows = db.execute("SELECT id,name,summary,status,created,decided_by,result FROM actions "
                              "ORDER BY created DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]


class Actions:
    """What service modules use to propose changes."""

    def __init__(self, registry: ActionRegistry, store: ActionStore, policy: ActionPolicy):
        self.registry = registry
        self.store = store
        self.policy = policy

    async def propose(self, name: str, params: dict[str, Any], summary: str) -> dict[str, Any]:
        spec = self.registry.get(name)
        if spec is None:
            raise UpstreamError(f"unknown action {name}")
        decision = self.policy.decide(spec)
        if decision == "disabled":
            raise UpstreamError(f"action {name} is disabled in services.yaml (actions.enable/disable)")
        if decision == "auto":
            aid = self.store.create(name, params, summary, "approved", 0)
            try:
                result = await spec.execute(params)
            except UpstreamError as e:
                self.store.finish(aid, "auto_failed", str(e))
                raise
            self.store.finish(aid, "auto_done", result)
            return {"status": "done", "action": summary, "result": result}
        aid = self.store.create(name, params, summary, "pending", self.policy.expire_minutes * 60)
        return {"status": "awaiting_approval", "action_id": aid, "action": summary,
                "note": "Nothing has changed yet. The user gets Approve/Cancel buttons under your reply. "
                        "Say in one line what you proposed; do not say it is done."}


async def execute_approved(registry: ActionRegistry, store: ActionStore, aid: str) -> tuple[bool, Any]:
    """Run an action the bot has already claimed as approved. Returns (ok, result_or_error)."""
    row = store.get(aid)
    if not row or row["status"] != "approved":
        return False, "action is not in the approved state"
    spec = registry.get(row["name"])
    if spec is None:
        store.finish(aid, "failed", "action no longer exists")
        return False, "action no longer exists"
    try:
        result = await spec.execute(row["params"])
    except UpstreamError as e:
        store.finish(aid, "failed", str(e))
        return False, str(e)
    except Exception as e:  # never leak details, but record that it failed
        store.finish(aid, "failed", type(e).__name__)
        return False, f"unexpected error ({type(e).__name__})"
    store.finish(aid, "done", result)
    return True, result
