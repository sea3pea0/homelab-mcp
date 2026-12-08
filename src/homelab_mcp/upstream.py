"""Shared HTTP helpers. Errors are turned into short messages that never include secrets."""
from __future__ import annotations

from typing import Any

import httpx
from mcp.server.mcpserver.exceptions import ToolError


class UpstreamError(ToolError):
    """Raised with a message that is safe to show to the model and the user.

    Subclassing ToolError makes the MCP SDK pass the message to the client; any other
    exception is reported only as a generic failure."""


def _scrub(text: str, secrets: list[str]) -> str:
    for s in secrets:
        if s:
            text = text.replace(s, "***")
    return text


async def request_json(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    service: str,
    secrets: list[str] | None = None,
    **kwargs: Any,
) -> Any:
    secrets = secrets or []
    try:
        resp = await client.request(method, url, **kwargs)
    except httpx.TimeoutException:
        raise UpstreamError(f"{service}: timed out") from None
    except httpx.HTTPError as e:
        raise UpstreamError(_scrub(f"{service}: connection failed ({type(e).__name__})", secrets)) from None
    if resp.status_code in (401, 403):
        raise UpstreamError(f"{service}: authentication failed (HTTP {resp.status_code}); check its key in .env")
    if resp.status_code >= 400:
        body = _scrub(resp.text[:300], secrets)
        raise UpstreamError(f"{service}: HTTP {resp.status_code}: {body}")
    if not resp.content:
        return None
    ctype = resp.headers.get("content-type", "")
    if "json" in ctype:
        return resp.json()
    return resp.text
