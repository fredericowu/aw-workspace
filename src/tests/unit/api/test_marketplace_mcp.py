"""Marketplace MCP handler: static list, read tools, refusal shape, registration."""
import asyncio
import json
import types

import pytest
from fastapi import FastAPI

from src.api import marketplace_mcp as mm
from src.apps import marketplace_ops as ops


def _loaded(version, **kw):
    manifest = types.SimpleNamespace(
        version=version, tier=kw.get("tier", "inprocess"), name="W", id="w",
        contributes={}, permissions=kw.get("perms", ["ui:code", "routes:register"]),
        dependencies={"apps": []})
    return types.SimpleNamespace(manifest=manifest, signed=True, granted_permissions=["routes:register"],
                                 package_dir="/opt/aw-workspace/apps/w")


class RT:
    def __init__(self, apps):
        self.apps = apps

    get = lambda self, s: self.apps.get(s)
    is_loaded = lambda self, s: s in self.apps
    loaded_slugs = lambda self: list(self.apps)


class Jobs:
    def get(self, slug):
        return None


@pytest.fixture
def app(monkeypatch):
    a = FastAPI()
    a.state.app_runtime = RT({"weather": _loaded("1.0.0")})
    a.state.app_install_jobs = Jobs()
    cat = {"apps": [{"id": "weather", "version": "1.1.0", "repo": "o/weather", "_source_id": "official"},
                    {"id": "notes", "version": "0.3.0", "repo": "o/notes"}]}
    monkeypatch.setattr(mm, "_app_state", mm._app_state)
    monkeypatch.setattr("src.api.marketplace.read_agent_access", lambda: "read")
    monkeypatch.setattr("src.apps.catalog.get_catalog", lambda force=False: cat)
    monkeypatch.setattr(ops.catalog_mod, "is_marketplace_app", lambda a, r: True)
    return a


def _call(app, name, args=None):
    req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
           "params": {"name": name, "arguments": args or {}}}
    resp = asyncio.run(mm.handle_request(app, req, {}))
    return json.loads(resp["result"]["content"][0]["text"])


def test_tools_list_is_static(app):
    resp = asyncio.run(mm.handle_request(app, {"id": 1, "method": "tools/list"}, {}))
    names = [t["name"] for t in resp["result"]["tools"]]
    assert names == ["list_marketplace_apps", "get_marketplace_app", "get_app_operation",
                     "list_marketplace_sources", "test_marketplace_source",
                     "install_app", "update_app", "update_all_apps"]


def test_list_apps_states_and_filter(app):
    out = _call(app, "list_marketplace_apps")
    rows = {r["id"]: r for r in out["apps"]}
    assert rows["weather"]["state"] == "outdated"
    assert rows["weather"]["installed_version"] == "1.0.0" and rows["weather"]["catalog_version"] == "1.1.0"
    assert rows["notes"]["state"] == "not_installed" and rows["notes"]["installed_version"] is None
    assert [r["id"] for r in _call(app, "list_marketplace_apps", {"state": "outdated"})["apps"]] == ["weather"]
    assert [r["id"] for r in _call(app, "list_marketplace_apps", {"query": "note"})["apps"]] == ["notes"]


def test_app_info_flags_high_risk_and_unknown_app(app):
    out = _call(app, "get_marketplace_app", {"app_id": "weather"})
    perms = {p["permission"]: p["high_risk"] for p in out["requested_permissions"]}
    assert perms == {"ui:code": True, "routes:register": False}
    assert out["effect_of_applying"] == "upgrade"
    err = _call(app, "get_marketplace_app", {"app_id": "ghost"})
    assert err["ok"] is False and err["error"]["code"] == "not_found"


def test_unknown_tool_and_tool_crash_are_results_not_errors(app, monkeypatch):
    assert _call(app, "uninstall_app", {"app_id": "weather"})["error"]["code"] == "unknown_tool"
    monkeypatch.setattr(mm, "list_apps", lambda *a: 1 / 0)
    assert _call(app, "list_marketplace_apps")["error"]["code"] == "internal_error"


def test_operation_requires_an_id(app):
    assert _call(app, "get_app_operation")["error"]["code"] == "bad_request"


def test_operation_calls_match_the_ops_signatures(app, monkeypatch):
    """Regression: the handler once passed ``jobs=`` to get_operation, whose
    signature takes ``is_live`` (pylint E1123/E1125). Bind the real signatures."""
    import inspect

    from src.apps import marketplace_ops as ops

    seen = {}

    def fake_get(*a, **kw):
        inspect.signature(ops.get_operation).bind(*a, **kw)
        seen["live"] = kw["is_live"]
        return {"id": a[0], "status": "running"}

    def fake_list(*a, **kw):
        inspect.signature(ops.list_operations).bind(*a, **kw)
        return []

    monkeypatch.setattr(ops, "get_operation", fake_get)
    monkeypatch.setattr(ops, "list_operations", fake_list)
    assert _call(app, "get_app_operation", {"operation_id": "op1"})["operation"]["id"] == "op1"
    assert callable(seen["live"])
    assert _call(app, "get_app_operation", {"app_id": "weather"})["operations"] == []


def test_catalog_outage_is_not_reported_as_absence_or_currency(app, monkeypatch):
    monkeypatch.setattr("src.apps.catalog.get_catalog",
                        lambda force=False: {"apps": [], "error": "all catalog sources failed"})
    gone = _call(app, "get_marketplace_app", {"app_id": "notes"})
    assert gone["error"]["code"] == "catalog_unavailable"
    inst = _call(app, "get_marketplace_app", {"app_id": "weather"})
    assert inst["state"] == "installed_unchecked"
    assert "all catalog sources failed" in inst["catalog_warning"]


def test_stale_catalog_is_flagged_on_app_info(app, monkeypatch):
    cat = {"apps": [{"id": "weather", "version": "1.1.0", "repo": "o/weather"}], "stale": True}
    monkeypatch.setattr("src.apps.catalog.get_catalog", lambda force=False: cat)
    out = _call(app, "get_marketplace_app", {"app_id": "weather"})
    assert out["state"] == "outdated" and "stale" in out["catalog_warning"]


def test_registration_read_errors_never_propagate(tmp_path):
    core = tmp_path / "_core"
    core.mkdir()
    (core / "mcp.json").mkdir()  # a directory where the file should be -> IsADirectoryError
    assert mm.register_core_mcp(port=9030, version="v1", root=str(tmp_path)) is False
    (core / "mcp.json").rmdir()
    (core / "mcp.json").write_bytes(b"\xff\xfe not json")  # UnicodeDecodeError -> rewritten
    assert mm.register_core_mcp(port=9030, version="v1", root=str(tmp_path)) is True


def test_history_resolves_interrupted_rows(app, monkeypatch):
    """The app_id history path must hand runtime + is_live to list_operations."""
    from src.apps import marketplace_ops as ops

    got = {}
    monkeypatch.setattr(ops, "list_operations", lambda *a, **kw: got.update(kw) or [])
    _call(app, "get_app_operation", {"app_id": "weather"})
    assert got["runtime"] is not None and callable(got["is_live"])


def test_registration_content_version_and_no_rewrite(tmp_path, monkeypatch):
    monkeypatch.setenv("AW_WORKSPACE_API_KEY", "k")
    assert mm.register_core_mcp(port=9030, version="v1.2.3", root=str(tmp_path)) is True
    doc = json.loads((tmp_path / "_core" / "mcp.json").read_text())
    entry = doc["mcpServers"]["marketplace"]
    assert entry["url"].endswith(":9030/api/marketplace/mcp?v=v1.2.3")
    assert entry["headers"] == {"X-Api-Key": "k"} and entry["type"] == "http"
    mtime = (tmp_path / "_core" / "mcp.json").stat().st_mtime_ns
    assert mm.register_core_mcp(port=9030, version="v1.2.3", root=str(tmp_path)) is False
    assert (tmp_path / "_core" / "mcp.json").stat().st_mtime_ns == mtime
    assert mm.register_core_mcp(port=9030, version="v1.2.4", root=str(tmp_path)) is True


def test_doctor_expects_core_upstream(tmp_path, monkeypatch):
    from src.apps.gateway_readiness import collect_gateway_expectations

    monkeypatch.setenv("AW_APPS_ROOT", str(tmp_path))
    mm.register_core_mcp(port=1, version="v1", root=str(tmp_path))
    out = collect_gateway_expectations(RT({}))
    assert out["expected"] == {"marketplace": "_core"}
