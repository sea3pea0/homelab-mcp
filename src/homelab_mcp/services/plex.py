"""Plex Media Server: what's playing, recent additions, search. Scans and stopping streams are actions."""
from __future__ import annotations

from typing import Any

import httpx

from ..config import PlexConfig
from ..upstream import UpstreamError, request_json


def _mc(data: Any) -> dict:
    return (data or {}).get("MediaContainer", {}) if isinstance(data, dict) else {}


def _label(m: dict) -> str:
    if m.get("type") == "episode":
        return f"{m.get('grandparentTitle')} S{int(m.get('parentIndex') or 0):02d}E{int(m.get('index') or 0):02d} {m.get('title')}"
    if m.get("type") == "track":
        return f"{m.get('grandparentTitle')} - {m.get('title')}"
    year = f" ({m.get('year')})" if m.get("year") else ""
    return f"{m.get('title')}{year}"


class Plex:
    def __init__(self, cfg: PlexConfig, client: httpx.AsyncClient):
        self.cfg = cfg
        self.client = client

    async def _get(self, path: str, **params: Any) -> Any:
        return await request_json(
            self.client, "GET", f"{self.cfg.url}{path}", service="plex", secrets=[self.cfg.token],
            headers={"X-Plex-Token": self.cfg.token, "Accept": "application/json"},
            params={k: v for k, v in params.items() if v is not None} or None,
        )

    async def status(self) -> dict[str, Any]:
        root = _mc(await self._get("/"))
        out = {"name": root.get("friendlyName"), "version": root.get("version"),
               "platform": root.get("platform"), "transcoder_active_sessions": root.get("transcoderActiveVideoSessions")}
        try:
            upd = _mc(await self._get("/updater/status"))
            rel = (upd.get("Release") or [{}])[0]
            out["update_available"] = rel.get("version")
        except UpstreamError:
            pass
        return out

    async def now_playing(self) -> dict[str, Any]:
        mc = _mc(await self._get("/status/sessions"))
        items = []
        for m in mc.get("Metadata", []) or []:
            player = m.get("Player") or {}
            sess = m.get("Session") or {}
            ts = m.get("TranscodeSession") or {}
            media = (m.get("Media") or [{}])[0]
            dur, off = m.get("duration") or 0, m.get("viewOffset") or 0
            items.append({
                "session_id": sess.get("id"), "user": (m.get("User") or {}).get("title"),
                "title": _label(m), "state": player.get("state"), "player": player.get("title") or player.get("product"),
                "device": player.get("device"), "local": player.get("local"),
                "progress_pct": round(100 * off / dur, 1) if dur else None,
                "video": "transcode" if ts.get("videoDecision") == "transcode" else ("direct play" if not ts else ts.get("videoDecision")),
                "audio": ts.get("audioDecision") or "direct",
                "hw_transcode": ts.get("transcodeHwFullPipeline") if ts else None,
                "resolution": media.get("videoResolution"), "bandwidth_kbps": sess.get("bandwidth"),
            })
        return {"count": len(items), "sessions": items}

    async def libraries(self) -> dict[str, Any]:
        secs = _mc(await self._get("/library/sections")).get("Directory", []) or []
        out = []
        for s in secs:
            size = _mc(await self._get(f"/library/sections/{s.get('key')}/all",
                                       **{"X-Plex-Container-Start": 0, "X-Plex-Container-Size": 0})).get("totalSize")
            out.append({"id": s.get("key"), "title": s.get("title"), "type": s.get("type"), "items": size,
                        "scanning": s.get("refreshing")})
        return {"libraries": out}

    async def recently_added(self, limit: int = 15, library: str = "") -> dict[str, Any]:
        limit = max(1, min(limit, 50))
        path = f"/library/sections/{library}/recentlyAdded" if library else "/library/recentlyAdded"
        mc = _mc(await self._get(path, **{"X-Plex-Container-Start": 0, "X-Plex-Container-Size": limit}))
        return {"items": [{"title": _label(m), "type": m.get("type"), "library": m.get("librarySectionTitle"),
                           "added_at": m.get("addedAt")} for m in (mc.get("Metadata") or [])[:limit]]}

    async def search(self, query: str, limit: int = 10) -> dict[str, Any]:
        mc = _mc(await self._get("/hubs/search", query=query, limit=max(1, min(limit, 30))))
        items = []
        for hub in mc.get("Hub", []) or []:
            for m in hub.get("Metadata", []) or []:
                if m.get("type") in ("movie", "show", "episode", "artist", "album"):
                    items.append({"title": _label(m), "type": m.get("type"),
                                  "library": m.get("librarySectionTitle"), "watched": bool(m.get("viewCount"))})
        return {"query": query, "items": items[:limit]}


def register(server, plex: Plex, ro) -> None:
    @server.tool(annotations=ro)
    async def plex_status() -> dict:
        """Plex server name, version, active transcodes and whether an update is available."""
        return await plex.status()

    @server.tool(annotations=ro)
    async def plex_now_playing() -> dict:
        """Who is watching what on Plex right now: player, progress, direct play vs transcode, bandwidth."""
        return await plex.now_playing()

    @server.tool(annotations=ro)
    async def plex_libraries() -> dict:
        """Plex libraries with item counts and whether a scan is running."""
        return await plex.libraries()

    @server.tool(annotations=ro)
    async def plex_recently_added(limit: int = 15, library: str = "") -> dict:
        """Recently added to Plex, newest first. Optional library id from plex_libraries."""
        return await plex.recently_added(limit, library)

    @server.tool(annotations=ro)
    async def plex_search(query: str, limit: int = 10) -> dict:
        """Search Plex for a movie, show, episode or artist and see whether it's watched."""
        return await plex.search(query, limit)


# ---------------------------------------------------------------- write actions
def register_actions(registry, plex: Plex) -> None:
    from ..actions import ActionSpec

    async def scan(p):
        await plex._get(f"/library/sections/{int(p['library_id'])}/refresh")
        return {"scanning": p["title"]}

    async def stop(p):
        await plex._get("/status/sessions/terminate", sessionId=p["session_id"],
                        reason=p.get("reason") or "Stopped by the server admin")
        return {"stopped": p["title"]}

    registry.add(ActionSpec("plex.scan_library", scan))
    registry.add(ActionSpec("plex.stop_stream", stop, always_confirm=True))


def register_writes(server, plex: Plex, actions, wr) -> None:
    @server.tool(annotations=wr)
    async def plex_scan_library(library_id: str) -> dict:
        """Scan a Plex library for new files (id from plex_libraries)."""
        libs = (await plex.libraries())["libraries"]
        lib = next((l for l in libs if str(l["id"]) == str(library_id) or l["title"] == library_id), None)
        if lib is None:
            raise UpstreamError(f"plex: no library '{library_id}'. Libraries: {', '.join(l['title'] for l in libs)}")
        return await actions.propose("plex.scan_library", {"library_id": lib["id"], "title": lib["title"]},
                                     f"Plex: scan library {lib['title']}")

    @server.tool(annotations=wr)
    async def plex_stop_stream(session_id: str, reason: str = "") -> dict:
        """Stop someone's Plex stream (session_id from plex_now_playing), showing them an optional reason. Always asks."""
        sessions = (await plex.now_playing())["sessions"]
        s = next((x for x in sessions if str(x["session_id"]) == str(session_id)), None)
        if s is None:
            raise UpstreamError("plex: that session isn't playing any more")
        return await actions.propose("plex.stop_stream", {"session_id": session_id, "reason": reason,
                                                          "title": f"{s['user']}: {s['title']}"},
                                     f"Plex: stop {s['user']}'s stream of {s['title']} on {s['player']}")
