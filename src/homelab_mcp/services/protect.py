"""UniFi Protect on the UNVR. Strictly read-only."""
from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..upstream import UpstreamError
from .unifi_common import Console

BASE = "/proxy/protect/integration/v1"
EVENT_TYPES = ("motion", "smartDetectZone", "smartDetectLine", "ring", "sensorMotion", "sensorOpened")


def _rows(data: Any) -> list[dict]:
    return data.get("data", []) if isinstance(data, dict) else (data or [])


def _ts(ms: Any) -> str | None:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat() if isinstance(ms, (int, float)) else None


class Protect:
    def __init__(self, console: Console):
        self.c = console
        self._names: dict[str, str] = {}

    async def _cameras(self) -> list[dict]:
        cams = _rows(await self.c.api(f"{BASE}/cameras"))
        self._names = {c.get("id"): c.get("name") for c in cams}
        return cams

    async def _camera_id(self, name_or_id: str) -> str:
        cams = await self._cameras()
        for c in cams:
            if name_or_id in (c.get("id"), c.get("name")):
                return c["id"]
        q = name_or_id.lower()
        hits = [c for c in cams if q in str(c.get("name", "")).lower()]
        if len(hits) == 1:
            return hits[0]["id"]
        names = ", ".join(sorted(str(c.get("name")) for c in (hits or cams)))
        raise UpstreamError(f"protect: camera '{name_or_id}' is {'ambiguous' if hits else 'unknown'}. Cameras: {names}")

    async def overview(self) -> dict[str, Any]:
        cams = await self._cameras()
        nvrs = _rows(await self.c.api(f"{BASE}/nvrs"))
        nvr = nvrs[0] if isinstance(nvrs, list) and nvrs else (nvrs if isinstance(nvrs, dict) else {})
        return {
            "nvr": {"name": nvr.get("name"), "model": nvr.get("modelKey")},
            "cameras": [{"id": c.get("id"), "name": c.get("name"), "state": c.get("state"),
                         "mic": c.get("isMicEnabled"),
                         "smart_detect": ((c.get("smartDetectSettings") or {}).get("objectTypes"))}
                        for c in cams],
            "disconnected": [c.get("name") for c in cams if c.get("state") != "CONNECTED"],
        }

    async def sensors(self) -> dict[str, Any]:
        sensors = _rows(await self.c.api(f"{BASE}/sensors"))
        lights = _rows(await self.c.api(f"{BASE}/lights"))
        return {
            "sensors": [{"name": s.get("name"), "state": s.get("state"), "mount": s.get("mountType"),
                         "battery": (s.get("batteryStatus") or {}).get("percentage"),
                         "open": s.get("isOpened"), "motion": s.get("isMotionDetected"),
                         "stats": s.get("stats")} for s in sensors],
            "lights": [{"name": l.get("name"), "state": l.get("state"), "on": l.get("isLightOn"),
                        "dark": l.get("isDark"), "last_motion": _ts(l.get("lastMotion"))} for l in lights],
        }

    async def snapshot(self, camera: str) -> dict[str, Any]:
        cid = await self._camera_id(camera)
        jpeg = await self.c.api_bytes(f"{BASE}/cameras/{cid}/snapshot", highQuality="true")
        if not jpeg.startswith(b"\xff\xd8"):
            raise UpstreamError("protect: snapshot did not return a JPEG")
        out_dir = Path(self.c.cfg.snapshot_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        slug = re.sub(r"[^a-z0-9]+", "-", self._names.get(cid, cid).lower()).strip("-") or "camera"
        path = out_dir / f"{slug}-{int(time.time())}.jpg"
        path.write_bytes(jpeg)
        # Keep the folder small: drop snapshots older than a day.
        cutoff = time.time() - 86400
        for old in out_dir.glob("*.jpg"):
            if old.stat().st_mtime < cutoff:
                old.unlink(missing_ok=True)
        return {"camera": self._names.get(cid), "file": str(path), "bytes": len(jpeg),
                "how_to_show": f"Put this exact line in your reply to attach it: MEDIA:{path}"}

    async def events(self, hours: int = 6, types: list[str] | None = None, camera: str = "",
                     limit: int = 30) -> dict[str, Any]:
        hours = max(1, min(hours, 72))
        types = [t for t in (types or ["smartDetectZone", "ring"]) if t in EVENT_TYPES]
        if not types:
            raise UpstreamError(f"protect: types must be from {', '.join(EVENT_TYPES)}")
        if not self._names:
            await self._cameras()
        cam_id = await self._camera_id(camera) if camera else None
        end = int(time.time() * 1000)
        params: dict[str, Any] = {"start": end - hours * 3600_000, "end": end,
                                  "limit": max(1, min(limit, 100)), "orderDirection": "DESC"}
        # Repeated `types=` keys: build the query by hand (a params dict can't repeat keys).
        query = "&".join([f"{k}={v}" for k, v in params.items()] + [f"types={t}" for t in types])
        data = await self.c.session(f"/proxy/protect/api/events?{query}")
        out = []
        for e in data or []:
            if cam_id and e.get("camera") != cam_id:
                continue
            out.append({"type": e.get("type"), "camera": self._names.get(e.get("camera"), e.get("camera")),
                        "start": _ts(e.get("start")), "end": _ts(e.get("end")),
                        "detected": e.get("smartDetectTypes") or None, "score": e.get("score")})
        return {"hours": hours, "types": types, "count": len(out), "items": out}


def register(server, protect: Protect, ro) -> None:
    @server.tool(annotations=ro)
    async def protect_overview() -> dict:
        """UniFi Protect cameras with connection state and smart-detect types, and which are disconnected."""
        return await protect.overview()

    @server.tool(annotations=ro)
    async def protect_sensors() -> dict:
        """Protect sensors (battery, open/closed, motion, temperature/humidity) and floodlights."""
        return await protect.sensors()

    @server.tool(annotations=ro)
    async def protect_snapshot(camera: str) -> dict:
        """Take a current still from a camera (name or id). Returns a file path; to show the image to the
        user, include the returned MEDIA: line verbatim in your reply."""
        return await protect.snapshot(camera)

    if protect.c.has_login:
        @server.tool(annotations=ro)
        async def protect_events(hours: int = 6, types: list[str] | None = None, camera: str = "",
                                 limit: int = 30) -> dict:
            """Recent Protect detections, newest first. types: smartDetectZone (people/vehicles/animals/packages),
            smartDetectLine, motion, ring, sensorMotion, sensorOpened. Default: smartDetectZone + ring. Max 72 h."""
            return await protect.events(hours, types, camera, limit)
