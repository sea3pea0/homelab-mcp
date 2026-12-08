"""Sonarr / Radarr / Lidarr / Prowlarr. Several instances (e.g. sonarr + sonarr4k) share one set of tools."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from ..config import ArrInstance
from ..upstream import UpstreamError, request_json

LIBRARY = {"sonarr": "series", "radarr": "movie", "lidarr": "artist"}


def _gb(n: Any) -> float | None:
    return round(n / 1e9, 2) if isinstance(n, (int, float)) else None


class Arr:
    def __init__(self, instances: dict[str, ArrInstance], client: httpx.AsyncClient):
        self.instances = instances
        self.client = client

    def _inst(self, name: str, kinds: tuple[str, ...] | None = None) -> ArrInstance:
        inst = self.instances.get(name)
        if inst is None:
            raise UpstreamError(f"unknown instance '{name}'. Configured: {', '.join(self.instances) or 'none'}")
        if kinds and inst.kind not in kinds:
            raise UpstreamError(f"'{name}' is a {inst.kind}; this tool needs one of {', '.join(kinds)}")
        return inst

    async def _get(self, inst: ArrInstance, path: str, **params: Any) -> Any:
        return await request_json(
            self.client, "GET", f"{inst.api_base}/{path}", service=inst.name,
            secrets=[inst.api_key], headers={"X-Api-Key": inst.api_key},
            params={k: v for k, v in params.items() if v is not None},
        )

    def list_instances(self) -> list[dict[str, str]]:
        return [{"name": i.name, "kind": i.kind} for i in self.instances.values()]

    async def status(self, name: str) -> dict[str, Any]:
        inst = self._inst(name)
        st = await self._get(inst, "system/status")
        health = await self._get(inst, "health")
        out = {
            "instance": name, "kind": inst.kind, "version": st.get("version"),
            "health": [{"type": h.get("type"), "source": h.get("source"), "message": h.get("message")}
                       for h in health or []],
        }
        if inst.kind in LIBRARY:
            disks = await self._get(inst, "diskspace")
            out["disks"] = [{"path": d.get("path"), "free_gb": _gb(d.get("freeSpace")),
                             "total_gb": _gb(d.get("totalSpace"))} for d in disks or []]
        return out

    async def queue(self, name: str, limit: int = 25) -> dict[str, Any]:
        inst = self._inst(name, ("sonarr", "radarr", "lidarr"))
        extra = {"sonarr": {"includeSeries": "true", "includeEpisode": "true"},
                 "radarr": {"includeMovie": "true"},
                 "lidarr": {"includeArtist": "true", "includeAlbum": "true"}}[inst.kind]
        data = await self._get(inst, "queue", page=1, pageSize=max(1, min(limit, 100)), **extra)
        items = []
        for r in data.get("records", []):
            title = r.get("title")
            if inst.kind == "sonarr" and r.get("series"):
                ep = r.get("episode") or {}
                title = f"{r['series'].get('title')} S{ep.get('seasonNumber', 0):02d}E{ep.get('episodeNumber', 0):02d}"
            elif inst.kind == "radarr" and r.get("movie"):
                title = f"{r['movie'].get('title')} ({r['movie'].get('year')})"
            elif inst.kind == "lidarr" and r.get("artist"):
                title = f"{r['artist'].get('artistName')} - {(r.get('album') or {}).get('title')}"
            size, left = r.get("size") or 0, r.get("sizeleft") or 0
            msgs = [m for sm in r.get("statusMessages") or [] for m in sm.get("messages") or []]
            items.append({
                "id": r.get("id"), "title": title, "release": r.get("title"),
                "status": r.get("status"), "tracked_state": r.get("trackedDownloadState"),
                "tracked_status": r.get("trackedDownloadStatus"),
                "progress_pct": round(100 * (size - left) / size, 1) if size else None,
                "eta": r.get("estimatedCompletionTime"), "client": r.get("downloadClient"),
                "quality": ((r.get("quality") or {}).get("quality") or {}).get("name"),
                "problems": msgs[:3] or None, "error": r.get("errorMessage"),
            })
        return {"instance": name, "total": data.get("totalRecords", len(items)), "items": items}

    async def calendar(self, name: str, days: int = 7) -> dict[str, Any]:
        inst = self._inst(name, ("sonarr", "radarr", "lidarr"))
        days = max(1, min(days, 60))
        now = datetime.now(timezone.utc)
        params = {"start": now.date().isoformat(), "end": (now + timedelta(days=days)).date().isoformat()}
        if inst.kind == "sonarr":
            params["includeSeries"] = "true"
        data = await self._get(inst, "calendar", **params)
        out = []
        for e in data or []:
            if inst.kind == "sonarr":
                out.append({"series": (e.get("series") or {}).get("title"),
                            "episode": f"S{e.get('seasonNumber', 0):02d}E{e.get('episodeNumber', 0):02d}",
                            "title": e.get("title"), "air_utc": e.get("airDateUtc"), "has_file": e.get("hasFile")})
            elif inst.kind == "radarr":
                out.append({"title": e.get("title"), "year": e.get("year"),
                            "digital": e.get("digitalRelease"), "physical": e.get("physicalRelease"),
                            "in_cinemas": e.get("inCinemas"), "has_file": e.get("hasFile")})
            else:
                out.append({"artist": (e.get("artist") or {}).get("artistName"), "album": e.get("title"),
                            "release": e.get("releaseDate")})
        return {"instance": name, "days": days, "items": out}

    async def missing(self, name: str, limit: int = 25) -> dict[str, Any]:
        inst = self._inst(name, ("sonarr", "radarr", "lidarr"))
        extra = {"includeSeries": "true"} if inst.kind == "sonarr" else {}
        if inst.kind == "lidarr":
            extra = {"includeArtist": "true"}
        data = await self._get(inst, "wanted/missing", page=1, pageSize=max(1, min(limit, 100)),
                               sortKey="airDateUtc" if inst.kind == "sonarr" else None,
                               sortDirection="descending" if inst.kind == "sonarr" else None, **extra)
        items = []
        for r in data.get("records", []):
            if inst.kind == "sonarr":
                items.append({"series": (r.get("series") or {}).get("title"),
                              "episode": f"S{r.get('seasonNumber', 0):02d}E{r.get('episodeNumber', 0):02d}",
                              "title": r.get("title"), "aired": r.get("airDateUtc")})
            elif inst.kind == "radarr":
                items.append({"title": r.get("title"), "year": r.get("year")})
            else:
                items.append({"artist": (r.get("artist") or {}).get("artistName"), "album": r.get("title")})
        return {"instance": name, "total": data.get("totalRecords", len(items)), "items": items}

    async def search_library(self, name: str, query: str, limit: int = 20) -> dict[str, Any]:
        """Search what is already in the library (not the indexers)."""
        inst = self._inst(name, ("sonarr", "radarr", "lidarr"))
        data = await self._get(inst, LIBRARY[inst.kind])
        q = query.lower().strip()
        hits = []
        for x in data or []:
            title = x.get("artistName") if inst.kind == "lidarr" else x.get("title")
            if q and q not in str(title).lower():
                continue
            stats = x.get("statistics") or {}
            item = {"id": x.get("id"), "title": title, "monitored": x.get("monitored"),
                    "path": x.get("path"), "size_gb": _gb(stats.get("sizeOnDisk") or x.get("sizeOnDisk"))}
            if inst.kind == "sonarr":
                item.update(year=x.get("year"), status=x.get("status"),
                            episodes=f"{stats.get('episodeFileCount', 0)}/{stats.get('episodeCount', 0)}")
            elif inst.kind == "radarr":
                item.update(year=x.get("year"), has_file=x.get("hasFile"), status=x.get("status"))
            else:
                item.update(albums=stats.get("albumCount"), tracks=f"{stats.get('trackFileCount', 0)}/{stats.get('totalTrackCount', 0)}")
            hits.append(item)
        limit = max(1, min(limit, 100))
        return {"instance": name, "total_matches": len(hits), "items": hits[:limit]}

    async def history(self, name: str, limit: int = 20) -> dict[str, Any]:
        inst = self._inst(name, ("sonarr", "radarr", "lidarr"))
        extra = {"sonarr": {"includeSeries": "true", "includeEpisode": "true"},
                 "radarr": {"includeMovie": "true"},
                 "lidarr": {"includeArtist": "true", "includeAlbum": "true"}}[inst.kind]
        data = await self._get(inst, "history", page=1, pageSize=max(1, min(limit, 100)),
                               sortKey="date", sortDirection="descending", **extra)
        items = []
        for r in data.get("records", []):
            label = r.get("sourceTitle")
            if inst.kind == "sonarr" and r.get("series"):
                ep = r.get("episode") or {}
                label = f"{r['series'].get('title')} S{ep.get('seasonNumber', 0):02d}E{ep.get('episodeNumber', 0):02d}"
            elif inst.kind == "radarr" and r.get("movie"):
                label = r["movie"].get("title")
            elif inst.kind == "lidarr" and r.get("artist"):
                label = f"{r['artist'].get('artistName')} - {(r.get('album') or {}).get('title')}"
            items.append({"date": r.get("date"), "event": r.get("eventType"), "item": label,
                          "release": r.get("sourceTitle"),
                          "quality": ((r.get("quality") or {}).get("quality") or {}).get("name")})
        return {"instance": name, "items": items}

    async def prowlarr_indexers(self, name: str = "prowlarr") -> dict[str, Any]:
        inst = self._inst(name, ("prowlarr",))
        idx = await self._get(inst, "indexer")
        stat = {s.get("indexerId"): s for s in await self._get(inst, "indexerstatus") or []}
        out = []
        for i in idx or []:
            s = stat.get(i.get("id")) or {}
            out.append({"id": i.get("id"), "name": i.get("name"), "enabled": i.get("enable"),
                        "protocol": i.get("protocol"), "privacy": i.get("privacy"),
                        "disabled_until": s.get("disabledTill"),
                        "last_failure": s.get("mostRecentFailure")})
        failing = [x["name"] for x in out if x["disabled_until"]]
        return {"instance": name, "count": len(out), "failing": failing, "indexers": out}


def register(server, arr: Arr, ro) -> None:
    names = ", ".join(f"{i['name']} ({i['kind']})" for i in arr.list_instances())

    @server.tool(annotations=ro)
    def arr_instances() -> list:
        """List configured *arr instances (name and kind)."""
        return arr.list_instances()

    @server.tool(annotations=ro, description=f"Version, health warnings and free disk for an *arr instance. Instances: {names}")
    async def arr_status(instance: str) -> dict:
        return await arr.status(instance)

    @server.tool(annotations=ro, description=f"Active downloads in an *arr queue with progress, ETA and import problems. Instances: {names}")
    async def arr_queue(instance: str, limit: int = 25) -> dict:
        return await arr.queue(instance, limit)

    @server.tool(annotations=ro, description=f"Upcoming episodes / movie releases / albums for the next N days (max 60). Instances: {names}")
    async def arr_calendar(instance: str, days: int = 7) -> dict:
        return await arr.calendar(instance, days)

    @server.tool(annotations=ro, description=f"Monitored items that are missing files. Instances: {names}")
    async def arr_missing(instance: str, limit: int = 25) -> dict:
        return await arr.missing(instance, limit)

    @server.tool(annotations=ro, description=f"Search what is already in an *arr library by title (not indexers). Instances: {names}")
    async def arr_search_library(instance: str, query: str, limit: int = 20) -> dict:
        return await arr.search_library(instance, query, limit)

    @server.tool(annotations=ro, description=f"Recent grab/import/failure history, newest first. Instances: {names}")
    async def arr_history(instance: str, limit: int = 20) -> dict:
        return await arr.history(instance, limit)

    if any(i["kind"] == "prowlarr" for i in arr.list_instances()):
        @server.tool(annotations=ro)
        async def prowlarr_indexers(instance: str = "prowlarr") -> dict:
            """Prowlarr indexers with enabled state and which ones are currently failing/disabled."""
            return await arr.prowlarr_indexers(instance)
