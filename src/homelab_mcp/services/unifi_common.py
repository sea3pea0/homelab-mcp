"""Shared access to a UniFi OS console: API-key requests, plus an optional read-only login session."""
from __future__ import annotations

import asyncio
import base64
import json
from typing import Any

import httpx

from ..config import UnifiConsole
from ..upstream import UpstreamError, request_json


class Console:
    def __init__(self, cfg: UnifiConsole, service: str, timeout: float):
        self.cfg = cfg
        self.service = service
        # Own client: these consoles use self-signed certs, so TLS settings differ from other services.
        self.client = httpx.AsyncClient(verify=cfg.verify_tls, timeout=timeout, follow_redirects=False)
        self._cookie: str | None = None
        self._csrf: str | None = None
        self._lock = asyncio.Lock()

    @property
    def _secrets(self) -> list[str]:
        return [s for s in (self.cfg.api_key, self.cfg.password, self._cookie) if s]

    async def api(self, path: str, **params: Any) -> Any:
        """GET with the API key (official integration APIs)."""
        return await request_json(
            self.client, "GET", f"{self.cfg.url}{path}", service=self.service, secrets=self._secrets,
            headers={"X-API-KEY": self.cfg.api_key, "Accept": "application/json"},
            params={k: v for k, v in params.items() if v is not None},
        )

    async def api_post(self, path: str, body: dict) -> Any:
        """POST with the API key. Only called from approved write actions."""
        return await request_json(
            self.client, "POST", f"{self.cfg.url}{path}", service=self.service, secrets=self._secrets,
            headers={"X-API-KEY": self.cfg.api_key, "Accept": "application/json"}, json=body,
        )

    async def api_bytes(self, path: str, **params: Any) -> bytes:
        try:
            resp = await self.client.get(f"{self.cfg.url}{path}", headers={"X-API-KEY": self.cfg.api_key},
                                         params={k: v for k, v in params.items() if v is not None})
        except httpx.HTTPError as e:
            raise UpstreamError(f"{self.service}: connection failed ({type(e).__name__})") from None
        if resp.status_code >= 400:
            raise UpstreamError(f"{self.service}: HTTP {resp.status_code}")
        return resp.content

    @property
    def has_login(self) -> bool:
        return bool(self.cfg.username and self.cfg.password)

    async def _login(self) -> None:
        if not self.has_login:
            raise UpstreamError(f"{self.service}: this needs a View Only local admin "
                                "(username_env/password_env in services.yaml); not configured")
        try:
            resp = await self.client.post(f"{self.cfg.url}/api/auth/login", json={
                "username": self.cfg.username, "password": self.cfg.password, "rememberMe": False})
        except httpx.HTTPError as e:
            raise UpstreamError(f"{self.service}: connection failed ({type(e).__name__})") from None
        token = resp.cookies.get("TOKEN")
        if resp.status_code != 200 or not token:
            raise UpstreamError(f"{self.service}: View Only admin login failed (HTTP {resp.status_code})")
        self._cookie = token
        # UniFi OS wants a CSRF token on POSTs: from the login response header, else from the JWT payload.
        self._csrf = resp.headers.get("x-csrf-token") or resp.headers.get("x-updated-csrf-token")
        if not self._csrf:
            try:
                payload = token.split(".")[1]
                payload += "=" * (-len(payload) % 4)
                self._csrf = json.loads(base64.urlsafe_b64decode(payload)).get("csrfToken")
            except (IndexError, ValueError):
                self._csrf = None

    async def session(self, path: str, **params: Any) -> Any:
        """GET through the console's login session (read-only: this class never sends writes)."""
        async with self._lock:
            if self._cookie is None:
                await self._login()
        for attempt in range(2):
            try:
                return await request_json(
                    self.client, "GET", f"{self.cfg.url}{path}", service=self.service,
                    secrets=self._secrets, headers={"Cookie": f"TOKEN={self._cookie}"},
                    params={k: v for k, v in params.items() if v is not None} or None,
                )
            except UpstreamError as e:
                if attempt == 0 and "authentication failed" in str(e):
                    async with self._lock:
                        await self._login()
                    continue
                raise


# The only session POSTs allowed: read-only *queries* (UniFi's system log is searched with POST).
QUERY_POST_PREFIXES = ("/proxy/network/v2/api/site/",)
QUERY_POST_MARKER = "/system-log/"


async def session_query(console: Console, path: str, body: dict) -> Any:
    """POST a read-only search through the login session. Refuses any path that isn't a log query."""
    if not path.startswith(QUERY_POST_PREFIXES) or QUERY_POST_MARKER not in path:
        raise UpstreamError(f"{console.service}: refusing session POST to non-query path")
    async with console._lock:
        if console._cookie is None:
            await console._login()
    for attempt in range(2):
        headers = {"Cookie": f"TOKEN={console._cookie}", "Content-Type": "application/json"}
        if console._csrf:
            headers["X-CSRF-Token"] = console._csrf
        try:
            return await request_json(console.client, "POST", f"{console.cfg.url}{path}",
                                      service=console.service, secrets=console._secrets + [console._csrf or ""],
                                      headers=headers, json=body)
        except UpstreamError as e:
            if attempt == 0 and "authentication failed" in str(e):
                async with console._lock:
                    await console._login()
                continue
            raise


async def paged(console: Console, path: str, limit: int, **params: Any) -> tuple[list[dict], int]:
    """Fetch up to `limit` items from an integration-API list (offset/limit/totalCount/data)."""
    items: list[dict] = []
    total = 0
    offset = 0
    while len(items) < limit:
        page = await console.api(path, offset=offset, limit=min(200, limit - len(items)), **params)
        data = page.get("data", []) if isinstance(page, dict) else page
        total = page.get("totalCount", len(data)) if isinstance(page, dict) else len(data)
        items.extend(data)
        offset += len(data)
        if not data or offset >= total:
            break
    return items, total
