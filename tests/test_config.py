from homelab_mcp.config import load_config


def test_missing_secret_is_skipped_not_fatal(tmp_path, monkeypatch):
    for k in ("HA_TOKEN", "SONARR_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    (tmp_path / "services.yaml").write_text(
        "homeassistant: {url: 'http://ha:8123/', token_env: HA_TOKEN}\n"
        "arr:\n  sonarr: {kind: sonarr, url: 'http://s:8989', api_key_env: SONARR_API_KEY}\n"
        "  off: {kind: radarr, url: 'http://r', api_key_env: X, enabled: false}\n")
    (tmp_path / ".env").write_text("# comment\nHA_TOKEN='tok'\n")
    cfg = load_config(tmp_path / "services.yaml", tmp_path / ".env")
    assert cfg.homeassistant.url == "http://ha:8123" and cfg.homeassistant.token == "tok"
    assert "sonarr" not in cfg.arr and "off" not in cfg.arr
    assert any("SONARR_API_KEY" in p for p in cfg.problems)
    assert "tok" not in repr(cfg)


def test_example_config_parses(tmp_path, monkeypatch):
    from pathlib import Path
    import os
    for k in [k for k in os.environ if k.endswith(('_TOKEN', '_API_KEY')) or k.startswith('QBIT_')]:
        monkeypatch.delenv(k)
    ex = Path(__file__).parent.parent / "services.example.yaml"
    cfg = load_config(ex)
    # No secrets in this env: every service lands in problems, none crash.
    assert len(cfg.problems) == 13


def test_plex_token_url_label_is_stripped(tmp_path, monkeypatch):
    from homelab_mcp.config import load_config
    (tmp_path / "s.yaml").write_text("plex:\n  url: http://p:32400/\n  token_env: PLEX_TOKEN\n")
    monkeypatch.setenv("PLEX_TOKEN", "X-Plex-Token=AbC1dEf2GhIj3KlM4nOp&foo=1")
    cfg = load_config(tmp_path / "s.yaml")
    assert cfg.plex.token == "AbC1dEf2GhIj3KlM4nOp" and cfg.plex.url == "http://p:32400"
