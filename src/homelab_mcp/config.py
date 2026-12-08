"""Load services.yaml (non-secret settings) and .env (secrets).

Secrets are read from the environment by name and never logged or returned by tools.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .actions import ActionPolicy

import yaml

ARR_KINDS = {"sonarr": "v3", "radarr": "v3", "lidarr": "v1", "prowlarr": "v1"}


class ConfigError(RuntimeError):
    pass


def load_dotenv(path: Path) -> None:
    """Minimal .env loader: KEY=VALUE lines, # comments, optional quotes. Existing env wins."""
    if not path.is_file():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        os.environ.setdefault(key, value)


def _secret(env_name: str | None, service: str) -> str:
    if not env_name:
        raise ConfigError(f"{service}: no env var name configured for its secret")
    value = os.environ.get(env_name, "")
    if not value:
        raise ConfigError(f"{service}: env var {env_name} is empty or missing")
    return value


@dataclass
class HAConfig:
    url: str
    token: str = field(repr=False)
    allowed_domains: list[str] = field(default_factory=list)


@dataclass
class ArrInstance:
    name: str
    kind: str
    url: str
    api_key: str = field(repr=False)

    @property
    def api_base(self) -> str:
        return f"{self.url.rstrip('/')}/api/{ARR_KINDS[self.kind]}"


@dataclass
class QbitConfig:
    url: str
    username: str = field(repr=False)
    password: str = field(repr=False)


@dataclass
class OverseerrConfig:
    url: str
    api_key: str = field(repr=False)


@dataclass
class PlexConfig:
    url: str
    token: str = field(repr=False)


@dataclass
class ProxmoxConfig:
    url: str
    token_id: str = field(repr=False)        # user@realm!tokenname
    token_secret: str = field(repr=False)
    verify_tls: bool = False
    node: str = ""                            # empty = every node in the cluster


@dataclass
class PortainerConfig:
    url: str
    api_key: str = field(repr=False)
    verify_tls: bool = False
    endpoint: str = ""                        # Portainer environment name; empty = all


@dataclass
class UnifiConsole:
    """A UniFi OS console (UDM for Network, UNVR for Protect)."""
    url: str
    api_key: str = field(repr=False)
    verify_tls: bool = False
    site: str = "default"
    # Optional View Only local admin for data the API-key API lacks (health, alarms, events).
    username: str | None = field(default=None, repr=False)
    password: str | None = field(default=None, repr=False)
    snapshot_dir: str = "/var/lib/homelab-mcp/snapshots"


@dataclass
class Config:
    timeout: float = 15.0
    homeassistant: HAConfig | None = None
    arr: dict[str, ArrInstance] = field(default_factory=dict)
    qbittorrent: QbitConfig | None = None
    overseerr: OverseerrConfig | None = None
    unifi: UnifiConsole | None = None
    protect: UnifiConsole | None = None
    plex: PlexConfig | None = None
    proxmox: ProxmoxConfig | None = None
    portainer: PortainerConfig | None = None
    actions_db: str = "/var/lib/homelab-mcp/actions.db"
    policy: ActionPolicy = field(default_factory=ActionPolicy)
    problems: list[str] = field(default_factory=list)


def _enabled(section: Any) -> bool:
    return isinstance(section, dict) and section.get("enabled", True)


def load_config(config_path: Path, env_path: Path | None = None) -> Config:
    if env_path is not None:
        load_dotenv(env_path)
    if not config_path.is_file():
        raise ConfigError(f"config file not found: {config_path}")
    data = yaml.safe_load(config_path.read_text()) or {}
    cfg = Config(timeout=float(data.get("timeout", 15)))
    act = data.get("actions") or {}
    cfg.actions_db = str(act.get("db", cfg.actions_db))
    cfg.policy = ActionPolicy(auto=list(act.get("auto") or []), enable=list(act.get("enable") or []),
                              disable=list(act.get("disable") or []),
                              expire_minutes=int(act.get("expire_minutes", 15)))

    # A broken service is skipped (and reported by the health tool) instead of killing the server.
    def attempt(name: str, fn):
        try:
            fn()
        except ConfigError as e:
            cfg.problems.append(str(e))

    ha = data.get("homeassistant")
    if _enabled(ha):
        def _ha():
            cfg.homeassistant = HAConfig(
                url=ha["url"].rstrip("/"),
                token=_secret(ha.get("token_env"), "homeassistant"),
                allowed_domains=list(ha.get("allowed_domains") or []),
            )
        attempt("homeassistant", _ha)

    for name, inst in (data.get("arr") or {}).items():
        if not _enabled(inst):
            continue
        def _arr(name=name, inst=inst):
            kind = inst.get("kind", "")
            if kind not in ARR_KINDS:
                raise ConfigError(f"arr.{name}: unknown kind {kind!r} (use one of {sorted(ARR_KINDS)})")
            cfg.arr[name] = ArrInstance(name, kind, inst["url"].rstrip("/"),
                                        _secret(inst.get("api_key_env"), f"arr.{name}"))
        attempt(name, _arr)

    qb = data.get("qbittorrent")
    if _enabled(qb):
        def _qb():
            cfg.qbittorrent = QbitConfig(qb["url"].rstrip("/"),
                                         _secret(qb.get("username_env"), "qbittorrent"),
                                         _secret(qb.get("password_env"), "qbittorrent"))
        attempt("qbittorrent", _qb)

    ov = data.get("overseerr")
    if _enabled(ov):
        def _ov():
            cfg.overseerr = OverseerrConfig(ov["url"].rstrip("/"),
                                            _secret(ov.get("api_key_env"), "overseerr"))
        attempt("overseerr", _ov)

    px = data.get("plex")
    if _enabled(px):
        def _px():
            tok = _secret(px.get("token_env"), "plex").strip()
            # A token copied from a Plex Web URL often keeps its label.
            if tok.lower().startswith("x-plex-token="):
                tok = tok.split("=", 1)[1]
            cfg.plex = PlexConfig(px["url"].rstrip("/"), tok.split("&", 1)[0])
        attempt("plex", _px)

    pm = data.get("proxmox")
    if _enabled(pm):
        def _pm():
            cfg.proxmox = ProxmoxConfig(pm["url"].rstrip("/"), _secret(pm.get("token_id_env"), "proxmox"),
                                        _secret(pm.get("token_secret_env"), "proxmox"),
                                        bool(pm.get("verify_tls", False)), str(pm.get("node") or ""))
        attempt("proxmox", _pm)

    pt = data.get("portainer")
    if _enabled(pt):
        def _pt():
            cfg.portainer = PortainerConfig(pt["url"].rstrip("/"), _secret(pt.get("api_key_env"), "portainer"),
                                            bool(pt.get("verify_tls", False)), str(pt.get("endpoint") or ""))
        attempt("portainer", _pt)

    for key in ("unifi", "protect"):
        sec = data.get(key)
        if not _enabled(sec):
            continue
        def _console(key=key, sec=sec):
            user_env, pass_env = sec.get("username_env"), sec.get("password_env")
            username = os.environ.get(user_env, "") if user_env else ""
            password = os.environ.get(pass_env, "") if pass_env else ""
            if bool(username) != bool(password):
                cfg.problems.append(f"{key}: username and password must both be set; login features off")
                username = password = ""
            setattr(cfg, key, UnifiConsole(
                url=sec["url"].rstrip("/"),
                api_key=_secret(sec.get("api_key_env"), key),
                verify_tls=bool(sec.get("verify_tls", False)),
                site=str(sec.get("site", "default")),
                username=username or None, password=password or None,
                snapshot_dir=str(sec.get("snapshot_dir", "/var/lib/homelab-mcp/snapshots")),
            ))
        attempt(key, _console)

    return cfg
