"""Marketplace ops layer: plan matrix, plan token, status resolution, finalize."""
import asyncio
import types

import pytest

from src.apps import marketplace_ops as ops


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv("AW_APPS_ROOT", "/opt/aw-workspace/apps")
    monkeypatch.setattr("src.api.workspace_api_key.get_workspace_api_key", lambda: "k-test")
    monkeypatch.setattr(ops.catalog_mod, "is_marketplace_app", lambda app_id, repo: True)


def _loaded(version, *, signed=True, tier="inprocess", contributes=None, deps=None,
            package_dir="/opt/aw-workspace/apps/x"):
    manifest = types.SimpleNamespace(
        version=version, tier=tier, contributes=contributes or {},
        dependencies={"apps": deps or []}, id="x")
    return types.SimpleNamespace(manifest=manifest, signed=signed, package_dir=package_dir)


class FakeRuntime:
    def __init__(self, apps):
        self.apps = apps

    def get(self, slug):
        return self.apps.get(slug)

    def is_loaded(self, slug):
        return slug in self.apps

    def loaded_slugs(self):
        return list(self.apps)


def _cat(*entries):
    return {"apps": [{"id": i, "version": v, "repo": f"o/{i}", **extra}
                     for i, v, *rest in entries for extra in [rest[0] if rest else {}]]}


def _plan(action, app_id, runtime, catalog):
    return ops.plan(action, app_id, runtime=runtime, catalog=catalog, check_manifest=False)


def test_install_not_installed():
    p = _plan("install", "weather", FakeRuntime({}), _cat(("weather", "1.0.0")))
    assert p["effect"] == "install" and not p["refusals"] and p["plan_token"]


def test_install_already_current_is_noop():
    rt = FakeRuntime({"weather": _loaded("1.0.0")})
    assert _plan("install", "weather", rt, _cat(("weather", "1.0.0")))["effect"] == "noop"


def test_update_outdated_and_current_and_missing():
    rt = FakeRuntime({"weather": _loaded("1.0.0")})
    assert _plan("update", "weather", rt, _cat(("weather", "1.1.0")))["effect"] == "upgrade"
    assert _plan("update", "weather", rt, _cat(("weather", "1.0.0")))["effect"] == "noop"
    p = _plan("update", "ghost", rt, _cat(("weather", "1.0.0")))
    assert p["refusals"][0]["code"] in ("not_in_catalog",) and p["plan_token"] is None
    p = _plan("update", "weather", FakeRuntime({}), _cat(("weather", "1.0.0")))
    assert p["refusals"][0]["code"] == "not_installed"


def test_update_with_stale_trust_is_not_noop(monkeypatch):
    monkeypatch.setattr(ops.catalog_mod, "is_marketplace_app", lambda a, r: True)
    rt = FakeRuntime({"weather": _loaded("1.0.0", signed=False)})
    assert _plan("update", "weather", rt, _cat(("weather", "1.0.0")))["effect"] == "upgrade"


def test_hazards_gateway_runners_container_and_token_required():
    rt = FakeRuntime({"mcp-gateway": _loaded("1.0.0", tier="container"),
                      "agents-platform-runners": _loaded("1.0.0")})
    cat = _cat(("mcp-gateway", "1.1.0"), ("agents-platform-runners", "1.1.0"))
    g = _plan("update", "mcp-gateway", rt, cat)
    assert {"gateway_restart", "container_recreate"} <= set(g["hazards"])
    assert g["detach"] and g["token_required"]
    r = _plan("update", "agents-platform-runners", rt, cat)
    assert "run_host_reload" in r["hazards"] and r["detach"]


def test_plain_update_needs_no_token():
    rt = FakeRuntime({"weather": _loaded("1.0.0")})
    p = _plan("update", "weather", rt, _cat(("weather", "1.1.0")))
    assert not p["hazards"] and not p["token_required"]


def test_dependents_and_deps_to_install():
    rt = FakeRuntime({"base": _loaded("1.0.0"),
                      "child": _loaded("1.0.0", deps=[{"id": "base"}])})
    p = _plan("update", "base", rt, _cat(("base", "2.0.0")))
    assert p["dependents"] == ["child"]
    cat = {"apps": [{"id": "new", "version": "1", "repo": "o/new",
                     "dependencies": {"apps": ["base", "missing"]}}]}
    assert _plan("install", "new", rt, cat)["dependencies_to_install"] == ["missing"]


def test_token_roundtrip_tamper_expiry_and_drift():
    tok, exp = ops.sign_plan("update", "a", "1", "2", now=1000)
    assert ops.verify_plan_token(tok, "update", "a", "1", "2", now=1001) is None
    assert ops.verify_plan_token(None, "update", "a", "1", "2") == "plan_token_required"
    assert ops.verify_plan_token("garbage", "update", "a", "1", "2") == "plan_token_invalid"
    assert ops.verify_plan_token(tok, "update", "a", "1", "2", now=exp + 1) == "plan_token_expired"
    # state moved between plan and apply
    assert ops.verify_plan_token(tok, "update", "a", "1", "3", now=1001) == "plan_token_invalid"
    assert ops.verify_plan_token(tok, "install", "a", "1", "2", now=1001) == "plan_token_invalid"
    forged = f"{exp + 999}.{tok.split('.', 1)[1]}"
    assert ops.verify_plan_token(forged, "update", "a", "1", "2", now=1001) == "plan_token_invalid"


def _row(status="running", app="a", to="2"):
    return types.SimpleNamespace(status=status, app_id=app, to_version=to)


def test_resolve_status_never_leaves_running():
    rt = FakeRuntime({"a": _loaded("2")})
    assert ops.resolve_status(_row(), runtime=rt, jobs_active=True) == "running"
    assert ops.resolve_status(_row(), runtime=rt, jobs_active=False) == ops.SUCCEEDED_UNOBSERVED
    assert ops.resolve_status(_row(to="3"), runtime=rt, jobs_active=False) == ops.INTERRUPTED
    assert ops.resolve_status(_row(), runtime=FakeRuntime({}), jobs_active=False) == ops.INTERRUPTED
    assert ops.resolve_status(_row(status="failed"), runtime=rt, jobs_active=False) == "failed"


class _Jobs:
    def __init__(self, status, summary=None, error=None):
        self.job = types.SimpleNamespace(status=status, summary=summary, error=error)

    def get(self, app_id):
        return self.job


@pytest.mark.parametrize("job,loaded,to,want", [
    (_Jobs("installed", {}), "2", "2", ops.SUCCEEDED),
    (_Jobs("installed", {}), "1", "2", ops.FAILED),          # job green, runtime old
    (_Jobs("installed", {"status": "no-op"}), "1", "1", ops.NOOP),
    (_Jobs("failed", error="boom"), "1", "2", ops.FAILED),
])
def test_finalize_requires_loaded_version_to_match(monkeypatch, job, loaded, to, want):
    seen = {}
    monkeypatch.setattr(ops, "finish_operation",
                        lambda op, status, error=None, loaded_version=None: seen.update(s=status))
    rt = FakeRuntime({"a": _loaded(loaded)})
    asyncio.run(ops._finalize("op1", "a", job, rt, to))
    assert seen["s"] == want


def test_finalize_without_operation_id_is_a_noop():
    asyncio.run(ops._finalize(None, "a", _Jobs("installed"), FakeRuntime({}), "2"))
