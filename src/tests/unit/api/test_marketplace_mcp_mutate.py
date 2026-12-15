"""Marketplace MCP mutating tools: access gate, plan tokens, audit, notification."""
import asyncio
import json
import types

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine, select

from src.api import marketplace as mp
from src.api import marketplace_mcp as mm
from src.api.identity import require_identity
from src.api.models import MarketplaceOperation, Setting
from src.apps import marketplace_ops as ops


@compiles(JSONB, "sqlite")
def _jsonb_sqlite(type_, compiler, **kw):  # noqa: ARG001
    return "JSON"


def _loaded(version, tier="inprocess", pkg="w"):
    m = types.SimpleNamespace(version=version, tier=tier, contributes={}, permissions=[],
                              dependencies={"apps": []}, name=pkg, id=pkg)
    return types.SimpleNamespace(manifest=m, signed=True, granted_permissions=[],
                                 package_dir=f"/opt/aw-workspace/apps/{pkg}")


class RT:
    def __init__(self, apps):
        self.apps = apps

    get = lambda self, s: self.apps.get(s)
    is_loaded = lambda self, s: s in self.apps
    loaded_slugs = lambda self: list(self.apps)


class Jobs:
    def get(self, slug):
        return None

    async def is_installing_shared(self, a):
        return False


class Notifier:
    def __init__(self):
        self.sent = []

    def add_notification(self, message, **kw):
        self.sent.append((message, kw))


CATALOG = {"apps": [
    {"id": "weather", "version": "1.1.0", "repo": "o/weather"},
    {"id": "box", "version": "2.0.0", "repo": "o/box"},
    {"id": "mcp-gateway", "version": "9.0.0", "repo": "o/gw"},
    {"id": "dev", "version": "5.0.0", "repo": "o/dev"},
    {"id": "notes", "version": "0.3.0", "repo": "o/notes"},
]}


@pytest.fixture
def env(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    MarketplaceOperation.__table__.create(engine)
    Setting.__table__.create(engine)
    for mod in (ops, mp):
        monkeypatch.setattr(mod, "get_session", lambda: Session(engine))
    monkeypatch.setenv("AW_APPS_ROOT", "/opt/aw-workspace/apps")
    monkeypatch.setattr("src.api.workspace_api_key.get_workspace_api_key", lambda: "k")
    monkeypatch.setattr("src.apps.catalog.get_catalog", lambda force=False: CATALOG)
    monkeypatch.setattr(ops.catalog_mod, "is_marketplace_app", lambda a, r: True)
    monkeypatch.setattr(ops, "_manifest_refusals", lambda e: [])
    started = []
    monkeypatch.setattr(ops, "start_update", lambda slug, loaded, **kw: started.append(("update", slug)))
    monkeypatch.setattr(ops, "start_install", lambda spec, **kw: started.append(("install", spec.app_id)))
    app = FastAPI()
    dev = _loaded("1.0.0", pkg="dev")
    dev.package_dir = "/home/me/dev"  # outside the apps root: sideloaded
    app.state.app_runtime = RT({
        "weather": _loaded("1.0.0", pkg="weather"), "box": _loaded("1.0.0", "container", "box"),
        "mcp-gateway": _loaded("1.0.0", pkg="mcp-gateway"), "dev": dev})
    app.state.app_reconciler = object()
    app.state.app_install_jobs = Jobs()
    app.state.notification_mgr = Notifier()
    app.state.engine = engine
    app.state.started = started
    return app


def _mode(app, mode):
    with Session(app.state.engine) as s:
        s.add(Setting(key="marketplace.agent_access", value={"mode": mode}))
        s.commit()


def _call(app, name, args=None):
    req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
           "params": {"name": name, "arguments": args or {}}}
    headers = {"x-aw-caller-run-id": "run1", "x-aw-caller-agent": "coder"}
    resp = asyncio.run(mm.handle_request(app, req, headers))
    return json.loads(resp["result"]["content"][0]["text"])


def _ops_rows(app):
    with Session(app.state.engine) as s:
        return s.exec(select(MarketplaceOperation)).all()


def test_tool_surface_is_eight_and_has_no_uninstall_or_source_mutation():
    names = [t["name"] for t in mm.TOOLS_SCHEMA]
    assert names == ["list_marketplace_apps", "get_marketplace_app", "get_app_operation",
                     "list_marketplace_sources", "test_marketplace_source",
                     "install_app", "update_app", "update_all_apps"]
    assert not [n for n in names if "uninstall" in n or "add_" in n or "delete" in n]


@pytest.mark.parametrize("mode", [None, "read", "off", "garbage"])
def test_mutation_is_refused_unless_manage_and_audited(env, mode):
    if mode:
        _mode(env, mode)
    out = _call(env, "update_app", {"app_id": "weather"})
    assert out["ok"] is False and out["error"]["code"] == "access_denied"
    assert env.state.started == [] and env.state.notification_mgr.sent == []
    rows = _ops_rows(env)
    assert len(rows) == 1 and rows[0].status == ops.FAILED
    assert rows[0].requested_by == "mcp" and rows[0].caller_agent == "coder"
    assert "access_denied" in rows[0].error


def test_default_is_read_and_off_blocks_reads_too(env):
    assert mp.read_agent_access() == "read"
    assert _call(env, "list_marketplace_apps")["count"] >= 1
    _mode(env, "off")
    assert _call(env, "list_marketplace_apps")["error"]["code"] == "access_denied"


def test_manage_update_starts_audits_and_notifies(env):
    _mode(env, "manage")
    out = _call(env, "update_app", {"app_id": "weather"})
    assert out["ok"] is True and out["status"] == ops.RUNNING and out["operation_id"]
    assert env.state.started == [("update", "weather")]
    row = _ops_rows(env)[0]
    assert (row.id, row.requested_by, row.caller_run_id) == (out["operation_id"], "mcp", "run1")
    (msg, kw), = env.state.notification_mgr.sent
    assert "weather" in msg and "coder" in msg and kw["source"] == "marketplace"


def test_install_new_app_and_noop_does_not_notify(env, monkeypatch):
    _mode(env, "manage")
    assert _call(env, "install_app", {"app_id": "notes"})["ok"] is True
    assert env.state.started == [("install", "notes")]
    env.state.notification_mgr.sent.clear()
    same = {"apps": [{"id": "weather", "version": "1.0.0", "repo": "o/weather"}]}
    monkeypatch.setattr("src.apps.catalog.get_catalog", lambda force=False: same)
    out = _call(env, "update_app", {"app_id": "weather"})
    assert out["status"] == ops.NOOP and env.state.notification_mgr.sent == []


def test_hazardous_plan_needs_its_token(env):
    _mode(env, "manage")
    out = _call(env, "update_app", {"app_id": "box"})  # container -> hazard
    assert out["error"]["code"] == "plan_token_required" and env.state.started == []
    dry = _call(env, "update_app", {"app_id": "box", "dry_run": True})
    assert dry["plan"]["token_required"] and env.state.started == []
    bad = _call(env, "update_app", {"app_id": "box", "plan_token": "1.deadbeef"})
    assert bad["error"]["code"] == "plan_token_invalid"
    rows = sorted(_ops_rows(env), key=lambda r: r.started_at)  # both refusals are audited with the caller and code
    assert [r.status for r in rows] == [ops.FAILED, ops.FAILED]
    assert rows[0].error.startswith("plan_token_required") and rows[0].caller_agent == "coder"
    assert rows[1].error.startswith("plan_token_invalid")
    ok = _call(env, "update_app", {"app_id": "box", "plan_token": dry["plan"]["plan_token"]})
    assert ok["ok"] is True and env.state.started == [("update", "box")]


def test_update_all_is_two_step_and_skips_detached_and_sideloaded(env):
    _mode(env, "manage")
    plan = _call(env, "update_all_apps")
    assert env.state.started == []
    assert {u["app_id"] for u in plan["updates"]} == {"weather", "box"}
    reasons = {s["app_id"]: s["reason"] for s in plan["skipped"]}
    assert reasons == {"mcp-gateway": "detached_hazard", "dev": "sideloaded"}
    assert _call(env, "update_all_apps", {"plan_token": "1.bad"})["error"]["code"] == "plan_token_invalid"
    assert env.state.started == []
    done = _call(env, "update_all_apps", {"plan_token": plan["plan_token"]})
    assert done["ok"] is True and sorted(env.state.started) == [("update", "box"), ("update", "weather")]
    assert len(done["started"]) == 2
    assert "2 app update" in env.state.notification_mgr.sent[-1][0]


def test_update_all_token_is_bound_to_the_set(env):
    _mode(env, "manage")
    token = _call(env, "update_all_apps")["plan_token"]
    env.state.app_runtime.apps["notes"] = _loaded("0.1.0", pkg="notes")  # set changed
    out = _call(env, "update_all_apps", {"plan_token": token})
    assert out["error"]["code"] == "plan_token_invalid" and env.state.started == []


def test_access_route_is_jwt_only(env):
    env.state.identity = {"sub": "u"}
    mp.register_agent_access_routes(env)
    env.dependency_overrides[require_identity] = lambda: env.state.identity

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=env), base_url="http://t") as c:
            assert (await c.get("/api/marketplace/agent-access")).json()["mode"] == "read"
            env.state.identity = {"sub": "workspace-api-key", "api_key": True}
            assert (await c.put("/api/marketplace/agent-access", json={"mode": "manage"})).status_code == 403
            assert mp.read_agent_access() == "read"
            env.state.identity = {"sub": "u"}
            assert (await c.put("/api/marketplace/agent-access", json={"mode": "root"})).status_code == 400
            assert (await c.put("/api/marketplace/agent-access", json={"mode": "manage"})).json() == {"mode": "manage"}
            assert (await c.get("/api/marketplace/agent-access")).json()["mode"] == "manage"

    asyncio.run(go())


def test_generic_settings_put_cannot_bypass_the_jwt_gate():
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as e:
        mp.guard_protected_setting("marketplace.agent_access", {"api_key": True})
    assert e.value.status_code == 403
    mp.guard_protected_setting("marketplace.agent_access", {"sub": "u"})
    mp.guard_protected_setting("anything.else", {"api_key": True})


def test_batch_refuses_a_version_the_caller_never_approved(env, monkeypatch):
    _mode(env, "manage")
    token = _call(env, "update_all_apps")["plan_token"]
    moved = {"apps": [{**a, "version": "1.2.0"} if a["id"] == "weather" else a for a in CATALOG["apps"]]}
    calls = {"n": 0}

    def catalog(force=False):
        # 1st read = the batch re-plan that the token is verified against;
        # every later read (per-app plans) sees a catalog that has moved on.
        calls["n"] += 1
        return CATALOG if calls["n"] == 1 else moved

    monkeypatch.setattr("src.apps.catalog.get_catalog", catalog)
    out = _call(env, "update_all_apps", {"plan_token": token})
    ws = [f for f in out["failed"] if f["app_id"] == "weather"]
    assert ws and ws[0]["error"]["code"] == "plan_stale"
    assert ("update", "weather") not in env.state.started
    assert any(r.error and r.error.startswith("plan_stale") for r in _ops_rows(env))


def test_conflicting_operation_is_not_attributed_to_the_new_caller(env, monkeypatch):
    _mode(env, "manage")

    def conflict(*a, **k):
        raise ops.OperationConflict("already-running")

    monkeypatch.setattr(ops, "create_operation", conflict)
    out = _call(env, "update_app", {"app_id": "weather"})
    assert out["started"] is False and out["operation_id"] == "already-running"
    assert env.state.started == [] and env.state.notification_mgr.sent == []
