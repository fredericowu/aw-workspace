"""Proxy-token trust boundary for mounter apps (card 43d5bf3b-9510-8116, design
design-aw-app-filesystem-control-auth-v1).

The token proves a request came through core (IdentityGuard + reverse proxy)
rather than from a direct dial on the shared app network.
"""
import os
import stat
import threading

import httpx
import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route
from starlette.testclient import TestClient

from src.apps import remote_mounts as rm
from src.apps.proxy import ContainerReverseProxy
from src.apps.runtime import IdentityGuard


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("AW_WORKSPACE_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


# ---- token lifecycle ---------------------------------------------------


def test_token_is_random_0600_stable_and_never_the_workspace_key(home, monkeypatch):
    monkeypatch.setenv("AW_API_KEY", "master-key-value")
    a = rm.ensure_proxy_token("filesystem")
    assert len(a) >= 40 and a != "master-key-value" and "master-key-value" not in a
    assert rm.ensure_proxy_token("filesystem") == a == rm.read_proxy_token("filesystem")
    assert rm.ensure_proxy_token("other") != a  # per app
    mode = stat.S_IMODE(os.stat(rm._proxy_token_path("filesystem")).st_mode)
    assert mode == 0o600
    # no temp residue
    assert not [n for n in os.listdir(rm.paths.secrets_dir()) if n.endswith(".tmp")]


def test_concurrent_workers_converge_on_one_token(home):
    out, barrier = [], threading.Barrier(8)

    def go():
        barrier.wait()
        out.append(rm.ensure_proxy_token("filesystem"))

    ts = [threading.Thread(target=go) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(out) == 8 and len(set(out)) == 1 and out[0]
    assert rm.read_proxy_token("filesystem") == out[0]


def test_revoke_removes_token_and_remint_differs(home):
    first = rm.ensure_proxy_token("filesystem")
    rm.revoke_proxy_token("filesystem")
    rm.revoke_proxy_token("filesystem")  # idempotent
    assert rm.read_proxy_token("filesystem") == ""
    assert rm.ensure_proxy_token("filesystem") != first


def test_token_failure_degrades_to_no_env(home, monkeypatch):
    monkeypatch.setattr(rm.os, "link", lambda *a, **k: (_ for _ in ()).throw(OSError("ro")))
    assert rm.proxy_env("filesystem") == {}
    assert rm.read_proxy_token("filesystem") == ""


def test_token_is_never_logged(home, caplog):
    caplog.set_level("DEBUG")
    t = rm.proxy_env("filesystem")[rm.PROXY_TOKEN_ENV]
    assert t not in caplog.text


WS = "ws1"
IAT = 1_800_000_000
DAY = 24 * 3600


def login(**over):
    """Claims of an interactive login JWT, as aw-backend mints them."""
    c = {"sub": "11", "email": "a@b.c", "iat": IAT, "exp": IAT + 365 * DAY,
         "memberships": [{"workspace": WS, "role": "owner"}]}
    c.update(over)
    return {k: v for k, v in c.items() if v is not None}


@pytest.fixture
def ws_env(monkeypatch):
    monkeypatch.setenv("AW_WORKSPACE", WS)


@pytest.mark.parametrize(("claims", "kind"), [
    (None, "none"), ({}, "none"),
    ({"sub": "workspace-api-key", "api_key": True}, "api_key"),
    ({"sub": "awsk", "scoped": True, "rules": []}, "scoped"),
    ({"email": "no-sub@b.c"}, "none"),
    (login(role="Guest"), "guest"),
    (login(guest=True), "guest"),
])
def test_identity_kind_legacy_mapping(ws_env, claims, kind):
    assert rm.identity_kind(claims) == kind


@pytest.mark.parametrize("role", ["owner", "admin", "member", "Owner", " ADMIN "])
def test_login_member_is_user(ws_env, role):
    assert rm.identity_kind(login(memberships=[{"workspace": WS, "role": role}])) == "user"


def test_workspace_slug_membership_shape_is_user(ws_env):
    assert rm.identity_kind(
        login(memberships=[{"workspace_slug": WS, "role": "member"}])) == "user"


def test_cred_kind_connector(ws_env):
    assert rm.identity_kind(login(cred_kind="workspace_connector")) == "connector"
    assert rm.identity_kind(login(cred_kind="something-new")) == "other"


@pytest.mark.parametrize("claim", [{"token_use": "delegation"}, {"aud": "apmt-v1"},
                                   {"agent_slugs": ["x"]}])
def test_non_login_markers_are_not_user(ws_env, claim):
    assert rm.identity_kind(login(**claim)) == "other"


@pytest.mark.parametrize("memberships", [
    None, [], "member", [None], ["owner"],
    [{"workspace": "other", "role": "owner"}],
    [{"workspace": WS, "role": "viewer"}], [{"workspace": WS}],
    [{"workspace": WS, "role": "billing"}],
    [{"workspace": WS, "role": "owner"}, {"workspace": WS, "role": "viewer"}],
])
def test_missing_or_wrong_membership_is_not_user(ws_env, memberships):
    assert rm.identity_kind(login(memberships=memberships)) == "other"


@pytest.mark.parametrize("claims", [
    login(role="guest"), login(guest=True),
    login(memberships=[{"workspace": WS, "role": "guest"}]),
])
def test_guest_shapes_are_never_user(ws_env, claims):
    assert rm.identity_kind(claims) != "user"


def test_unknown_shape_without_membership_is_not_user(ws_env):
    # A future identity shape we cannot name has no membership for this
    # workspace, so the allowlist refuses it instead of defaulting to user.
    assert rm.identity_kind({"sub": "x", "kind": "visitor", "iat": IAT,
                             "exp": IAT + DAY}) == "other"


@pytest.mark.parametrize("over", [
    {"exp": IAT + 3650 * DAY}, {"exp": None}, {"iat": None}, {"exp": IAT},
    {"exp": IAT - 5}, {"exp": "x"}, {"exp": True}, {"exp": IAT + 367 * DAY},
])
def test_bad_lifetime_is_not_user(ws_env, over):
    assert rm.identity_kind(login(**over)) == "other"


def test_short_lived_login_and_boundary_are_user(ws_env):
    assert rm.identity_kind(login(exp=IAT + 300)) == "user"
    assert rm.identity_kind(login(exp=IAT + 366 * DAY)) == "user"


def test_workspace_unset_is_never_user(monkeypatch):
    monkeypatch.delenv("AW_WORKSPACE", raising=False)
    assert rm.identity_kind(login()) == "other"
    monkeypatch.setenv("AW_WORKSPACE", "  ")
    assert rm.identity_kind(login()) == "other"


def test_workspace_unset_logs_once(monkeypatch, caplog):
    monkeypatch.delenv("AW_WORKSPACE", raising=False)
    monkeypatch.setattr(rm, "_warned_workspace_unset", False)
    caplog.set_level("ERROR")
    rm.identity_kind(login())
    rm.identity_kind(login())
    assert caplog.text.count("AW_WORKSPACE is unset") == 1


def test_guest_elsewhere_does_not_demote_owner_here(ws_env):
    c = login(memberships=[{"workspace": WS, "role": "owner"},
                           {"workspace": "other", "role": "guest"}])
    assert rm.identity_kind(c) == "user"


def test_user_id_only_identity_is_never_user(ws_env):
    c = login()
    del c["sub"]
    c["user_id"] = "11"
    assert rm.identity_kind(c) == "other"


# ---- proxy stamping / stripping ---------------------------------------


def _client(monkeypatch, *, token, claims=None, guard=False):
    async def echo(request):
        h = request.headers
        return JSONResponse({k: h.get(k) for k in (
            "x-aw-proxy-token", "x-aw-identity-kind", "x-aw-identity-sub",
            "x-aw-identity-email")})

    upstream = Starlette(routes=[Route("/{p:path}", echo, methods=["GET", "POST"])])
    orig = httpx.AsyncClient.__init__

    def patched(self, *a, **kw):
        kw["transport"] = httpx.ASGITransport(app=upstream)
        orig(self, *a, **kw)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", patched)
    proxy = ContainerReverseProxy(
        "http://upstream", proxy_token=(lambda: token) if token is not None else None)

    async def with_identity(scope, receive, send):
        if claims is not None:
            scope["aw_identity"] = claims
        await proxy(scope, receive, send)

    return TestClient(Starlette(routes=[Mount("/api/apps/filesystem", app=with_identity)]))


FORGED = {"x-aw-proxy-token": "forged", "x-aw-identity-kind": "user",
          "x-aw-identity-sub": "forged-sub", "x-aw-identity-email": "f@x"}


def test_client_supplied_internal_headers_never_reach_a_non_mounter(monkeypatch):
    c = _client(monkeypatch, token=None, claims=None)
    body = c.get("/api/apps/filesystem/x", headers=FORGED).json()
    assert body == {"x-aw-proxy-token": None, "x-aw-identity-kind": None,
                    "x-aw-identity-sub": None, "x-aw-identity-email": None}


def test_forged_headers_are_replaced_for_a_mounter(monkeypatch, ws_env):
    c = _client(monkeypatch, token="real-token", claims=login(sub="u1", email="u@x"))
    body = c.get("/api/apps/filesystem/x", headers=FORGED).json()
    assert body == {"x-aw-proxy-token": "real-token", "x-aw-identity-kind": "user",
                    "x-aw-identity-sub": "u1", "x-aw-identity-email": "u@x"}


@pytest.mark.parametrize(("claims", "kind"), [
    ({"sub": "workspace-api-key", "api_key": True}, "api_key"),
    ({"sub": "k", "scoped": True}, "scoped"),
    (login(sub="u1"), "user"),
    (login(sub="u1", cred_kind="workspace_connector"), "connector"),
    ({"sub": "u1"}, "other"),
    (None, "none"),
])
def test_mounter_gets_kind_per_credential_class(monkeypatch, ws_env, claims, kind):
    c = _client(monkeypatch, token="t", claims=claims)
    body = c.get("/api/apps/filesystem/x", headers={"x-aw-identity-kind": "user"}).json()
    assert body["x-aw-identity-kind"] == kind and body["x-aw-proxy-token"] == "t"


def test_empty_token_stamps_nothing(monkeypatch, ws_env):
    c = _client(monkeypatch, token="", claims=login(sub="u1"))
    body = c.get("/api/apps/filesystem/x", headers=FORGED).json()
    assert body["x-aw-proxy-token"] is None and body["x-aw-identity-kind"] is None


def test_end_to_end_through_identity_guard(monkeypatch, ws_env):
    """Real IdentityGuard claims: master key => api_key, JWT => user."""
    async def echo(request):
        return JSONResponse({"kind": request.headers.get("x-aw-identity-kind")})

    upstream = Starlette(routes=[Route("/{p:path}", echo)])
    orig = httpx.AsyncClient.__init__
    monkeypatch.setattr(httpx.AsyncClient, "__init__", lambda self, *a, **kw: orig(
        self, *a, **{**kw, "transport": httpx.ASGITransport(app=upstream)}))
    import src.api.identity as identity
    monkeypatch.setattr(identity, "decode_identity_jwt",
                        lambda t: {"good": login(sub="u1"),
                                   "conn": login(sub="u1", cred_kind="workspace_connector"),
                                   "stranger": login(sub="u1", memberships=[
                                       {"workspace": "elsewhere", "role": "owner"}]),
                                   }.get(t))
    proxy = ContainerReverseProxy("http://upstream", proxy_token=lambda: "t")
    c = TestClient(Starlette(routes=[
        Mount("/api/apps/filesystem", app=IdentityGuard(proxy, app_id="filesystem"))]))
    assert c.get("/api/apps/filesystem/x").status_code == 401
    r = c.get("/api/apps/filesystem/x", headers={"authorization": "Bearer good"})
    assert r.json() == {"kind": "user"}
    for tok, want in (("conn", "connector"), ("stranger", "other")):
        r = c.get("/api/apps/filesystem/x", headers={"authorization": f"Bearer {tok}"})
        assert r.json() == {"kind": want}


# ---- WebSocket path ------------------------------------------------------


def test_ws_connect_carries_core_headers_and_not_client_copies(monkeypatch):
    import asyncio

    import websockets

    seen = {}

    class _Up:
        async def close(self): ...
        def __aiter__(self): return self
        async def __anext__(self): raise StopAsyncIteration

    async def fake_connect(url, **kw):
        seen.update(kw)
        return _Up()

    monkeypatch.setattr(websockets, "connect", fake_connect)
    proxy = ContainerReverseProxy("http://up", proxy_token=lambda: "tok")
    events = iter([{"type": "websocket.connect"}, {"type": "websocket.disconnect"}])

    async def receive():
        return next(events, {"type": "websocket.disconnect"})

    async def send(m): ...

    scope = {"type": "websocket", "path": "/ws", "root_path": "", "query_string": b"",
             "headers": [(b"x-aw-proxy-token", b"forged"), (b"x-aw-identity-kind", b"user")],
             "aw_identity": {"sub": "workspace-api-key", "api_key": True}}
    asyncio.run(proxy(scope, receive, send))
    hdrs = dict(seen["additional_headers"])
    assert hdrs["x-aw-proxy-token"] == "tok" and hdrs["x-aw-identity-kind"] == "api_key"
    assert "forged" not in hdrs.values()


def test_ws_connect_without_token_adds_no_headers(monkeypatch):
    import asyncio

    import websockets

    seen = {}

    async def fake_connect(url, **kw):
        seen.update(kw)
        raise OSError("stop")

    monkeypatch.setattr(websockets, "connect", fake_connect)
    proxy = ContainerReverseProxy("http://up")

    async def receive(): return {"type": "websocket.connect"}
    async def send(m): ...

    asyncio.run(proxy({"type": "websocket", "path": "/", "root_path": "", "query_string": b"",
                       "headers": [(b"x-aw-proxy-token", b"forged")]}, receive, send))
    assert seen["additional_headers"] is None
