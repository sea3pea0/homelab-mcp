"""Overseerr requests. Read-only in this version."""
from __future__ import annotations

from typing import Any
from urllib.parse import quote

import httpx

from ..config import OverseerrConfig
from ..upstream import UpstreamError, request_json

STATUS = {1: "pending", 2: "approved", 3: "declined", 4: "failed", 5: "completed"}
MEDIA_STATUS = {1: "unknown", 2: "pending", 3: "processing", 4: "partially_available", 5: "available", 6: "deleted"}
FILTERS = ("all", "pending", "approved", "available", "processing", "unavailable", "failed")


class Overseerr:
    def __init__(self, cfg: OverseerrConfig, client: httpx.AsyncClient):
        self.cfg = cfg
        self.client = client

    async def _get(self, path: str, **params: Any) -> Any:
        return await request_json(
            self.client, "GET", f"{self.cfg.url}/api/v1/{path}", service="overseerr",
            secrets=[self.cfg.api_key], headers={"X-Api-Key": self.cfg.api_key},
            params={k: v for k, v in params.items() if v is not None},
        )

    async def requests(self, filter: str = "pending", limit: int = 20) -> dict[str, Any]:
        if filter not in FILTERS:
            raise UpstreamError(f"overseerr: filter must be one of {', '.join(FILTERS)}")
        data = await self._get("request", take=max(1, min(limit, 100)), skip=0, filter=filter, sort="added")
        items = []
        for r in data.get("results", []):
            media = r.get("media") or {}
            items.append({
                "id": r.get("id"), "type": r.get("type"), "tmdb_id": media.get("tmdbId"),
                "status": STATUS.get(r.get("status"), r.get("status")),
                "media_status": MEDIA_STATUS.get(media.get("status"), media.get("status")),
                "is_4k": r.get("is4k"), "requested_by": (r.get("requestedBy") or {}).get("displayName"),
                "created": r.get("createdAt"),
                "seasons": [s.get("seasonNumber") for s in r.get("seasons") or []] or None,
            })
        return {"filter": filter, "total": (data.get("pageInfo") or {}).get("results"), "items": items}

    async def search(self, query: str) -> dict[str, Any]:
        # Overseerr rejects '+' for spaces; it needs %20, so build the query string by hand.
        data = await request_json(
            self.client, "GET", f"{self.cfg.url}/api/v1/search?query={quote(query, safe='')}&page=1",
            service="overseerr", secrets=[self.cfg.api_key], headers={"X-Api-Key": self.cfg.api_key},
        )
        items = []
        for r in (data.get("results") or [])[:15]:
            if r.get("mediaType") not in ("movie", "tv"):
                continue
            info = r.get("mediaInfo") or {}
            items.append({
                "tmdb_id": r.get("id"), "type": r.get("mediaType"),
                "title": r.get("title") or r.get("name"),
                "year": (r.get("releaseDate") or r.get("firstAirDate") or "")[:4] or None,
                "status": MEDIA_STATUS.get(info.get("status"), "not_requested"),
                "status_4k": MEDIA_STATUS.get(info.get("status4k"), "not_requested"),
            })
        return {"query": query, "items": items}


def register(server, ov: Overseerr, ro) -> None:
    @server.tool(annotations=ro)
    async def overseerr_requests(filter: str = "pending", limit: int = 20) -> dict:
        """Media requests in Overseerr. filter: all, pending, approved, available, processing, unavailable, failed."""
        return await ov.requests(filter, limit)

    @server.tool(annotations=ro)
    async def overseerr_search(query: str) -> dict:
        """Search movies and TV (TMDB) and show whether each is available, requested or not, in 1080p and 4K."""
        return await ov.search(query)
