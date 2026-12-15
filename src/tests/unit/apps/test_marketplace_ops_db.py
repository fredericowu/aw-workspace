"""Marketplace ops against a REAL session (sqlite), plus the HTTP endpoint."""
import asyncio
import types

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine

from src.api import marketplace as mp
from src.api.identity import require_identity
from src.api.models import MarketplaceOperation
from src.apps import marketplace_ops as ops


@compiles(JSONB, "sqlite")
def _jsonb_sqlite(type_, compiler, **kw):  # noqa: ARG001
    return "JSON"


@pytest.fixture
def db(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    MarketplaceOperation.__table__.create(engine)
    monkeypatch.setattr(ops, "get_session", lambda: Session(engine))
    monkeypatch.setattr("src.api.workspace_api_key.get_workspace_api_key", lambda: "k")
    return engine


def _loaded(version):
    m = types.SimpleNamespace(version=version, tier="inprocess", contributes={},
                              dependencies={"apps": []})
    return types.SimpleNamespace(manifest=m, signed=True, package_dir="/opt/aw-workspace/apps/x")


class RT:
    def __init__(self, apps):
        self.apps = apps

    get = lambda self, s: self.apps.get(s)
    is_loaded = lambda self, s: s in self.apps
    loaded_slugs = lambda self: list(self.apps)


def test_create_operation_returns_id_after_commit(db):
    op_id = ops.create_operation("update", "a", requested_by="rest", to_version="2")
    assert ops.get_operation(op_id, runtime=RT({}), is_live=lambda a: True)["id"] == op_id


def test_second_active_operation_for_the_same_app_conflicts(db):
    first = ops.create_operation("update", "a", requested_by="rest", to_version="2")
    with pytest.raises(ops.OperationConflict) as e:
        ops.create_operation("update", "a", requested_by="mcp", to_version="2",
                             runtime=RT({}), is_live=lambda a: True)
    assert e.value.operation_id == first
    # another app, and terminal rows, never conflict
    ops.create_operation("update", "b", requested_by="rest")
    ops.create_operation("update", "a", requested_by="rest", status=ops.NOOP)


def test_conflict_with_a_dead_winner_resolves_it_and_retries(db):
    first = ops.create_operation("update", "a", requested_by="rest", to_version="2")
    second = ops.create_operation("update", "a", requested_by="rest", to_version="2",
                                  runtime=RT({}), is_live=lambda a: False)
    assert second != first
    assert ops.get_operation(first, runtime=RT({}), is_live=lambda a: False)["status"] == ops.INTERRUPTED


def test_poll_from_another_worker_does_not_interrupt_a_live_operation(db):
    op_id = ops.create_operation("update", "a", requested_by="rest", to_version="2")
    # live per the SHARED tracker, even though this process has no such job
    assert ops.get_operation(op_id, runtime=RT({}), is_live=lambda a: True)["status"] == ops.RUNNING
    ops.finish_operation(op_id, ops.SUCCEEDED)  # the owning worker's finalize still lands
    assert ops.get_operation(op_id, runtime=RT({}), is_live=lambda a: True)["status"] == ops.SUCCEEDED


def test_history_reads_resolve_abandoned_rows(db):
    op_id = ops.create_operation("update", "a", requested_by="rest", to_version="2")
    rows = ops.list_operations("a", runtime=RT({"a": _loaded("2")}), is_live=lambda a: False)
    assert rows[0]["status"] == ops.SUCCEEDED_UNOBSERVED
    assert ops.active_operation("a") is None  # persisted, no longer reported active
    assert op_id == rows[0]["id"]


@pytest.mark.parametrize("tok", [123, None, "", "é.é", "1.", "x.y", ["a"]])
def test_malformed_tokens_are_refusals(tok, monkeypatch):
    monkeypatch.setattr("src.api.workspace_api_key.get_workspace_api_key", lambda: "k")
    assert ops.verify_plan_token(tok, "update", "a", "1", "2") in (
        "plan_token_required", "plan_token_invalid")


class _Jobs:
    def __init__(self):
        self.failed = None

    def start(self, a):
        return types.SimpleNamespace(task=None)

    def mark_failed(self, a, e):
        self.failed = e

    def get(self, a):
        return types.SimpleNamespace(status="failed", error=self.failed, summary=None)

    async def is_installing_shared(self, a):
        return False


def test_update_refuses_a_target_that_moved_after_approval(monkeypatch):
    monkeypatch.setattr(ops.catalog_mod, "get_catalog",
                        lambda force=False: {"apps": [{"id": "a", "version": "3", "repo": "o/a"}]})
    jobs = _Jobs()
    touched = []
    rec = types.SimpleNamespace(cloud=types.SimpleNamespace(configured=False),
                                local=types.SimpleNamespace(upsert=lambda *a: touched.append(1)))

    async def run():
        ops.start_update("a", _loaded("1"), runtime=RT({"a": _loaded("1")}), reconciler=rec,
                         jobs=jobs, approved_version="2")
        await asyncio.sleep(0.05)

    asyncio.run(run())
    assert jobs.failed.startswith("plan_stale") and not touched


def test_operations_endpoint_accepts_a_post(db, monkeypatch):
    """Regression: the endpoint 422'd every request (Request resolved as a query param)."""
    app = FastAPI()
    mp.register_marketplace_ops_routes(app)
    app.dependency_overrides[require_identity] = lambda: {"sub": "t"}
    app.state.app_runtime = RT({"w": _loaded("1.0.0")})
    app.state.app_reconciler = object()
    app.state.app_install_jobs = _Jobs()
    monkeypatch.setattr(ops.catalog_mod, "get_catalog",
                        lambda force=False: {"apps": [{"id": "w", "version": "1.0.0", "repo": "o/w"}]})
    monkeypatch.setattr(ops.catalog_mod, "is_marketplace_app", lambda a, r: True)
    monkeypatch.setattr(ops, "_manifest_refusals", lambda e: [])

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post("/api/marketplace/operations", json={"action": "update", "app_id": "w"})
            assert r.status_code == 200, r.text
            assert r.json()["status"] == "noop"
            op = r.json()["operation_id"]
            g = await c.get(f"/api/marketplace/operations/{op}")
            assert g.status_code == 200 and g.json()["status"] == "noop"
            lst = await c.get("/api/marketplace/operations?app_id=w")
            assert lst.json()["operations"][0]["id"] == op

    asyncio.run(run())
