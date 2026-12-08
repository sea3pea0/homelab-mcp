"""qBittorrent Web API v2 (cookie login). Read-only in this version."""
from __future__ import annotations

import asyncio
from typing import Any

import httpx

from ..config import QbitConfig
from ..upstream import UpstreamError, request_json

FILTERS = ("all", "downloading", "seeding", "completed", "paused", "stopped", "active",
           "inactive", "stalled", "stalled_uploading", "stalled_downloading", "errored")


def _mb_s(n: Any) -> float:
    return round((n or 0) / 1e6, 2)


class QBittorrent:
    def __init__(self, cfg: QbitConfig, client: httpx.AsyncClient):
        self.cfg = cfg
        self.client = client
        self._sid: str | None = None
        self._lock = asyncio.Lock()
        self._secrets = [cfg.password]

    async def _login(self) -> None:
        try:
            resp = await self.client.post(
                f"{self.cfg.url}/api/v2/auth/login",
                data={"username": self.cfg.username, "password": self.cfg.password},
                headers={"Referer": self.cfg.url},
            )
        except httpx.HTTPError as e:
            raise UpstreamError(f"qbittorrent: connection failed ({type(e).__name__})") from None
        if resp.status_code != 200 or resp.text.strip() != "Ok.":
            raise UpstreamError("qbittorrent: login failed; check QBIT_USERNAME/QBIT_PASSWORD (or IP ban after too many tries)")
        self._sid = resp.cookies.get("SID")

    async def _get(self, path: str, **params: Any) -> Any:
        async with self._lock:
            if self._sid is None:
                await self._login()
        for attempt in range(2):
            try:
                return await request_json(
                    self.client, "GET", f"{self.cfg.url}/api/v2/{path}", service="qbittorrent",
                    secrets=self._secrets + [self._sid or ""],
                    headers={"Referer": self.cfg.url, "Cookie": f"SID={self._sid or ''}"},
                    params={k: v for k, v in params.items() if v is not None},
                )
            except UpstreamError as e:
                if attempt == 0 and "authentication failed" in str(e):
                    async with self._lock:
                        await self._login()
                    continue
                raise

    async def overview(self) -> dict[str, Any]:
        info = await self._get("transfer/info")
        version = await self._get("app/version")
        torrents = await self._get("torrents/info")
        counts: dict[str, int] = {}
        for t in torrents or []:
            counts[t.get("state", "?")] = counts.get(t.get("state", "?"), 0) + 1
        alt = await self._get("transfer/speedLimitsMode")
        return {
            "version": version,
            "download_mb_s": _mb_s(info.get("dl_info_speed")),
            "upload_mb_s": _mb_s(info.get("up_info_speed")),
            "alt_speed_on": str(alt).strip() == "1",
            "connection": info.get("connection_status"),
            "torrents": len(torrents or []),
            "by_state": counts,
        }

    async def list_torrents(self, filter: str = "downloading", category: str | None = None,
                            search: str = "", limit: int = 25) -> dict[str, Any]:
        if filter not in FILTERS:
            raise UpstreamError(f"qbittorrent: filter must be one of {', '.join(FILTERS)}")
        data = await self._get("torrents/info", filter=filter, category=category,
                               sort="added_on", reverse="true")
        q = search.lower().strip()
        items = []
        for t in data or []:
            if q and q not in t.get("name", "").lower():
                continue
            items.append({
                "hash": t.get("hash"), "name": t.get("name"), "state": t.get("state"),
                "progress_pct": round(100 * (t.get("progress") or 0), 1),
                "size_gb": round((t.get("size") or 0) / 1e9, 2),
                "down_mb_s": _mb_s(t.get("dlspeed")), "up_mb_s": _mb_s(t.get("upspeed")),
                "eta_s": t.get("eta") if t.get("eta", 8640000) < 8640000 else None,
                "ratio": round(t.get("ratio") or 0, 2), "category": t.get("category"),
                "tags": t.get("tags"), "tracker": t.get("tracker") or None,
            })
        limit = max(1, min(limit, 100))
        return {"filter": filter, "total_matches": len(items), "items": items[:limit]}


def register(server, qb: QBittorrent, ro) -> None:
    @server.tool(annotations=ro)
    async def qbit_overview() -> dict:
        """qBittorrent speeds, alt-speed mode, connection status and torrent counts by state."""
        return await qb.overview()

    @server.tool(annotations=ro)
    async def qbit_list_torrents(filter: str = "downloading", category: str = "",
                                 search: str = "", limit: int = 25) -> dict:
        """List torrents, newest first. filter: all, downloading, seeding, completed, stopped,
        active, inactive, stalled, stalled_downloading, errored. Optional category and name search."""
        return await qb.list_torrents(filter, category or None, search, limit)
