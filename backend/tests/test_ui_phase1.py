"""UI v2 phase 1: side-by-side UIs, `/` redirect, feature registry and manifest."""

from __future__ import annotations

import json

import pytest
from app.config import HydraConfig
from app.features import (
    FEATURES,
    NAVIGATION,
    PROFILE_RULES,
    build_manifest,
    node_role_conflict,
    room_eq_conflict,
)
from app.main import FRONTEND_DIR, app
from fastapi.testclient import TestClient


def _client(tmp_path, monkeypatch, config: dict | None = None):
    path = tmp_path / "config.json"
    if config is not None:
        path.write_text(json.dumps(config))
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(path))
    return TestClient(app, follow_redirects=False)


@pytest.fixture
def client(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as c:
        yield c


def _manifest_for(tmp_path, monkeypatch, system: dict) -> dict:
    with _client(tmp_path, monkeypatch, {"system": system}) as c:
        res = c.get("/api/ui/manifest")
        assert res.status_code == 200
        return res.json()


def _features(manifest: dict) -> dict:
    return {f["id"]: f for f in manifest["features"]}


def _visible_pages(manifest: dict) -> list[str]:
    return [p["id"] for m in manifest["navigation"] for p in m["pages"] if p["available"]]


# ------------------------------------------------------------------ redirect


def test_root_redirects_to_the_new_ui_by_default(client) -> None:
    """Stage B (v6): the new interface is the default."""
    res = client.get("/")
    assert res.status_code == 307
    assert res.headers["location"] == "/v2/"
    assert "no-store" in res.headers["cache-control"]


def test_root_follows_box_preference(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch, {"system": {"ui_preference": "new"}}) as c:
        assert c.get("/").headers["location"] == "/v2/"


def test_cookie_overrides_box_preference(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch, {"system": {"ui_preference": "new"}}) as c:
        c.cookies.set("hydra_ui", "classic")
        assert c.get("/").headers["location"] == "/classic/"
    with _client(tmp_path, monkeypatch, {"system": {"ui_preference": "classic", "ui_preference_chosen": True}}) as c:
        c.cookies.set("hydra_ui", "new")
        assert c.get("/").headers["location"] == "/v2/"


def test_invalid_cookie_is_ignored(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch, {"system": {"ui_preference": "new"}}) as c:
        c.cookies.set("hydra_ui", "bogus")
        assert c.get("/").headers["location"] == "/v2/"


def test_index_html_redirects_like_root(client) -> None:
    res = client.get("/index.html")
    assert res.status_code == 307
    assert res.headers["location"] == "/v2/"


def test_ui_preference_round_trips_through_system_config(client) -> None:
    assert client.get("/api/config").json()["system"]["ui_preference"] == "new"
    res = client.put("/api/config/system", json={"ui_preference": "classic"})
    assert res.status_code == 200
    assert client.get("/").headers["location"] == "/classic/"
    assert client.get("/api/config").json()["system"]["ui_preference_chosen"] is True
    assert client.put("/api/config/system", json={"ui_preference": "sideways"}).status_code == 422


# ------------------------------------------------------------------ mounts


def test_classic_ui_is_served_with_relative_assets(client) -> None:
    page = client.get("/classic/")
    assert page.status_code == 200
    assert "Hydra Sound" in page.text
    assert 'href="styles.css' in page.text and 'src="app.js' in page.text
    assert 'href="/styles.css' not in page.text and 'src="/app.js' not in page.text
    assert 'href="/v2/"' in page.text  # "Try the new interface"
    assert client.get("/classic/app.js").status_code == 200
    assert client.get("/classic/styles.css").status_code == 200


def test_classic_without_trailing_slash_redirects(client) -> None:
    res = client.get("/classic")
    assert res.status_code in (307, 308)
    assert res.headers["location"].endswith("/classic/")


def test_old_root_asset_paths_are_gone(client) -> None:
    assert client.get("/app.js").status_code == 404
    assert client.get("/styles.css").status_code == 404


def test_v2_shell_is_served(client) -> None:
    page = client.get("/v2/")
    assert page.status_code == 200
    assert 'type="module"' in page.text
    assert 'href="/classic/"' in page.text
    for asset in (
        "app.js",
        "core/api.js",
        "core/ws.js",
        "core/nav.js",
        "core/store.js",
        "core/pending.js",
        "core/apply.js",
        "core/forms.js",
        "views/listen/flow.js",
        "views/configure/output.js",
        "styles/tokens.css",
        "styles/shell.css",
        "styles/components.css",
    ):
        assert client.get(f"/v2/{asset}").status_code == 200, asset


def test_v2_javascript_imports_resolve() -> None:
    """Every relative import in frontend/v2 points at a file that exists (no build step to catch it)."""
    import re

    root = FRONTEND_DIR / "v2"
    pattern = re.compile(r"""(?:from\s+|import\()\s*["'](\.{1,2}/[^"']+)["']""")
    checked = 0
    for js in root.rglob("*.js"):
        for rel in pattern.findall(js.read_text(encoding="utf-8")):
            assert (js.parent / rel).resolve().is_file(), f"{js.relative_to(root)} imports missing {rel}"
            checked += 1
    assert checked > 20


def test_v2_html_references_only_existing_relative_files(client) -> None:
    html = (FRONTEND_DIR / "v2" / "index.html").read_text()
    assert 'src="app.js"' in html
    assert not any(a in html for a in ('src="/', 'href="/styles'))


def test_frontend_responses_are_not_cached(client) -> None:
    for path in ("/classic/", "/classic/app.js", "/classic/styles.css", "/v2/", "/v2/app.js", "/v2/styles/tokens.css"):
        res = client.get(path)
        assert "no-store" in res.headers.get("cache-control", ""), path


def test_api_responses_keep_default_caching(client) -> None:
    assert "no-store" not in client.get("/api/ui/manifest").headers.get("cache-control", "")


# ------------------------------------------------------------------ manifest


def test_manifest_full_profile(client) -> None:
    m = client.get("/api/ui/manifest").json()
    assert m["profile"] == "full"
    assert m["ui_preference"] == "new"
    assert len(_visible_pages(m)) == sum(len(mode.pages) for mode in NAVIGATION)
    feats = _features(m)
    assert feats["room_eq"]["available"] is True
    assert feats["dba_wizard"]["requires"] == ["ptp", "aes67_tx"]
    assert [mode["id"] for mode in m["navigation"]] == ["listen", "configure", "calibrate", "maintain"]


def test_manifest_enabled_flag_follows_config(client) -> None:
    feats = _features(client.get("/api/ui/manifest").json())
    assert feats["aes67"]["enabled"] is False
    assert feats["signal_flow"]["enabled"] is True
    cfg = client.get("/api/config").json()
    renderers = cfg["renderers"]
    renderers["aes67"].update(enabled=True, multicast_group="127.0.0.1", sap_discovery=False)
    assert client.put("/api/config/renderers", json=renderers).status_code == 200
    try:
        assert _features(client.get("/api/ui/manifest").json())["aes67"]["enabled"] is True
    finally:
        renderers["aes67"]["enabled"] = False
        client.put("/api/config/renderers", json=renderers)


def test_manifest_bluetooth_unavailable_without_controller(tmp_path, monkeypatch) -> None:
    m = _manifest_for(tmp_path, monkeypatch, {"disable_wifi_bt": True})
    bt = _features(m)["bluetooth"]
    assert bt["available"] is False and bt["enabled"] is False
    assert "disable_wifi_bt" in bt["reason"]
    assert _features(m)["spotify"]["available"] is True
    assert "configure/sources" in _visible_pages(m)  # other sources remain


def test_manifest_reports_the_pinned_node_role(tmp_path, monkeypatch) -> None:
    """UIs disable the node-role selector from the manifest, using the registry's own message."""
    for name in "abc":
        (tmp_path / name).mkdir()
    full = _manifest_for(tmp_path / "a", monkeypatch, {})
    assert full["forced_node_role"] is None and full["node_role_locked_message"] == ""
    slave = _manifest_for(tmp_path / "b", monkeypatch, {"install_profile": "dba_slave"})
    assert slave["forced_node_role"] == "slave_dba"
    assert "dba_slave" in slave["node_role_locked_message"]
    bridge = _manifest_for(tmp_path / "c", monkeypatch, {"install_profile": "aes67_bridge"})
    assert bridge["forced_node_role"] == "standalone"
    assert "aes67_bridge" in bridge["node_role_locked_message"]


def test_manifest_dba_slave_profile(tmp_path, monkeypatch) -> None:
    m = _manifest_for(tmp_path, monkeypatch, {"install_profile": "dba_slave"})
    assert m["profile"] == "dba_slave" and m["node_role"] == "slave_dba"
    assert _visible_pages(m) == [
        "listen/flow",
        "listen/now-playing",
        "configure/output",
        "configure/network",
        "calibrate/test-signals",
        "maintain/updates",
        "maintain/backup",
        "maintain/logs",
        "maintain/system",
    ]
    feats = _features(m)
    assert feats["room_eq"]["available"] is False
    assert "dba_slave" in feats["room_eq"]["reason"]
    sources = next(p for mode in m["navigation"] for p in mode["pages"] if p["id"] == "configure/sources")
    assert sources["available"] is False and "dba_slave" in sources["reason"]


def test_manifest_aes67_bridge_profile(tmp_path, monkeypatch) -> None:
    m = _manifest_for(tmp_path, monkeypatch, {"install_profile": "aes67_bridge"})
    assert _visible_pages(m) == [
        "listen/flow",
        "listen/now-playing",
        "configure/sources",
        "configure/output",
        "configure/network",
        "configure/remote",
        "maintain/updates",
        "maintain/backup",
        "maintain/logs",
        "maintain/system",
    ]
    feats = _features(m)
    assert feats["aes67"]["available"] is True
    assert feats["usb_input"]["available"] is True
    for gone in ("room_eq", "dba", "spotify", "bluetooth", "dba_wizard"):
        assert feats[gone]["available"] is False, gone


# ------------------------------------------------------------------ registry as the single rule source


def test_registry_is_internally_consistent() -> None:
    page_ids = {p.id for m in NAVIGATION for p in m.pages}
    assert {f.nav for f in FEATURES} == page_ids, "every page needs at least one feature"
    feature_ids = {f.id for f in FEATURES}
    for name, rule in PROFILE_RULES.items():
        assert rule.hidden <= feature_ids, f"{name} hides an unknown feature"


def test_config_validator_applies_registry_rules() -> None:
    bridge = HydraConfig.model_validate(
        {"system": {"install_profile": "aes67_bridge", "node_role": "master"}, "renderers": {"spotify": {"enabled": True}}}
    )
    assert bridge.system.node_role == "standalone"
    assert bridge.eq.enabled is False and bridge.eq.active_preset_id is None
    assert bridge.renderers.spotify.enabled is False
    slave = HydraConfig.model_validate({"system": {"install_profile": "dba_slave", "node_role": "standalone"}})
    assert slave.system.node_role == "slave_dba"
    slave_eq = HydraConfig.model_validate({"system": {"install_profile": "dba_slave"}, "eq": {"enabled": True}})
    assert slave_eq.eq.enabled is False and slave_eq.eq.active_preset_id is None
    full = HydraConfig.model_validate({"system": {"node_role": "master"}})
    assert full.system.node_role == "master"


def test_route_guard_helpers() -> None:
    assert node_role_conflict("full", "master") is None
    assert node_role_conflict("dba_slave", "slave_dba") is None
    assert "dba_slave" in node_role_conflict("dba_slave", "standalone")
    assert "aes67_bridge" in node_role_conflict("aes67_bridge", "master")
    assert room_eq_conflict("full") is None
    assert "dba_slave" in room_eq_conflict("dba_slave")
    assert "aes67_bridge" in room_eq_conflict("aes67_bridge")


def test_api_guards_use_registry_messages(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch, {"system": {"install_profile": "aes67_bridge"}}) as c:
        eq = c.get("/api/eq").json()
        res = c.put("/api/eq", json=eq)
        assert res.status_code == 400
        assert res.json()["detail"] == "Room EQ and FIR are disabled in the aes67_bridge profile."
        res = c.put("/api/dba/config", json={"node_role": "master"})
        assert res.status_code == 400
        assert res.json()["detail"] == "DBA Master and Slave modes are disabled in the aes67_bridge profile."
    with _client(tmp_path, monkeypatch, {"system": {"install_profile": "dba_slave"}}) as c:
        res = c.put("/api/dba/config", json={"node_role": "standalone"})
        assert res.status_code == 400
        assert res.json()["detail"] == "Standalone and Master modes are disabled in the dba_slave profile."
        assert c.post("/api/dba/switch-full-mode").status_code == 400
        res = c.put("/api/eq", json=c.get("/api/eq").json())
        assert res.status_code == 400
        assert res.json()["detail"] == "Room EQ and FIR are disabled in the dba_slave profile."


def test_master_can_trim_slave_level(tmp_path, monkeypatch) -> None:
    """Slave rear trim is driven from the master via /api/dba/nudge; the slave accepts it locally too."""
    with _client(tmp_path, monkeypatch, {"system": {"install_profile": "dba_slave"}}) as c:
        res = c.post("/api/dba/nudge", json={"absorption_trim_db": -6.5})
        assert res.status_code == 200
        assert c.get("/api/config").json()["dba"]["absorption_trim_db"] == -6.5


def test_build_manifest_is_pure_function_of_config() -> None:
    cfg = HydraConfig.model_validate({"system": {"install_profile": "dba_slave"}})
    assert build_manifest(cfg) == build_manifest(cfg)


def test_stage_b_moves_unchosen_boxes_once_and_keeps_explicit_choices(tmp_path, monkeypatch) -> None:
    """A pre-v6 file stored the old default ("classic") without the chosen flag."""
    with _client(tmp_path, monkeypatch, {"system": {"ui_preference": "classic"}}) as c:
        assert c.get("/").headers["location"] == "/v2/"
        c.put("/api/config/system", json={"ui_preference": "classic"})
    with _client(tmp_path, monkeypatch) as c:  # same file, reloaded
        assert c.get("/").headers["location"] == "/classic/"
