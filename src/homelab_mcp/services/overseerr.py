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


# ---------------------------------------------------------------- write actions
async def _ov_post(ov: Overseerr, path: str, body: dict | None = None) -> Any:
    return await request_json(ov.client, "POST", f"{ov.cfg.url}/api/v1/{path}", service="overseerr",
                              secrets=[ov.cfg.api_key], headers={"X-Api-Key": ov.cfg.api_key}, json=body)


def _slim_request(r: Any) -> dict:
    r = r or {}
    return {"id": r.get("id"), "status": STATUS.get(r.get("status"), r.get("status")), "is_4k": r.get("is4k")}


def register_actions(registry, ov: Overseerr) -> None:
    from ..actions import ActionSpec

    async def approve(p):
        return _slim_request(await _ov_post(ov, f"request/{int(p['request_id'])}/approve"))

    async def decline(p):
        return _slim_request(await _ov_post(ov, f"request/{int(p['request_id'])}/decline"))

    async def request(p):
        body = {"mediaType": p["media_type"], "mediaId": int(p["tmdb_id"]), "is4k": bool(p["is_4k"])}
        if p["media_type"] == "tv":
            body["seasons"] = "all"
        return _slim_request(await _ov_post(ov, "request", body))

    registry.add(ActionSpec("overseerr.approve", approve))
    registry.add(ActionSpec("overseerr.decline", decline))
    registry.add(ActionSpec("overseerr.request", request))


def register_writes(server, ov: Overseerr, actions, wr) -> None:
    async def _describe(request_id: int) -> str:
        r = await ov._get(f"request/{int(request_id)}")
        media = r.get("media") or {}
        kind = r.get("type")
        title = None
        try:
            det = await ov._get(f"{'movie' if kind == 'movie' else 'tv'}/{media.get('tmdbId')}")
            title = det.get("title") or det.get("name")
        except UpstreamError:
            pass
        who = (r.get("requestedBy") or {}).get("displayName")
        return f"{title or 'tmdb ' + str(media.get('tmdbId'))} ({kind}{', 4K' if r.get('is4k') else ''}) requested by {who}"

    @server.tool(annotations=wr)
    async def overseerr_approve(request_id: int) -> dict:
        """Approve a pending Overseerr request (ids from overseerr_requests)."""
        return await actions.propose("overseerr.approve", {"request_id": request_id},
                                     f"Overseerr: approve {await _describe(request_id)}")

    @server.tool(annotations=wr)
    async def overseerr_decline(request_id: int) -> dict:
        """Decline a pending Overseerr request."""
        return await actions.propose("overseerr.decline", {"request_id": request_id},
                                     f"Overseerr: decline {await _describe(request_id)}")

    @server.tool(annotations=wr)
    async def overseerr_request(media_type: str, tmdb_id: int, is_4k: bool = False) -> dict:
        """Request a movie or whole TV show (media_type 'movie' or 'tv', tmdb_id from overseerr_search)."""
        if media_type not in ("movie", "tv"):
            raise UpstreamError("overseerr: media_type must be 'movie' or 'tv'")
        det = await ov._get(f"{media_type}/{int(tmdb_id)}")
        title = det.get("title") or det.get("name")
        year = (det.get("releaseDate") or det.get("firstAirDate") or "")[:4]
        return await actions.propose("overseerr.request",
                                     {"media_type": media_type, "tmdb_id": tmdb_id, "is_4k": is_4k},
                                     f"Overseerr: request {title} ({year}) {'in 4K' if is_4k else 'in 1080p'}")
