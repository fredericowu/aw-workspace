"""Tier-1 in-process hot-load runtime (ADR Decision 3) — the hard part.

Loads an app's Python plugin into the RUNNING aw-workspace FastAPI process and
hot-registers its backend routes under ``/api/apps/<slug>`` with **no restart**;
hot-unregisters on uninstall. Each app's routes live in their OWN sub-app
(``FastAPI()``), mounted as a single ``Mount`` entry in ``host.router.routes`` —
so add/remove is one list mutation Starlette picks up per request. Mutations run
in the event loop guarded by an ``asyncio.Lock``.

On unload: remove the Mount first (no NEW requests route to the app), then await
in-flight requests draining (with timeout), fire ``on_deactivate`` hooks,
``await plugin.deactivate()``, then unimport the app's modules and drop refs.
Every mount is journaled; uninstall replays the journal in reverse.
"""
from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import logging
import os
import re
import sys
from dataclasses import dataclass, field
from typing import Any, Callable

from fastapi import FastAPI
from starlette.routing import Host, Mount, get_route_path
from starlette.types import Receive, Scope, Send

import types

from src.apps import hostpower
from src.apps import remote_mounts
from src.apps import paths
from src.apps.fetch import apps_root
from src.apps.base import AppContext, Plugin
from src.apps.capabilities import filter_grants
from src.apps.commands import CommandInstaller, HealInFlightError
from src.apps.containers import (WORKSPACE_HOST_ENV, ContainerError, ContainerSupervisor,
                                 expand_env, expand_value)
from src.apps.agents_md import AgentsMdError, AgentsMdRegistry
from src.apps.journal import ActionJournal
from src.apps.manifest import PUBLIC_PATHS_APPROVED_KEY, Manifest, load_manifest
from src.apps.proxy import ContainerReverseProxy
from src.apps.window_chrome import stamp_window
from src.apps.secret_store import SecretStore
from src.apps.services import ServiceSupervisor
from src.apps import skill_sources
from src.apps import agents as agents_mod
from src.apps import gateway_profiles
from src.apps import mcp_template
from src.apps import repos as repos_mod
from src.apps import tasks as tasks_mod
from src.apps.agents import AgentsRegistry
from src.apps.knowledge import KnowledgeError, KnowledgeRegistry
from src.apps.repos import RepoError, ReposRegistry
from src.apps.skills import SkillError, SkillsRegistry
from src.apps.tasks import TasksRegistry
from src.apps.watchdog import WatchdogSupervisor
from src.libs import agent_sync

log = logging.getLogger(__name__)

DEFAULT_DRAIN_TIMEOUT = float(os.environ.get("AW_APPS_DRAIN_TIMEOUT", "10"))
DEFAULT_WORKSPACE_CONTAINER_DIR = "/opt/aw-workspace"

# System-CLI healer cadence — see CommandInstaller's module docstring for why
# this exists. "__system__" can't collide with a real app slug (manifest.
# SLUG_RE requires slugs to start with a letter), so it's a safe sentinel key
# for the runtime's own watchdog task.
DEFAULT_CLI_HEAL_INTERVAL_S = float(os.environ.get("AW_APPS_CLI_HEAL_INTERVAL_S", "300"))
_SYSTEM_APP_ID = "__system__"
_CLI_HEALER_APP_ID = _SYSTEM_APP_ID  # back-compat alias
_CLI_HEALER_TASK_ID = "system-cli-health"

# MCP-gateway rescan cadence. The install/uninstall/config-save hooks push a
# reload the moment an app changes what the gateway's app-scan would find;
# this is the safety net UNDER those hooks, for the paths no hook covers —
# chiefly boot, where an already-running gateway scanned before the inprocess
# apps activated and rewrote their mcp.json (aw-app-whiteboard and
# aw-app-presentations both went missing this way, 2026-08-12: 183 tools
# instead of 209). Set to 0 to disable.
#
# 60s, not the original 300s. The boot reload in routes.py cannot close this
# on its own: it fires once the workspace's apps are up, but the gateway is a
# CONTAINER this same boot restarts, and a gateway that comes up afterwards
# scans while the workspace API is still booting, connects to nothing, and
# serves 0 tools for every Tier-1 upstream until something reloads it. There
# is no ordering between the two, so the honest fix is to converge fast:
# 5 minutes of "Unknown tool" for show_diff/whiteboard/presentations is a real
# outage for every agent, and a reload is differential and cheap (a no-op pass
# is one HTTP call and a few hundred ms).
#
# The deeper fix belongs in aw-mcp-gateway — an upstream that fails to connect
# during a scan should be retried, not left at zero tools until someone else
# happens to reload it. Until that lands, this bounds the damage.
DEFAULT_MCP_RESCAN_INTERVAL_S = float(os.environ.get("AW_APPS_MCP_RESCAN_INTERVAL_S", "60"))
_MCP_RESCAN_TASK_ID = "mcp-gateway-rescan"

# PID-1 orphan-zombie reaper cadence. This container's CMD runs the workspace
# process directly with no init/tini wrapper, so it IS PID 1 — any process
# that ends up reparented onto it (see src.api.terminal_manager.kill_proc_tree
# and reap_pid1_orphans's docstrings) has nothing else that will ever wait()
# it. 60s, matching the MCP rescan default: this is a slow safety net, not a
# tight loop — reap_pid1_orphans only touches a pid once it has shown up as a
# zombie on two consecutive ticks specifically so this interval stays well
# clear of a live subprocess.run() reaping its own child (milliseconds).
DEFAULT_ZOMBIE_REAP_INTERVAL_S = float(os.environ.get("AW_APPS_ZOMBIE_REAP_INTERVAL_S", "60"))
_ZOMBIE_REAP_TASK_ID = "pid1-zombie-reap"

# Cadence of the AW_WORKSPACE_HOST audit (ContainerSupervisor.workspace_host_
# drift). A tick is one cheap `containers.get()` + attrs read per registered
# Tier-2 container and recreates nothing when the identity hasn't moved, so
# 300s matches the CLI healer rather than the 60s reaction-time loops.
DEFAULT_WORKSPACE_HOST_HEAL_INTERVAL_S = float(
    os.environ.get("AW_APPS_WORKSPACE_HOST_HEAL_INTERVAL_S", "300"))
_WORKSPACE_HOST_TASK_ID = "workspace-host-drift"

# Cookie the central-identity JWT lands in (mirrors src.api.identity.COOKIE_NAME).
_ID_COOKIE = "aw_id_jwt"


def _cookie_value(cookie_header: str, name: str) -> str:
    """Pull one cookie value out of a raw ``Cookie:`` header (no deps)."""
    from http.cookies import SimpleCookie
    try:
        jar = SimpleCookie()
        jar.load(cookie_header)
        morsel = jar.get(name)
        return morsel.value if morsel else ""
    except Exception:
        return ""


def _headers_dict(scope: Scope) -> dict[bytes, bytes]:
    return {k.lower(): v for k, v in (scope.get("headers") or [])}


class _NotAnApiKey:
    """Sentinel type: no usable API key here — fall through to the JWT."""

    __slots__ = ()


_NOT_AN_API_KEY = _NotAnApiKey()


def _resolve_api_key_header(api_key: str) -> "dict | None | _NotAnApiKey":
    """Claims for an ``X-Api-Key`` value, ``None`` when it IS a scoped key but
    not a valid one, or :data:`_NOT_AN_API_KEY` when there is nothing here to
    authenticate with (no header, or a non-matching master key — both of
    which fall through to the JWT, exactly as before).

    The three-way return is what keeps the two credential classes from
    bleeding into each other. A value carrying the scoped prefix (``awsk_``)
    is resolved ONLY as a scoped key: if that fails the answer is ``None`` →
    401/4401, never retried against the master key, or a mistyped scoped key
    would silently fall back to a workspace-wide credential. A value without
    the prefix takes today's master-key path, byte for byte.
    """
    from src.api.scoped_api_keys import is_scoped_key, resolve_scoped_key
    from src.api.workspace_api_key import verify_workspace_api_key
    if not api_key:
        return _NOT_AN_API_KEY
    if is_scoped_key(api_key):
        return resolve_scoped_key(api_key)
    if verify_workspace_api_key(api_key):
        return {"sub": "workspace-api-key", "api_key": True}
    return _NOT_AN_API_KEY


def _default_verify_http(scope: Scope) -> dict | None:
    """Verify the identity JWT on an HTTP scope (bearer header or apex cookie),
    or the ``X-Api-Key`` header — either the workspace-wide master key
    (``src.api.workspace_api_key``), which lets another app/MCP authenticate
    into ANY installed app's routes without a browser-issued JWT (first
    consumer: an external whiteboard MCP process), or an ``awsk_`` scoped key
    (``src.api.scoped_api_keys``), whose claims carry the route rules
    :class:`IdentityGuard` then enforces."""
    from src.api.identity import decode_identity_jwt
    from src.api.workspace_api_key import HEADER_NAME
    headers = _headers_dict(scope)
    api_key = headers.get(HEADER_NAME.lower().encode(), b"").decode()
    resolved = _resolve_api_key_header(api_key)
    if not isinstance(resolved, _NotAnApiKey):
        return resolved
    auth = headers.get(b"authorization", b"").decode()
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
        if token:
            claims = decode_identity_jwt(token)
            if claims is not None:
                return claims
    # A standalone app can use Authorization for its own session while
    # the browser's workspace cookie authenticates the proxy request.
    token = _cookie_value(headers.get(b"cookie", b"").decode(), _ID_COOKIE)
    return decode_identity_jwt(token) if token else None


def _default_verify_ws(scope: Scope) -> dict | None:
    """Verify a WebSocket handshake: workspace ``X-Api-Key`` header, then the
    identity JWT (``?token=`` query param, then the apex ``aw_id_jwt`` cookie).

    A JS ``new WebSocket()`` in a real browser tab can't set custom headers,
    so a human's session always resolves via the query-param/cookie path
    (same order as ``src.api.identity.authorize_ws``) — this mirrors
    ``_default_verify_http``'s API-key check for the same reason that one
    exists: a non-browser caller (this workspace's own CLI, an external MCP,
    a CDP-driven automation tool that CAN set upgrade-request headers) needs
    a way in that isn't a browser-issued JWT. Confirmed missing live
    2026-08-08: a Tier-2 app's WebSocket-dependent UI (aw-app-code-server's
    extension host connections) hung/timed out under a Playwright session
    authenticated only via ``X-Api-Key`` — every one of its WS handshakes
    was silently 4401ing since this function never looked at the header the
    HTTP requests in the very same session were already passing.
    """
    from urllib.parse import parse_qs

    from src.api.identity import decode_identity_jwt
    from src.api.workspace_api_key import HEADER_NAME
    headers = _headers_dict(scope)
    api_key = headers.get(HEADER_NAME.lower().encode(), b"").decode()
    resolved = _resolve_api_key_header(api_key)
    if not isinstance(resolved, _NotAnApiKey):
        return resolved
    qs = parse_qs(scope.get("query_string", b"").decode())
    token = (qs.get("token") or [""])[0]
    if not token:
        token = _cookie_value(headers.get(b"cookie", b"").decode(), _ID_COOKIE)
    return decode_identity_jwt(token) if token else None


# A presentation share link is the one app route whose credential is a
# query-string token that is NOT an identity JWT, so _default_verify_http
# above can only ever fail it: `share_presentation` mints an opaque UUID and
# only aw-app-presentations' own `validate_share_token` can judge it. The
# recipient opens the URL in a browser carrying no cookie and no X-Api-Key —
# they are usually not a workspace user at all — so this guard 401ed every
# share link before the app ever saw one (confirmed 2026-08-18: the URL
# returned {"detail":"unauthorized"} from here once aw-backend's tunnel edge
# was made to forward it).
#
# Matched against the FULL request path on purpose: that pins the exemption
# to this one app's mount, where a mount-relative match would also exempt any
# other app that happened to serve /presentations/<id>/html. GET only, and
# only with a non-empty token — the rest of the app's REST surface, and this
# same path without a token, keep the normal identity requirement. The app
# still 403s an unknown or expired token, so this widens nothing on its own;
# it only lets the request reach the gate that can actually decide.
_SHARE_LINK_PATH_RE = re.compile(
    r"^/api/apps/presentations/presentations/[^/]+/html$"
)


def _is_presentation_share_link(scope: Scope) -> bool:
    """True for ``GET /api/apps/presentations/presentations/<id>/html?token=``."""
    if scope.get("type") != "http":
        return False
    if (scope.get("method") or "").upper() != "GET":
        return False
    if not _SHARE_LINK_PATH_RE.match(scope.get("path", "/") or "/"):
        return False
    from urllib.parse import parse_qs

    qs = parse_qs((scope.get("query_string") or b"").decode("latin-1"))
    return any(v.strip() for v in qs.get("token", []))


def _local_paths_for(loaded: "LoadedApp") -> list[str]:
    """Mount-relative ``local_paths`` an app is allowed to bypass auth on.

    Only honored when the app was actually granted ``routes:local`` (declaring
    it in the manifest is not enough — an unsigned/side-loaded app could still
    have it stripped by :func:`src.apps.capabilities.filter_grants`, though
    it's low-risk so that's not the common case).
    """
    if "routes:local" not in loaded.granted_permissions:
        return []
    paths: list[str] = []
    for route in loaded.manifest.contributes.get("routes", []) or []:
        if isinstance(route, dict):
            paths.extend(str(p) for p in route.get("local_paths", []) or [])
    return paths


def _public_paths_for(loaded: "LoadedApp") -> list[str]:
    """Full request paths of ``loaded`` that skip identity auth, or ``[]``.

    The ``routes:local`` sibling for callers that are NOT local: a third-party
    webhook sender (Shopify) holds no workspace credential at all, and the
    app's own signature check is the only thing that can judge it. Three
    conditions, all required, so no single one opens anything:

    * the app was GRANTED ``routes:public`` (declaring it is not enough),
    * the manifest names the path exactly (``Manifest.public_paths``,
      validated to sit strictly below the app's own ``/api/apps/<slug>/``), and
    * the owner approved it for this install — the framework config flag
      ``public_paths_approved``. Checked per request by the guard (see
      ``public_paths_approved`` below), not here, so revoking it in the config
      modal takes effect without a remount.
    """
    if "routes:public" not in loaded.granted_permissions:
        return []
    return list(loaded.manifest.public_paths)


class IdentityGuard:
    """ASGI wrapper enforcing the central identity JWT on an app's sub-app.

    F1 mounts the raw sub-app, so every ``/api/apps/<slug>/*`` route is
    unauthenticated (framework routes use ``Depends(require_identity)``; app
    routes never did). This guard is inserted by :meth:`AppRuntime._mount`
    between the ``Mount`` and the ``_DrainableApp`` so the app never sees an
    unauthenticated request (F6 Capability 1):

    * ``http`` — missing/invalid token → 401 JSON, app never invoked.
    * ``websocket`` — missing/invalid token → accept then ``close(4401)`` before
      the app accepts (mirrors ``src/api/terminal.py``); app never invoked.

    By default all app routes are guarded (401/4401 on missing or invalid
    identity). A managed app can set ``auth_required: false`` in its
    framework config to let the app decide access itself instead — but this
    is NOT "no auth", it's "the app's own auth is the final gate": identity
    is still verified and forwarded (``scope["aw_identity"]``) whenever the
    caller presents one (e.g. a logged-in browser's cookie), just never
    required. This lets one route serve both a cookie-based dashboard caller
    and a bearer-token-only external caller under the same relaxed setting —
    see ``mcp-gateway``'s ``admin/config``, which accepts either. The
    ``routes:local`` bypass below remains narrower and unconditional: loopback
    callers only, only for declared local paths, no identity check attempted
    at all. Verifiers are injectable for tests.

    ``local_paths`` (ADR "Apps Own Their Front + Back Routes" Decision 2): a
    mount-relative path (e.g. ``/eval``) that skips the JWT check when the
    caller's ``scope.client.host`` is a loopback address — the escape hatch
    for agent-driven endpoints called from inside the workspace with no
    cookie/bearer token. Only populated when the app was granted
    ``routes:local`` (:meth:`AppRuntime._attach_mount`).

    On a successful identity verification, the decoded claims are stashed at
    ``scope["aw_identity"]`` so app WS/HTTP handlers can read who's calling
    (``websocket.scope.get("aw_identity")``) — a local-bypass request has no
    claims, so it's simply absent.

    **Authorization, on top of authentication** (docs/design/scoped-api-keys.md):
    once claims exist, two of the three credential classes are not
    unconditionally allowed through, and both checks run in the relaxed
    branch too — an explicitly presented credential must never grant, nor
    masquerade as, more than it carries, and silently downgrading it to
    anonymous would hide the misconfiguration instead of reporting it:

    * an ``awsk_`` **scoped key** (``claims["scoped"]``) is allowed only on
      routes its scope covers — otherwise **403** (HTTP) / close **4403**
      (WS). 4403 and not 4401 so a caller can tell "wrong credential" from
      "right credential, wrong route".
    * the **master key** (``claims["api_key"]``) is refused with **403** on
      an app configured ``auth_type: scoped``. That is the ONLY thing
      ``auth_type`` does — it never gates scoped keys, whose scope is the
      single authority (design, rejected alternative 3).

    Both run AFTER ``_local_bypass`` and the share-link carve-out, which are
    unconditional and deliberately never scope-checked: a loopback
    ``local_paths`` call presents no credential to scope in the first place.
    """

    _LOCAL_HOSTS = ("127.0.0.1", "::1")

    def __init__(self, app: Any, verify_http=None, verify_ws=None,
                 local_paths: "list[str] | None" = None,
                 auth_required: "bool | Callable[[], bool]" = True,
                 app_id: str = "",
                 auth_type: "str | Callable[[], str]" = "workspace",
                 public_paths: "list[str] | None" = None,
                 public_paths_approved: "bool | Callable[[], bool]" = False) -> None:
        self.app = app
        self._verify_http = verify_http or _default_verify_http
        self._verify_ws = verify_ws or _default_verify_ws
        self._local_paths = frozenset(local_paths or [])
        self._auth_required = auth_required
        self.app_id = app_id
        self._auth_type = auth_type
        self._public_paths = frozenset(public_paths or [])
        self._public_paths_approved = public_paths_approved

    def _requires_auth(self) -> bool:
        if callable(self._auth_required):
            return bool(self._auth_required())
        return bool(self._auth_required)

    def _auth_type_value(self) -> str:
        """Treat legacy values other than ``"scoped"`` as ``"workspace"``."""
        raw = self._auth_type() if callable(self._auth_type) else self._auth_type
        return "scoped" if str(raw) == "scoped" else "workspace"

    def _denial(self, scope: Scope, claims: dict) -> str | None:
        """403 detail for claims this route refuses, or ``None`` to proceed."""
        if claims.get("scoped"):
            from src.api.scoped_api_keys import scope_allows
            # A WS handshake has no scope["method"]; it IS an HTTP GET
            # upgrade, so that is what a rule's optional `methods` list is
            # matched against.
            method = (scope.get("method") or "GET").upper()
            if not scope_allows(claims.get("rules"), self.app_id,
                                get_route_path(scope), method):
                return "forbidden: key scope does not cover this route"
            return None
        if claims.get("api_key") and self._auth_type_value() == "scoped":
            return "forbidden: workspace key not accepted (auth_type=scoped)"
        return None

    def _public_bypass(self, scope: Scope) -> bool:
        """True for an HTTP request to one of the app's approved public paths.

        Matched against the FULL path (``scope["path"]``), so only the
        ``/api/apps/<slug>/...`` mount can match — the per-app subdomain mount
        sees a prefix-less path and stays gated. Exact match only; HTTP only
        (the caller wraps this in the ``http`` branch)."""
        if not self._public_paths:
            return False
        if (scope.get("path") or "") not in self._public_paths:
            return False
        approved = self._public_paths_approved
        return bool(approved() if callable(approved) else approved)

    def _local_bypass(self, scope: Scope) -> bool:
        if not self._local_paths:
            return False
        client = scope.get("client")
        host = client[0] if client else None
        if host not in self._LOCAL_HOSTS:
            return False
        # scope["path"] is the FULL path — Mount only adjusts root_path, not
        # path (starlette.routing.Mount.matches) — so the mount-relative
        # remainder has to be derived the same way starlette itself does.
        return get_route_path(scope) in self._local_paths

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        stype = scope["type"]
        if stype == "http":
            if (self._local_bypass(scope) or _is_presentation_share_link(scope)
                    or self._public_bypass(scope)):
                await self.app(scope, receive, send)
                return
            if not self._requires_auth():
                # "App decides": the framework no longer hard-gates this
                # route, but a caller's identity is still verified and
                # forwarded when present (e.g. a logged-in browser session)
                # — only a MISSING/invalid identity is tolerated instead of
                # 401ing, deferring the final call to the app's own auth (a
                # bearer token, an API key, ...). Without this, an app that
                # turns auth_required off to accept external bearer-token
                # callers would ALSO stop seeing identity for its own
                # dashboard users, breaking any admin UI that expects
                # scope["aw_identity"] to be set for a normal logged-in call.
                claims = self._verify_http(scope)
                if claims is not None:
                    denial = self._denial(scope, claims)
                    if denial is not None:
                        await self._send_403(send, denial)
                        return
                    scope["aw_identity"] = claims
                await self.app(scope, receive, send)
                return
            claims = self._verify_http(scope)
            if claims is None:
                await self._send_401(send)
                return
            denial = self._denial(scope, claims)
            if denial is not None:
                await self._send_403(send, denial)
                return
            scope["aw_identity"] = claims
        elif stype == "websocket":
            if self._local_bypass(scope):
                await self.app(scope, receive, send)
                return
            if not self._requires_auth():
                claims = self._verify_ws(scope)
                if claims is not None:
                    if self._denial(scope, claims) is not None:
                        await self._reject_ws(receive, send, code=4403)
                        return
                    scope["aw_identity"] = claims
                await self.app(scope, receive, send)
                return
            claims = self._verify_ws(scope)
            if claims is None:
                await self._reject_ws(receive, send)
                return
            if self._denial(scope, claims) is not None:
                await self._reject_ws(receive, send, code=4403)
                return
            scope["aw_identity"] = claims
        await self.app(scope, receive, send)

    @staticmethod
    async def _send_401(send: Send) -> None:
        body = b'{"detail":"unauthorized"}'
        await send({
            "type": "http.response.start", "status": 401,
            "headers": [(b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode())],
        })
        await send({"type": "http.response.body", "body": body})

    @staticmethod
    async def _send_403(send: Send, detail: str) -> None:
        # 403, not 401: the credential IS valid, this route is just outside
        # what it carries. Collapsing the two would tell a caller to go look
        # for a better token when the token is fine.
        body = json.dumps({"detail": detail}).encode()
        await send({
            "type": "http.response.start", "status": 403,
            "headers": [(b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode())],
        })
        await send({"type": "http.response.body", "body": body})

    @staticmethod
    async def _reject_ws(receive: Receive, send: Send, code: int = 4401) -> None:
        # Drain the connect event, accept, then close with the unauthorized code
        # (4401) — same handshake as terminal.py so the browser sees a real code.
        # 4403 instead when the credential was valid but out of scope, so a
        # caller can tell the two apart (a WS close has no response body to
        # carry a detail string).
        try:
            await receive()  # websocket.connect
        except Exception as exc:
            log.debug("apps: _reject_ws drain of websocket.connect failed: %s", exc)
        await send({"type": "websocket.accept"})
        await send({"type": "websocket.close", "code": code})


class _DrainableApp:
    """ASGI wrapper tracking in-flight HTTP/WS requests for one app's sub-app.

    Lets the runtime await a clean drain before unimporting the app.
    """

    def __init__(self, app: Any) -> None:
        self.app = app
        self._active = 0
        self._idle = asyncio.Event()
        self._idle.set()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        self._active += 1
        self._idle.clear()
        try:
            await self.app(scope, receive, send)
        finally:
            self._active -= 1
            if self._active <= 0:
                self._active = 0
                self._idle.set()

    @property
    def active(self) -> int:
        return self._active

    async def drain(self, timeout: float) -> bool:
        """Wait until no requests are in flight. Returns False on timeout."""
        try:
            await asyncio.wait_for(self._idle.wait(), timeout)
            return True
        except asyncio.TimeoutError:
            return False


class _ContainerPlugin(Plugin):
    """No-op plugin standing in for a Tier-2 (container) app.

    A container app runs its backend in the container, not in-process — there is
    no Python entrypoint to activate. This keeps the ``LoadedApp`` shape uniform
    (drain hooks / deactivate() are safe no-ops) so unload works unchanged.
    """

    async def activate(self, ctx: "AppContext") -> None:  # pragma: no cover
        return None

    async def deactivate(self) -> None:
        return None


_HASH_CACHE: dict[str, tuple[tuple, str]] = {}


def _file_sha256(path: str) -> str:
    """sha256 of a file, memoised on (inode, size, mtime_ns, ctime_ns) so a
    polling client does not re-read every bundle on each ``/contributions``
    request. ctime cannot be restored by an overwrite, so a same-size,
    same-mtime replacement still invalidates the entry."""
    try:
        st = os.stat(path)
    except OSError:
        return ""
    key = (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    cached = _HASH_CACHE.get(path)
    if cached and cached[0] == key:
        return cached[1]
    h = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
    except OSError:
        return ""
    digest = h.hexdigest()
    _HASH_CACHE[path] = (key, digest)
    return digest


@dataclass
class LoadedApp:
    manifest: Manifest
    plugin: Plugin
    ctx: AppContext
    package_dir: str
    granted_permissions: list[str]
    config: dict[str, Any] = field(default_factory=dict)
    signed: bool = False
    mount: Mount | None = None
    host_mount: Host | None = None
    drainable: _DrainableApp | None = None
    module_prefix: str = ""


#: One ``${source.name}`` occurrence (optionally chained with ``|``), anywhere
#: inside a larger string — same grammar as ``src/apps/mcp_template.py``'s
#: ``_EMBEDDED``, applied here to a declarative window's ``spec_data``
#: instead of ``mcp.json``. Kept as its own copy rather than imported: this
#: one additionally has to know which occurrences to REFUSE (see
#: ``_expand_window_node`` below), which mcp_template's does not.
_WINDOW_PLACEHOLDER = re.compile(r"\$\{(?:config|env|app)\.[A-Za-z_][A-Za-z0-9_.]*"
                                 r"(?:\|(?:config|env|app)\.[A-Za-z_][A-Za-z0-9_.]*)*\}")


def _window_secret_config_keys(manifest: Manifest) -> set[str]:
    props = manifest.effective_config_schema.get("properties") or {}
    return {key for key, spec in props.items()
            if isinstance(spec, dict) and spec.get("x-secret")}


def _expand_window_node(node: Any, config: dict[str, Any], app_id: str,
                        secret_keys: set[str]) -> Any:
    """Walk a declarative window's ``spec_data``, expanding ``${config.x}`` /
    ``${env.x}`` / ``${app.url}`` against the app's own saved config —
    same placeholder grammar ``runtime.env`` and ``mcp.template.json``
    already speak (``src.apps.containers.expand_value``).

    ``spec_data`` is served straight to the SPA and rendered client-side
    (``AppWindow.jsx``) with no auth gate of its own beyond "can this
    caller load this app's window" — nothing here re-checks who is asking.
    So any occurrence naming a key in ``secret_keys`` (an ``x-secret: true``
    config field) is left UNRESOLVED on purpose, not expanded and sent to
    the browser: that is the one thing a future edit to this function must
    never relax. Named risk #1 on the design that added this (SigNoz
    Connector's own ``query_api_key`), which is also why there is a pinning
    test for it — see ``test_window_spec_resolution.py``.
    """
    if isinstance(node, dict):
        return {k: _expand_window_node(v, config, app_id, secret_keys) for k, v in node.items()}
    if isinstance(node, list):
        return [_expand_window_node(v, config, app_id, secret_keys) for v in node]
    if isinstance(node, str):
        def _sub(match: "re.Match[str]") -> str:
            token = match.group(0)
            names = re.findall(r"(?:config|env|app)\.([A-Za-z_][A-Za-z0-9_.]*)", token)
            if any(name in secret_keys for name in names):
                log.warning("apps: window spec for %s references a secret config "
                            "key in %r — left unresolved rather than sent to the SPA",
                            app_id, token)
                return token
            value = expand_value(token, config, app_id)
            return value if value is not None else token
        return _WINDOW_PLACEHOLDER.sub(_sub, node)
    return node


class AppRuntime:
    """Owns the set of loaded Tier-1 apps for one host FastAPI process."""

    def __init__(self, host: FastAPI, journal: ActionJournal | None = None,
                 drain_timeout: float = DEFAULT_DRAIN_TIMEOUT,
                 guard_identity: bool = True) -> None:
        self.host = host
        self.journal = journal or ActionJournal()
        self.drain_timeout = drain_timeout
        # F6 Cap 1: wrap every app mount with IdentityGuard. Off only for pure
        # runtime unit tests that hit app subroutes without a real JWT.
        self.guard_identity = guard_identity
        self._apps: dict[str, LoadedApp] = {}
        self._lock = asyncio.Lock()
        self._loading: LoadedApp | None = None  # set during activate() for _mount
        # `_loading` is a SINGLETON: ctx.routes.register, called from inside
        # plugin.activate(), mounts onto "the app currently loading". Since
        # 2026-09-28 a boot reconcile installs several apps concurrently
        # (src/apps/reconciler.py's pool), and two Tier-1 activate() calls that
        # both await would otherwise interleave and cross-wire one app's routes
        # onto the other. This serializes the `_loading` → activate() →
        # mount/cleanup window, and ONLY that window: _load_container passes
        # `loaded` to _attach_mount explicitly and deliberately does NOT take
        # this lock, which is what lets the slow podman starts overlap.
        self._activate_lock = asyncio.Lock()
        # contributes.repos clones into the ONE shared repos/ tree, so two
        # concurrently-installing apps declaring the same repo could race the
        # clone. Clones are rare and fast after the first, so one global lock
        # costs nothing worth measuring.
        self._repos_lock = asyncio.Lock()
        # F4 effect backends the capability facades route through.
        self.commands = CommandInstaller()
        self.services = ServiceSupervisor()
        self.containers = ContainerSupervisor()
        self.watchdog = WatchdogSupervisor()
        self.secret_store = SecretStore()
        self.skills = SkillsRegistry()
        self.agents_md = AgentsMdRegistry()
        self.knowledge = KnowledgeRegistry()
        self.tasks = TasksRegistry()
        self.agents = AgentsRegistry()
        self.repos = ReposRegistry()
        self._db_tables: Any = None  # lazy — only apps granted db:own-tables need it

    @property
    def db_tables(self) -> Any:
        """Lazily built so a pure-unit runtime never imports the PG engine layer."""
        if self._db_tables is None:
            from src.apps.db_tables import DbTables
            self._db_tables = DbTables()
        return self._db_tables

    def _apply_migrations(self, manifest: Manifest, package_dir: str) -> None:
        """Apply the app's pending migrations/*.sql, if it declares a dir
        (src/apps/migrations.py). Called on every load() — install AND
        update — after plugin.activate() so a migration can ALTER a table
        the app's own bootstrap code just ensured exists.

        A migration failure RAISES — it used to be logged and swallowed,
        which let an app install/reload green and serve routes against a
        schema it never actually migrated to, with no visible signal beyond
        the ``_app_migrations`` ledger quietly stopping one version behind
        (card core-app-migration-failures-are-silently-swallowed...). The
        caller (``install``/update's ``_run_install`` etc., via
        ``jobs.mark_failed``) already turns a raised exception from
        ``load()`` into a visible failed-install status — swallowing it here
        was the only thing standing between that existing path and a loud
        failure."""
        from src.apps.migrations import apply_migrations, migrations_dir_for

        migrations_dir = migrations_dir_for(package_dir, manifest.migrations)
        if migrations_dir is None:
            return
        apply_migrations(manifest.id, migrations_dir)

    # ---- system-CLI drift healing ----------------------------------------

    def start_system_cli_healer(self, interval_s: float = DEFAULT_CLI_HEAL_INTERVAL_S) -> None:
        """Start the runtime-owned periodic re-check of every CLI installed
        via ``install_system_cli`` (git, gh, aws, gcloud, ...) — one task,
        covering every app for free, no ``watchdog:tasks`` permission needed
        since this is core runtime code, not an app driving its own facade.
        Call once, from an async context (``reconcile_on_boot``); idempotent.
        """
        if _CLI_HEALER_TASK_ID in self.watchdog.task_ids_for(_CLI_HEALER_APP_ID):
            return
        self.watchdog.register(
            _CLI_HEALER_APP_ID, _CLI_HEALER_TASK_ID, self._heal_system_clis,
            interval_s, run_immediately=False,
        )

    async def _heal_system_clis(self) -> None:
        # Whole-pass reentrancy guard: a lease flap can cancel the Task
        # running THIS coroutine mid-heal (watchdog.pause()) without
        # stopping the worker thread underneath (see CommandInstaller.heal's
        # docstring) — resume() then starts a brand new watchdog loop that
        # calls this again. heal_in_flight() reflects real worker-thread
        # state, not this coroutine's own (cancellable) control flow, so it
        # stays accurate across that cancellation. Per-CLI reentrancy is
        # still enforced independently by heal() itself; this just avoids
        # starting a whole new scan (and re-checking every other CLI's
        # health) while a previous pass's installer is still running.
        if self.commands.heal_in_flight():
            log.warning("apps: skipping system-CLI heal pass — a previous pass's "
                        "installer is still running on a worker thread (likely "
                        "abandoned by a cancelled watchdog task after a lease flap)")
            return
        for app_id, name in self.commands.missing_system_clis():
            try:
                await asyncio.to_thread(self.commands.heal, app_id, name)
            except HealInFlightError:
                # Not a failure — defense in depth, the whole-pass guard
                # above should already prevent reaching this. Must not
                # count against backoff/circuit-breaker state.
                log.warning("apps: heal for %r (%s) skipped — already in flight", name, app_id)
                continue
            except Exception as exc:  # noqa: BLE001 — one bad CLI must not stop the rest
                # Recorded, not just logged. This used to be a log line and
                # nothing else, repeated every pass — 65 times in one boot for
                # four CLIs that were never coming back — so a permanently
                # broken install was invisible to everything except someone
                # reading the container log. `doctor` reads this state.
                self.commands.record_heal_result(app_id, name, str(exc))
                log.exception("apps: failed to heal system CLI %r for %s", name, app_id)
                continue
            healthy, reason = self.commands.check_system_cli(app_id, name)
            # An installer that exits 0 is not proof either: it can succeed and
            # still leave the CLI unusable. Only the health check settles it.
            self.commands.record_heal_result(app_id, name, None if healthy else reason)
            if healthy:
                log.warning("apps: healed system CLI %r for %s (was unhealthy, reinstalled)",
                            name, app_id)
            else:
                log.warning("apps: installer for %r (%s) exited 0 but the CLI is still "
                            "unhealthy: %s", name, app_id, reason)

    # ---- MCP gateway rescan ----------------------------------------------

    def start_mcp_gateway_rescan(
            self, interval_s: float = DEFAULT_MCP_RESCAN_INTERVAL_S) -> None:
        """Start the runtime-owned periodic ``POST /reload`` against the
        installed mcp-gateway app. Same shape and rationale as
        ``start_system_cli_healer``: core runtime code, so no
        ``watchdog:tasks`` grant is involved — and mcp-gateway is a
        container-tier app with no in-process plugin, so it could not
        register a watchdog task for itself even if it wanted to.

        ``run_immediately=False``: boot already reloads via reconcile's
        coalesced trigger, so the first tick belongs one interval later.
        Idempotent; a non-positive interval disables the task entirely.
        """
        if interval_s <= 0:
            log.info("apps: mcp-gateway rescan watchdog disabled (interval=%s)", interval_s)
            return
        if _MCP_RESCAN_TASK_ID in self.watchdog.task_ids_for(_SYSTEM_APP_ID):
            return
        self.watchdog.register(
            _SYSTEM_APP_ID, _MCP_RESCAN_TASK_ID, self._rescan_mcp_gateway,
            interval_s, run_immediately=False,
        )

    async def _rescan_mcp_gateway(self) -> None:
        """One tick. Raises on failure so the supervisor's backoff and the
        ``last_ok``/``last_error`` introspection in ``GET /api/apps/-/watchdog``
        mean something — unlike the fire-and-forget call sites, a watchdog
        that silently no-ops every 5 minutes is worse than no watchdog.
        Deferred import: routes.py imports FROM this module."""
        from src.apps.routes import _reload_mcp_gateway
        await _reload_mcp_gateway(self, raise_on_failure=True)

    # ---- PID-1 orphan-zombie reaper ---------------------------------------

    def start_zombie_reaper(self, interval_s: float = DEFAULT_ZOMBIE_REAP_INTERVAL_S) -> None:
        """Start the runtime-owned periodic sweep for zombies reparented onto
        this process (this container's PID 1). Same shape and rationale as
        ``start_system_cli_healer``: core runtime code, so no
        ``watchdog:tasks`` grant is involved. Call once, from an async
        context (``reconcile_on_boot``); idempotent.
        """
        if _ZOMBIE_REAP_TASK_ID in self.watchdog.task_ids_for(_SYSTEM_APP_ID):
            return
        self.watchdog.register(
            _SYSTEM_APP_ID, _ZOMBIE_REAP_TASK_ID, self._reap_zombies,
            interval_s, run_immediately=False,
        )

    async def _reap_zombies(self) -> None:
        """One tick. Deferred import: terminal_manager is an API module, this
        is apps/runtime — keep the dependency one-directional."""
        from src.api.terminal_manager import reap_pid1_orphans
        await asyncio.to_thread(reap_pid1_orphans)

    # ---- workspace-identity drift healing ---------------------------------

    def start_workspace_host_healer(
            self, interval_s: float = DEFAULT_WORKSPACE_HOST_HEAL_INTERVAL_S) -> None:
        """Start the runtime-owned audit that recreates any Tier-2 container
        still dialling a PREVIOUS workspace container (see
        ``ContainerSupervisor.workspace_host_drift``). Same shape and
        rationale as ``start_system_cli_healer``: core runtime code, so no
        ``watchdog:tasks`` grant is involved. Call once, from an async
        context (``reconcile_on_boot``); idempotent.

        ``run_immediately=True``, unlike the other two runtime tasks — boot is
        precisely when this drift exists, because the workspace's own
        container was just recreated while its apps' containers were not (the
        engine's ``unless-stopped`` policy restarts them in place, env and
        all). The boot reconcile only re-creates containers for apps it
        actually (re)starts, so an ``auto_start: false`` app, or any app in a
        pass that timed out, is left pointing at a hostname that no longer
        resolves. Waiting a full interval to fix that is a whole interval of
        an app whose calls back into the workspace fail.
        """
        if interval_s <= 0:
            log.info("apps: workspace-host drift healer disabled (interval=%s)", interval_s)
            return
        if _WORKSPACE_HOST_TASK_ID in self.watchdog.task_ids_for(_SYSTEM_APP_ID):
            return
        self.watchdog.register(
            _SYSTEM_APP_ID, _WORKSPACE_HOST_TASK_ID, self._heal_workspace_host_drift,
            interval_s, run_immediately=True,
        )

    async def _heal_workspace_host_drift(self) -> None:
        """One tick. Off the event loop — every call inside talks to the
        container engine socket. Raises when a recreate failed so the
        supervisor's backoff and ``last_error`` mean something (same reason
        as ``_rescan_mcp_gateway``); a clean pass that found no drift is the
        normal case and logs nothing."""
        if not self.containers.available:
            return
        result = await asyncio.to_thread(self.containers.refresh_workspace_host)
        if result["refreshed"]:
            log.warning("apps: recreated %s after this workspace's container identity "
                        "changed to %r", result["refreshed"], result["host"])
        if result["errors"]:
            raise ContainerError(
                f"could not refresh {WORKSPACE_HOST_ENV} for {result['errors']}")

    # ---- introspection --------------------------------------------------

    def is_loaded(self, slug: str) -> bool:
        return slug in self._apps

    def loaded_slugs(self) -> list[str]:
        return list(self._apps)

    def get(self, slug: str) -> LoadedApp | None:
        return self._apps.get(slug)

    def contributions(self) -> dict[str, Any]:
        """Frontend contributions for ``GET /api/apps/-/contributions``.

        Declarative (windows/nav/settings) fill slots as data; the ``frontend``
        block (Decision 3b) tells the SPA plugin runtime which apps ship a
        real ESM bundle (``component``/``iframe`` mode) and what slots they
        register into. The SPA re-fetches this on a ``contributions-changed``
        event and mounts/unmounts accordingly.
        """
        windows: list[dict[str, Any]] = []
        nav: list[dict[str, Any]] = []
        settings: list[dict[str, Any]] = []
        frontend: list[dict[str, Any]] = []
        event_hooks: list[dict[str, Any]] = []
        for app in self._apps.values():
            slug = app.manifest.id
            for win in app.manifest.windows:
                resolved = self._resolve_window(app, {"app": slug, **win})
                windows.append(stamp_window(slug, app.manifest.contributes, resolved))
            for entry in app.manifest.nav:
                nav.append({"app": slug, **entry})
            for panel in app.manifest.settings_panels:
                settings.append({"app": slug, **panel})
            for hook in app.manifest.event_hooks:
                event_hooks.append({"app": slug, **hook})
            fe = app.manifest.frontend
            if fe:
                bundle = fe.get("bundle")
                # A declared bundle the package doesn't actually ship is a
                # phantom: the SPA import()s the announced URL and takes a 404
                # (+ a console error) on EVERY page load, for as long as the app
                # stays installed. There's no build step at install time — the
                # compiled bundle is committed by the app (see aw-app-diff-tool's
                # .gitignore), so a missing file means a packaging bug in that
                # app, not a transient state. Found live 2026-08-12 on App
                # Template, which shipped a release with no ui/dist at all
                # (it commits the bundle today). Announce
                # only what can be served; the rest of the contribution
                # (windows, nav, settings) is unaffected.
                if bundle and not self._bundle_exists(app, bundle):
                    log.warning(
                        "apps: %s declares frontend bundle %r but the package "
                        "has no ui/dist/%s — not announcing it",
                        slug, bundle, os.path.basename(str(bundle)))
                    bundle = None
                frontend.append({
                    "app": slug,
                    "mode": fe.get("mode", "iframe"),
                    # Content-hashed URL busts the SPA module cache on upgrade.
                    "bundle_url": (
                        f"/api/apps/{slug}/ui/{os.path.basename(str(bundle))}"
                        if bundle else None
                    ),
                    "components": fe.get("components", []),
                    "slot_extensions": fe.get("slot_extensions", []),
                    "slots": fe.get("slots", []),
                    # Trust gate inputs (Decision 3b/4): component mode is only
                    # honored for a signed app that was granted ui:code.
                    "signed": app.signed,
                    "granted_permissions": app.granted_permissions,
                })
        body = {"windows": windows, "nav": nav, "settings": settings,
                "frontend": frontend, "event_hooks": event_hooks}
        # Per-app revisions (live-UI phase 2): additive. The shell diffs these
        # to learn WHICH app changed. Set before the whole-payload revision so
        # that hash covers it (it moves whenever any app rev does anyway).
        body["app_revs"] = self._app_revs(body)
        body["revision"] = self._revision_of(body)
        return body

    def _bundle_hash(self, app: LoadedApp) -> str:
        fe = app.manifest.frontend or {}
        bundle = fe.get("bundle")
        if bundle and self._bundle_exists(app, bundle):
            return _file_sha256(os.path.join(
                app.package_dir, "ui", "dist", os.path.basename(str(bundle))))
        return ""

    def _app_revs(self, body: dict[str, Any]) -> dict[str, str]:
        """``{slug: rev}`` -- a content hash of ONE app's slice of the resolved
        payload (its windows/nav/settings/frontend/event_hooks entries) plus its
        version, grants, signed flag and announced-bundle sha256. A pure
        function of that app's own state: installing, updating or uninstalling
        another app never moves it, and entry order cannot matter.
        """
        revs: dict[str, str] = {}
        for app in self._apps.values():
            slug = app.manifest.id
            slice_ = {
                key: sorted(json.dumps(e, sort_keys=True, default=str)
                            for e in body.get(key, []) if e.get("app") == slug)
                for key in ("windows", "nav", "settings", "frontend", "event_hooks")
            }
            facts = [app.manifest.version, sorted(app.granted_permissions),
                     bool(app.signed), self._bundle_hash(app)]
            revs[slug] = hashlib.sha256(json.dumps(
                [slice_, facts], sort_keys=True, default=str).encode()).hexdigest()[:16]
        return revs

    def revision(self) -> str:
        """Content-hash revision of what :meth:`contributions` serves."""
        return self.contributions()["revision"]

    def _revision_of(self, body: dict[str, Any]) -> str:
        """Hash of the RESOLVED contribution payload plus each loaded app's
        (id, version, grants, signed) and announced-bundle sha256.

        Hashing the resolved payload (not just the manifest facts) means a
        change that alters what the SPA would render -- a config value
        expanded into a declarative window's ``spec_data``, say -- moves the
        revision too. The bundle digest covers a code-only update whose
        version did not change. Pure function of loaded state: converged
        workers agree, a lagging worker differs (the client retries on that),
        nothing is stored. List order is normalised so load order cannot
        matter.
        """
        canon: dict[str, Any] = {}
        for key, val in body.items():
            canon[key] = sorted(json.dumps(v, sort_keys=True, default=str) for v in val) \
                if isinstance(val, list) else val
        apps: list[str] = []
        for app in sorted(self._apps.values(), key=lambda a: a.manifest.id):
            bundle_hash = self._bundle_hash(app)
            apps.append(json.dumps(
                [app.manifest.id, app.manifest.version,
                 sorted(app.granted_permissions), bool(app.signed), bundle_hash]))
        digest = hashlib.sha256(json.dumps(
            [canon, apps], sort_keys=True, default=str).encode()).hexdigest()
        return digest[:16]

    @staticmethod
    def _bundle_exists(app: LoadedApp, bundle: str) -> bool:
        """Is the declared frontend bundle actually in the package?

        Resolved exactly like ``GET /api/apps/{slug}/ui/{path}`` serves it
        (basename under the package's ``ui/dist``), so "announced" and
        "servable" can't drift apart.
        """
        target = os.path.join(app.package_dir, "ui", "dist",
                              os.path.basename(str(bundle)))
        return os.path.isfile(target)

    def skills_index(self) -> list[dict[str, Any]]:
        """Index of every ``contributes.skills`` entry for ``GET /api/apps/-/skills``.

        Points at the copy :meth:`load` placed into the shared skills dir
        (:func:`src.apps.paths.skills_dir`) — an agent runtime reads
        ``skill_md_path`` directly; this index itself carries no content.
        """
        out: list[dict[str, Any]] = []
        for app in self._apps.values():
            slug = app.manifest.id
            for entry in app.manifest.skills:
                skill_id = entry.get("id")
                if not skill_id:
                    continue
                dest_path = os.path.join(paths.skills_dir(), skill_id)
                out.append({
                    "app": slug,
                    "id": skill_id,
                    "description": entry.get("description", ""),
                    "skill_md_path": os.path.join(dest_path, "SKILL.md"),
                    "registered": os.path.isdir(dest_path),
                })
        return out

    def _render_mcp_template(self, loaded: LoadedApp) -> bool:
        """Regenerate ``mcp.json`` from ``mcp.template.json`` + saved config.

        Runs on EVERY activation, which is the whole point: an app update
        replaces the package dir, and the next activation renders the
        credential back in from ``config_store`` — see
        ``src/apps/mcp_template.py`` for why a hand-edited ``mcp.json`` could
        not survive one.

        Never fatal. An app whose MCP surface fails to render is an app with
        fewer tools; refusing to load it would take its window and routes down
        too, for a file the gateway is free to ignore.
        """
        try:
            rendered = mcp_template.render(
                loaded.package_dir, loaded.config, loaded.manifest.id)
        except Exception:
            log.exception("apps: failed to render mcp.json for %s",
                          loaded.manifest.id)
            return False
        return rendered is not None

    def _render_gateway_profiles(self, loaded: LoadedApp) -> bool:
        """Regenerate ``gateway-profiles.json`` from ``contributes.mcp.profiles``.

        Runs on every activation next to ``_render_mcp_template``, and for the
        same reason: an update replaces the package dir, so the generated file
        has to be put back from the manifest that came with it — including
        being *removed* when the new version declares no profiles (see
        ``src/apps/gateway_profiles.py``).

        Never fatal, same posture as the mcp.json render: an app whose profile
        fails to land is an app whose scoped agents see fewer tools, not a
        reason to take its window and routes down.
        """
        try:
            return gateway_profiles.render(loaded.package_dir, loaded.manifest)
        except Exception:
            log.exception("apps: failed to render gateway-profiles.json for %s",
                          loaded.manifest.id)
            return False

    def _register_skills(self, loaded: LoadedApp) -> None:
        """Copy each ``contributes.skills`` entry into the shared skills index.

        No-op for an app that declares none. A bad entry (missing SKILL.md,
        path escaping the package dir) is logged and skipped rather than
        failing the whole install — same non-fatal posture as window/nav spec
        resolution.
        """
        slug = loaded.manifest.id
        for entry in loaded.manifest.skills:
            skill_id = entry.get("id")
            path = entry.get("path")
            if not skill_id or not path:
                continue
            try:
                dest_path = self.skills.register(slug, skill_id, loaded.package_dir, path)
            except SkillError:
                log.exception("apps: failed to register skill %r for %s", skill_id, slug)
                continue
            self.journal.record(slug, "skill:register", skill_id, {"dest_path": dest_path})

    def _register_agents_md(self, loaded: LoadedApp) -> None:
        """Record this app's ``contributes.agents_md`` entry in the registry.

        No-op for an app that declares none. A bad entry (missing file, path
        escaping the package dir, marker injection) is logged and skipped
        rather than failing the whole install — same non-fatal posture as
        ``_register_skills``. Does NOT touch AGENTS.md itself — the caller
        follows up with ``agent_sync.sync_agents_md()`` once every
        registration for this app has run.
        """
        slug = loaded.manifest.id
        entry = loaded.manifest.agents_md
        if not entry:
            return
        path = entry.get("path")
        if not path:
            return
        try:
            self.agents_md.register(slug, loaded.package_dir, path, entry.get("title"))
        except AgentsMdError:
            log.exception("apps: failed to register agents_md block for %s", slug)
            return
        self.journal.record(slug, "agents_md:register", slug, {"app_id": slug})

    def _register_knowledge(self, loaded: LoadedApp) -> None:
        """Mirror this app's ``contributes.knowledge`` dir into the shared KB tree.

        No-op for an app that declares none. A bad entry (missing dir, path
        escaping the package dir) is logged and skipped rather than failing
        the whole install — same non-fatal posture as ``_register_skills``.
        """
        slug = loaded.manifest.id
        knowledge = loaded.manifest.knowledge
        if not knowledge:
            return
        path = knowledge.get("path")
        if not path:
            return
        try:
            dest_path = self.knowledge.register(slug, loaded.package_dir, path)
        except KnowledgeError:
            log.exception("apps: failed to register knowledge dir for %s", slug)
            return
        self.journal.record(slug, "knowledge:register", "docs", {"dest_path": dest_path})

    def _register_tasks(self, loaded: LoadedApp) -> None:
        """Seed this app's ``contributes.tasks`` (create-if-absent, by name).

        Two directions, because activation order isn't guaranteed: this app's
        own declarations go out now (held if no provider is loaded yet), and
        if THIS app is itself the provider, sweep every app already loaded.
        See ``src/apps/tasks.py``.
        """
        slug = loaded.manifest.id
        try:
            self.tasks.register(self, slug, loaded.manifest.tasks)
            plugin = getattr(loaded, "plugin", None)
            if plugin is not None and callable(getattr(plugin, tasks_mod.PROVIDER_METHOD, None)):
                seeded = self.tasks.sweep(self)
                if seeded:
                    log.info("apps: %s is the task provider, seeded %d task(s)", slug, seeded)
        except Exception:  # noqa: BLE001 — seeding must never fail an install
            log.exception("apps: task seeding failed for %s", slug)

    async def _register_repos(self, manifest: Manifest) -> None:
        """Clone this app's ``contributes.repos`` (clone-once, by directory name).

        Off the event loop: a first clone of a real repo takes minutes and
        would otherwise freeze every request, WS and terminal in the workspace
        for its duration. Never fatal — see ``src/apps/repos.py``; the one
        place a missing checkout DOES fail loudly is a ``$AW_WORKSPACE_REPO``
        volume that has nothing to bind.
        """
        specs = manifest.repos
        if not specs:
            return
        try:
            # Serialized across concurrently-installing apps: the clone target
            # is the shared repos/ tree (see _repos_lock in __init__).
            async with self._repos_lock:
                created = await asyncio.to_thread(self.repos.register, manifest.id, specs)
        except Exception:  # noqa: BLE001 — cloning must never fail an install
            log.exception("apps: repo cloning failed for %s", manifest.id)
            return
        if created:
            log.info("apps: %s cloned %d repo(s): %s", manifest.id, len(created), created)

    def _register_agents(self, loaded: LoadedApp) -> None:
        """Seed this app's ``contributes.agents`` (create-if-absent, by slug).

        Same two directions as ``_register_tasks``, for the same reason —
        activation order isn't guaranteed. See ``src/apps/agents.py``.
        """
        slug = loaded.manifest.id
        try:
            self.agents.register(self, slug, loaded.manifest.agents, loaded.package_dir,
                                 loaded.manifest.version)
            plugin = getattr(loaded, "plugin", None)
            if plugin is not None and callable(getattr(plugin, agents_mod.PROVIDER_METHOD, None)):
                seeded = self.agents.sweep(self)
                if any(seeded.values()):
                    log.info("apps: %s is the agent provider, seeded %s", slug, seeded)
        except Exception:  # noqa: BLE001 — seeding must never fail an install
            log.exception("apps: agent seeding failed for %s", slug)

    def _resolve_window(self, app: LoadedApp, entry: dict[str, Any]) -> dict[str, Any]:
        """Inline a declarative window's spec file into ``body.spec_data``.

        The SPA's ``AppWindow`` renders a spec object; the F1 manifest only
        carries a ``body.spec`` file ref (``windows/main.json``), which was never
        served — so the window was unreachable (F6 Cap 2). Resolve it here, once
        per contributions fetch, path-scoped to the app's own package.

        Also expands ``${config.x}`` / ``${env.x}`` / ``${app.url}`` in the
        loaded spec (``_expand_window_node``) — a window with no backend of
        its own (e.g. an ``iframe`` widget's ``src``) had no way to carry a
        managed config value before this, short of a Tier-2 app running its
        own route just to redirect. ``x-secret`` config fields are skipped
        there on purpose: see that function's docstring.
        """
        body = entry.get("body") or {}
        spec_ref = body.get("spec")
        if body.get("type") != "declarative" or not spec_ref or body.get("spec_data"):
            return entry
        pkg_root = os.path.realpath(app.package_dir)
        target = os.path.realpath(os.path.join(pkg_root, spec_ref))
        if not target.startswith(pkg_root + os.sep) or not os.path.isfile(target):
            log.warning("apps: window spec %r for %s not found / out of package",
                        spec_ref, app.manifest.id)
            return entry
        try:
            with open(target, encoding="utf-8") as fh:
                spec_data = json.load(fh)
        except Exception:
            log.exception("apps: failed to load window spec %r for %s",
                          spec_ref, app.manifest.id)
            return entry
        secret_keys = _window_secret_config_keys(app.manifest)
        spec_data = _expand_window_node(spec_data, app.config, app.manifest.id, secret_keys)
        return {**entry, "body": {**body, "spec_data": spec_data}}

    # ---- load / unload --------------------------------------------------

    async def load(self, package_dir: str, granted_permissions: list[str] | None = None,
                   config: dict[str, Any] | None = None, signed: bool = False,
                   provision: bool = True) -> Manifest:
        """Validate, import, and activate an app from its package dir (hot).

        ``signed`` reflects whether the package is trusted (marketplace-signed).
        High-risk capabilities are stripped from the effective grant for an
        unsigned app (ADR Decision 4) — defence in depth on top of the same
        filter the cloud registry applies, so the runtime never hands out a
        high-risk facade to a side-loaded app even if the registry row lists it.

        ``provision`` is W3's seam (see ``src/apps/lifecycle.py``). ``True``
        (the default, and the only value at ``AW_WORKSPACE_WORKERS=1``) is the
        whole load: side effects on the shared filesystem/Postgres/podman AND
        the in-process attach. ``False`` is the attach half alone — import,
        ``activate()``, mount, OpenAPI invalidation — for a worker converging
        to a change another worker has already provisioned. Nothing reachable
        from ``provision=False`` may run pip, git or podman.

        A ``provision=False`` load is what an ``apps:changed`` broadcast
        (``RedisBroadcaster``, ``src/libs/redis_coord.py``) ultimately turns
        into on every other worker, via
        ``Reconciler.converge_in_process`` → ``Reconciler.attach``. That is
        the ONLY caller that passes ``False``; if you are adding another,
        read ``src/apps/lifecycle.py``'s "Which half am I in?" first.
        """
        manifest = load_manifest(package_dir)
        slug = manifest.id
        if slug in self._apps:
            raise ValueError(f"app {slug!r} is already loaded")
        if manifest.tier == "container":
            return await self._load_container(
                manifest, package_dir, granted_permissions, config or {}, signed,
                provision=provision)
        if manifest.tier != "inprocess":
            raise ValueError(f"runtime only loads tier=inprocess|container (got {manifest.tier!r})")

        requested = granted_permissions if granted_permissions is not None else list(manifest.permissions)
        granted, refused = filter_grants(requested, signed=signed)
        if refused:
            log.warning("apps: refused high-risk caps %s for unsigned app %s", refused, slug)
        cfg = config or {}

        # PROVISION: pip writes into the ONE venv this whole workspace shares.
        # N workers doing it concurrently is W1's CLI-healer corruption class.
        # An attaching worker is safe to skip it outright: the provisioning
        # worker installed into the same venv, which is the same interpreter
        # environment this process imports from.
        if provision:
            self._install_pip_requires(manifest)
        plugin, module_prefix = self._import_plugin(manifest, package_dir)
        ctx = AppContext(
            runtime=self, app_id=slug, version=manifest.version,
            granted_permissions=granted, config=cfg, package_dir=package_dir,
            provision=provision,
        )
        loaded = LoadedApp(
            manifest=manifest, plugin=plugin, ctx=ctx, package_dir=package_dir,
            granted_permissions=granted, config=cfg, signed=signed,
            module_prefix=module_prefix,
        )

        # _mount (called from within activate via ctx.routes.register) attaches
        # to the app currently loading — a singleton, hence the lock. See
        # _activate_lock's comment in __init__: a concurrent reconcile pass can
        # have two Tier-1 apps in here at once.
        async with self._activate_lock:
            self._loading = loaded
            try:
                await plugin.activate(ctx)
            except Exception:
                self._loading = None
                # residue-free failed load: drop any Mount recorded before the
                # failure, forget journal entries (incl. capability:denied), unimport
                if loaded.mount is not None and loaded.mount in self.host.router.routes:
                    self.host.router.routes.remove(loaded.mount)
                    self._invalidate_openapi()
                if loaded.host_mount is not None and loaded.host_mount in self.host.router.routes:
                    self.host.router.routes.remove(loaded.host_mount)
                self.journal.clear_app(slug)
                # Watchdog tasks the plugin registered BEFORE it failed. This
                # line is what makes the claim above true: without it a failed
                # activate is not residue-free at all, and because
                # WatchdogRegistry.register raises on a duplicate key, the
                # leftover entry makes every LATER attach of that app fail on
                # the stale registration instead of on whatever is actually
                # wrong — permanently, in that process.
                #
                # That wedge took the "aw" workspace's runners offline on
                # 2026-10-13: agents-platform-runners failed one activate
                # after registering 'skills-sync-delta', so every retry
                # afterwards died on the duplicate, the app never mounted its
                # routes again, and every run Agents Platform dispatched to it
                # came back `/execute 404 Not Found`. The original cause was
                # four layers down and invisible behind the duplicate.
                self.watchdog.cancel_all_for(slug)
                self._unimport(module_prefix)
                raise
            self._loading = None

        self._apps[slug] = loaded
        # PROVISION: everything from here to _invalidate_openapi writes to
        # state SHARED by every worker — the app's own package dir (mcp.json),
        # the skills/ tree, the workspace Postgres (migrations, seeded tasks
        # and agents) and repos/ (git clone). Each is idempotent on its own,
        # so N workers repeating it is waste rather than corruption — except
        # the migrations and the git clone, which are neither. One worker does
        # it; the rest converge to the result. See src/apps/lifecycle.py.
        if provision:
            if "db:own-tables" in granted:
                self._apply_migrations(manifest, package_dir)
            self._render_mcp_template(loaded)
            self._render_gateway_profiles(loaded)
            self._register_skills(loaded)
            # ...and the pull half: skills that only exist after install, which a
            # copy-at-activate push cannot see (src/apps/skill_sources.py). Runs
            # here, where the plugin is live, because `agent sync` also runs from
            # the CLI with no apps loaded and must reach the same skills/.
            await skill_sources.refresh(slug, plugin, ctx)
            self._register_agents_md(loaded)
            # AGENTS.md + its mirrors updated at install time, not next boot.
            # Only sync_agents_md() — never sync_all(): that also shells out to
            # the Codex CLI per managed MCP entry and rematerializes skills,
            # slow and out of scope for "one app's agents_md block changed".
            try:
                agent_sync.sync_agents_md()
            except Exception:
                log.exception("apps: agents_md sync failed after loading %s", slug)
            self._register_knowledge(loaded)
            self._register_tasks(loaded)
            self._register_agents(loaded)
            await self._register_repos(manifest)
        self._invalidate_openapi()
        log.info("apps: %s %s v%s (routes mounted=%s)",
                 "loaded" if provision else "attached",
                 slug, manifest.version, loaded.mount is not None)
        return manifest

    async def unload(self, slug: str, drain_timeout: float | None = None,
                     purge_secrets: bool = True, provision: bool = True) -> None:
        """Hot-unregister an app: unmount → drain → deactivate → unimport.

        Reverses every journaled side effect; leaves no residue.

        ``purge_secrets=False`` keeps the app's ``ctx.secrets`` namespace.
        An *upgrade* is implemented as unload + load, so purging
        unconditionally meant every version bump silently threw away whatever
        the app had stored there — the same shape as the config wipe fixed in
        3a37efb, one store over. Only a real uninstall purges.

        ``provision`` is the mirror image of :meth:`load`'s (W3, see
        ``src/apps/lifecycle.py``). ``False`` detaches this process only —
        unmount, drain, deactivate, unimport, drop the per-process supervisor
        registries — and reverts NOTHING shared. That distinction matters more
        on the way out than on the way in: every worker replaying the journal
        would run the app's ``uninstall.sh`` N times (one ``git`` removed for
        the whole workspace, N times over), delete the shared skill files
        under everyone's feet, and race N ``podman stop`` calls at the one
        container. The provisioning worker does that once; the rest just let
        go of their own handles.

        ``slug`` may have no :class:`LoadedApp` at all — a ``load()`` that
        raised between registering a side effect (a Tier-2 container above
        all — ``_load_container``'s sidecar registration runs BEFORE its own
        cleanup ``try``) and setting ``self._apps[slug]`` leaves exactly that
        residue with nothing to drain/deactivate. Used to raise
        ``ValueError`` and skip cleanup here, so the orphaned container
        registration outlived the process: every retry failed with
        "container already registered for 'x'" — reconciler.py's failed-load
        ``except`` already calls ``unload`` expecting it to clean this up
        (see ``_install_provisioned``). Best-effort residue cleanup instead.
        """
        loaded = self._apps.get(slug)
        if loaded is None:
            if provision:
                await asyncio.to_thread(self.containers.stop_all_for, slug)
                await asyncio.to_thread(self.services.stop_all_for, slug)
            else:
                self.containers.forget_all_for(slug)
                await asyncio.to_thread(self.services.forget_all_for, slug)
            self.commands.forget_system_clis_for(slug)
            self.journal.clear_app(slug)
            return

        timeout = self.drain_timeout if drain_timeout is None else drain_timeout

        # 1. Remove the Mount FIRST so no new request routes to the app.
        async with self._lock:
            if loaded.mount is not None and loaded.mount in self.host.router.routes:
                self.host.router.routes.remove(loaded.mount)
            if loaded.host_mount is not None and loaded.host_mount in self.host.router.routes:
                self.host.router.routes.remove(loaded.host_mount)
            self._invalidate_openapi()

        # 2. Cancel the app's watchdog tasks BEFORE draining — stop producing
        #    (poll cache, WS broadcast) while its long-lived sockets close.
        try:
            self.watchdog.cancel_all_for(slug)
        except Exception:
            log.exception("apps: cancelling watchdog tasks for %s failed", slug)

        # 3. Signal long-poll/WS handlers, then drain in-flight requests.
        for hook in loaded.ctx._drain_hooks():
            try:
                res = hook()
                if asyncio.iscoroutine(res):
                    await res
            except Exception:
                log.exception("apps: on_deactivate hook failed for %s", slug)
        if loaded.drainable is not None:
            drained = await loaded.drainable.drain(timeout)
            if not drained:
                log.warning("apps: %s did not drain within %ss (%d in flight)",
                            slug, timeout, loaded.drainable.active)

        # 4. Plugin teardown.
        try:
            await loaded.plugin.deactivate()
        except Exception:
            log.exception("apps: deactivate() failed for %s", slug)

        # 5. Replay the journal in reverse — actually REVERT each side effect
        #    (F4): remove command shims, run the app's CLI revert script, drop
        #    app-owned tables, stop registered services. One failing revert must
        #    not block the rest; the route Mount was already removed above.
        for entry in self.journal.reverse_for(slug):
            try:
                await self._revert_entry(entry, loaded, provision=provision)
            except Exception:
                log.exception("apps: revert of %s %s failed for %s",
                              entry.kind, entry.target, slug)
        # Purge the app's secret namespace (no residue even if a secret was
        # written in a prior process whose in-memory journal is gone) — but
        # not when this unload is one half of an upgrade, which would delete
        # the app's own stored secrets on every version bump.
        # Also PROVISION-only: the secret store and the skill-source record are
        # shared, so an attaching worker purging them would delete state the
        # provisioning worker is the owner of (and, on an upgrade racing a
        # convergence, state the app is about to need again).
        if purge_secrets and provision:
            try:
                self.secret_store.purge(slug)
            except Exception:
                log.exception("apps: purging secrets for %s failed", slug)
            if remote_mounts.declares_mounter(loaded.manifest):
                remote_mounts.revoke_vault_key(slug)
                remote_mounts.revoke_proxy_token(slug)
            # Same "real uninstall, not an upgrade" test: drop the app's
            # recorded skill sources so the next materialize deletes what they
            # put in skills/. An upgrade must NOT, or every version bump would
            # blank the tenant's skills between unload and reload.
            try:
                skill_sources.forget(slug)
            except Exception:
                log.exception("apps: forgetting skill sources for %s failed", slug)
            # Real uninstall only — an upgrade's unload+load nets out to a
            # refresh anyway, via the inline sync load() already does after
            # re-registering. The agents_md:register reversal above already
            # dropped the registry entry; this is what actually rewrites
            # AGENTS.md so the block is gone, not just unregistered.
            try:
                agent_sync.sync_agents_md()
            except Exception:
                log.exception("apps: agents_md sync after uninstalling %s failed", slug)

        # Unconditional, journal-independent purge of the whole knowledge
        # namespace (design §C) — NOT gated on purge_secrets like the two
        # blocks above. Unlike a credential or a user's hand-edited skill,
        # the knowledge mirror is nothing but a re-derivable copy of the
        # app's own package, so losing it across an upgrade's uninstall-half
        # costs nothing: the install() half that immediately follows
        # re-mirrors it from the new version. This is what guarantees
        # removal even when this worker's in-memory journal has no
        # knowledge:register entry to reverse (AW_WORKSPACE_WORKERS>1) —
        # the reconciler's roster sweep is the third, independent backstop.
        # PROVISION-only: the mirror lives in the one shared knowledge_base/
        # tree that every worker shares.
        if provision:
            try:
                self.knowledge.purge_app(slug)
            except Exception:
                log.exception("apps: purging knowledge namespace for %s failed", slug)

        # An uninstalled app's CLI is gone on purpose — stop the healer from
        # trying to resurrect it (system_cli:revert-hook already ran above).
        # Per-process registry, so every worker drops it, provisioning or not:
        # a follower that later wins W1's lease must not start healing a CLI
        # for an app that no longer exists.
        self.commands.forget_system_clis_for(slug)
        self.journal.clear_app(slug)
        self._unimport(loaded.module_prefix)
        del self._apps[slug]
        log.info("apps: %s %s", "unloaded" if provision else "detached", slug)

    async def _revert_entry(self, entry: Any, loaded: LoadedApp,
                            provision: bool = True) -> None:
        """Reverse a single journaled side effect (uninstall replay, F4).

        reconcile()'s upgrade path is uninstall+install for a plain version
        bump (see the db:table comment below), so this runs on EVERY routine
        app update, not just a real uninstall. ``services.stop_all_for``
        (subprocess wait), ``containers.stop_all_for`` (docker/podman API),
        and ``commands.run_revert`` (subprocess) all do blocking I/O — each
        offloaded to a thread so an app update can't freeze the whole
        workspace's single asyncio event loop (every other request/WS/
        terminal) for however long that takes. Reported live 2026-08-05.
        """
        kind = entry.kind
        if kind == "command:install":
            # Shared bin dir on PATH for the whole workspace — one removal.
            if provision:
                self.commands.remove_shim(entry.payload.get("bin_path", ""))
        elif kind == "system_cli:revert-hook":
            # The app's uninstall.sh: `apt remove git` for the whole container.
            # Running it once per worker is the uninstall-side twin of the
            # ten-concurrent-pip-installs problem.
            if provision:
                await asyncio.to_thread(self.commands.run_revert, loaded.package_dir, entry.target)
                # The CLIs this app's stamps attested are gone now: a reinstall
                # of the same version must run the installer again.
                await asyncio.to_thread(self.commands.clear_stamps, entry.app_id)
        elif kind == "db:table":
            # Deliberately NOT dropped (2026-08-04 decision — see db_tables.py's
            # module docstring): reconcile()'s upgrade path is uninstall+install
            # for a plain version bump, so dropping here wiped an app's data on
            # every routine update, not just a real uninstall. CREATE TABLE IF
            # NOT EXISTS on the next load() is already idempotent-safe against
            # existing data; schema evolution is the migrations/ mechanism's job
            # (src/apps/migrations.py), not an unload-time drop.
            pass
        elif kind == "service:register":
            # The subprocess.Popen lives in the provisioning worker alone (see
            # _register_service_autostart). Everyone else only holds a registry
            # entry, and forgetting it is the whole revert they owe.
            if provision:
                await asyncio.to_thread(self.services.stop_all_for, loaded.manifest.id)
            else:
                await asyncio.to_thread(self.services.forget_all_for, loaded.manifest.id)
        elif kind == "container:register":
            # The container is external to every worker, so exactly one
            # `podman stop` is both necessary and sufficient; the per-process
            # _containers registry (and its lazy docker client) is dropped
            # everywhere, without issuing a stop.
            if provision:
                await asyncio.to_thread(self.containers.stop_all_for, loaded.manifest.id)
            else:
                self.containers.forget_all_for(loaded.manifest.id)
        elif kind == "watchdog:register":
            # Idempotent with the explicit cancel_all_for in unload() above.
            self.watchdog.cancel_all_for(loaded.manifest.id)
        elif kind == "skill:register":
            # skills/ is one shared tree (and app containers bind-mount it
            # read-only) — deleting an entry is a provisioning act.
            if provision:
                self.skills.unregister(entry.payload.get("dest_path", ""))
        elif kind == "agents_md:register":
            # The registry lives under AW_WORKSPACE_HOME, shared across
            # workers — unregister() drops the entry; the explicit
            # agent_sync.sync_agents_md() call in unload()'s real-uninstall
            # branch below is what actually rewrites AGENTS.md. Removal is
            # registry-based (keyed on app_id), not payload-based, which is
            # why this runs the same whether or not this worker's in-memory
            # journal still has the original register() payload.
            if provision:
                self.agents_md.unregister(loaded.manifest.id)
        elif kind == "knowledge:register":
            # Same shared-tree reasoning as skill:register. This is only one
            # of three uninstall layers (design §C) — the unconditional
            # purge_app below and the reconciler's roster sweep are the
            # other two, and they are what actually guarantee removal under
            # AW_WORKSPACE_WORKERS>1, not this journal reverse.
            if provision:
                self.knowledge.unregister(entry.payload.get("dest_path", ""))
        # route:mount (already unmounted), system_cli:install (audit-only),
        # secret:write (namespace purged above), capability:denied → no-op.

    # ---- facade callback (from RoutesFacade.register) -------------------

    def _mount(self, app_id: str, subapp: FastAPI) -> None:
        """Attach an app's sub-application under ``/api/apps/<slug>`` (hot)."""
        loaded = self._loading
        if loaded is None or loaded.manifest.id != app_id:
            raise RuntimeError("routes.register() may only be called during activate()")
        if loaded.mount is not None:
            raise RuntimeError(f"app {app_id!r} already mounted a sub-app")
        self._attach_mount(loaded, subapp)

    def _attach_mount(self, loaded: LoadedApp, asgi_app: Any) -> None:
        """Mount an ASGI app (Tier-1 sub-app or Tier-2 reverse proxy) hot.

        Wraps it in the drain tracker + :class:`IdentityGuard` and journals the
        ``route:mount`` so unload removes it. Shared by the Tier-1 routes facade
        (:meth:`_mount`) and the Tier-2 container path (:meth:`_load_container`).
        """
        app_id = loaded.manifest.id
        drainable = _DrainableApp(asgi_app)
        # IdentityGuard sits OUTSIDE the drain tracker so a rejected (401/4401)
        # request is never counted as in-flight against unload's drain.
        guarded = (IdentityGuard(
                       drainable,
                       local_paths=_local_paths_for(loaded),
                       auth_required=lambda: bool(loaded.config.get("auth_required", True)),
                       app_id=app_id,
                       # Same live-lambda as auth_required above: POST
                       # /api/apps/<slug>/config reassigns loaded.config on an
                       # already-mounted app (src/apps/routes.py), so a value
                       # read once here would pin the guard to whatever
                       # auth_type was set at mount time and make the flip a
                       # silent no-op until the next restart.
                       auth_type=lambda: str(loaded.config.get("auth_type", "workspace")),
                       public_paths=_public_paths_for(loaded),
                       # Live for the same reason as auth_type: the owner's
                       # approval is a config flag, and revoking it must close
                       # the paths on save, not on the next restart.
                       public_paths_approved=lambda: loaded.config.get(
                           PUBLIC_PATHS_APPROVED_KEY) is True,
                   )
                   if self.guard_identity else drainable)
        mount = Mount(f"/api/apps/{app_id}", app=guarded)
        # Second entry point for the SAME guarded ASGI app: a per-app subdomain
        # (<app_id>.app.<anything>, e.g. proxy.app.aw.workspace.aw.tekflox.com)
        # that Caddy's *.app.<slug>.workspace wildcard already forwards here
        # unconditionally (see aw-backend's workspace_caddy_template.py — that
        # wildcard has been reserved and tunneled since the F4 split, just
        # never read on this side). Host() dispatches with the path taken
        # as-is (no /api/apps/<slug> prefix needed) — same view, same
        # IdentityGuard, same permissions, just addressed by host instead of
        # path. {_}` is a required-but-unused capture group so Host's path-
        # style compiler accepts a bare literal-with-suffix pattern; Starlette's
        # default str convertor doesn't exclude "." so it happily swallows the
        # rest of the hostname (workspace slug + domain) in one match.
        host_mount = Host(f"{app_id}.app.{{_:str}}", app=guarded)
        # Mutation happens on the event loop — the list append is atomic
        # w.r.t. request matching within THIS process; no free-threading
        # hazard.
        #
        # W3: what is NOT true is the parenthetical this comment used to
        # carry, "(single process)". At AW_WORKSPACE_WORKERS>1 there are N
        # routers, one per worker, and appending here changes exactly one of
        # them — so an app installed through whichever worker the load
        # balancer picked answered on that worker and 404'd on the other N-1,
        # permanently, until a restart. The fix is not a lock here (there is
        # no shared object to lock): every worker has to run this same append
        # for itself, which is what the `apps:changed` broadcast
        # (RedisBroadcaster, src/libs/redis_coord.py) triggers via
        # Reconciler.converge_in_process. See src/apps/lifecycle.py.
        self.host.router.routes.append(mount)
        self.host.router.routes.append(host_mount)
        loaded.mount = mount
        loaded.host_mount = host_mount
        loaded.drainable = drainable
        self.journal.record(app_id, "route:mount", f"/api/apps/{app_id}",
                            {"version": loaded.manifest.version})

    # ---- Tier-2 (container) load ---------------------------------------

    async def _load_container(self, manifest: Manifest, package_dir: str,
                              granted_permissions: list[str] | None,
                              config: dict[str, Any], signed: bool,
                              provision: bool = True) -> Manifest:
        """Load a ``tier: container`` app (Phase 6): spawn the image, reverse-proxy it.

        No Python entrypoint runs; the runtime brings up the container via the
        :class:`ContainerSupervisor` and mounts a :class:`ContainerReverseProxy`
        at ``/api/apps/<slug>`` behind the same IdentityGuard as Tier-1. Enforces
        ``containers:manage`` (high-risk → the grant filter strips it from an
        unsigned app, so Tier-2 needs a signed/marketplace app).

        W3 note on ``provision=False``: the container itself is external to
        every worker (podman owns it), so a converging worker must rebuild its
        own ``ContainerSupervisor`` registry — otherwise ``base_url()`` has
        nothing to proxy to and the app's Settings/logs surfaces raise — but
        must NOT issue a start. ``register()`` is pure bookkeeping; only
        ``start()`` talks to the socket, and that is what gets skipped.
        """
        slug = manifest.id
        requested = granted_permissions if granted_permissions is not None else list(manifest.permissions)
        granted, refused = filter_grants(requested, signed=signed)
        if refused:
            log.warning("apps: refused high-risk caps %s for unsigned app %s", refused, slug)
        # Signing/trust (F8) isn't wired up yet — nothing ever sets signed=True
        # (not the CLI, not the catalog), so this gate currently blocks every
        # tier=container app unconditionally. Disabled until F8 lands; the
        # manifest-declared permission is still required below.
        # if "containers:manage" not in granted:
        #     raise PermissionError(
        #         f"app {slug!r} tier=container requires the 'containers:manage' "
        #         f"capability (high-risk — signed/marketplace apps only)")
        if "containers:manage" not in requested:
            raise PermissionError(
                f"app {slug!r} tier=container requires the 'containers:manage' permission "
                f"declared in its manifest")
        granted = list(dict.fromkeys(granted + ["containers:manage"]))
        if not self.containers.available:
            raise ContainerError(
                f"Tier-2 unavailable: no container engine socket configured "
                f"(AW_CONTAINER_SOCKET) — cannot load {slug!r}")

        rt = manifest.runtime
        image = str(rt.get("image", ""))
        port = rt.get("port")
        resources = rt.get("resources") or {}
        run_flags = rt.get("run_flags_needed") or rt.get("run_flags") or []
        # Apply the schema's own defaults BEFORE anything reads this config.
        # What arrives here is the stored desired state, which only carries
        # keys somebody explicitly saved — so a `default` declared in
        # config_schema reached the settings UI (routes.py applies it there)
        # and reached nothing else. expand_env drops an unresolved
        # ${config.x} entirely, so a documented default silently became an
        # unset variable in the container: aw-app-crispal's WordPress got no
        # CRISPAL_SITE_URL at all and canonical-redirected every request.
        config = manifest.config_with_defaults(config)
        # Resolve ${config.x} / ${env.X} so a container app's own settings
        # actually reach it — see containers.expand_env.
        env = expand_env(rt.get("env") or {}, config, manifest.id)
        # Before volumes, not after: a $AW_WORKSPACE_REPO bind refuses to
        # mount a checkout that isn't there, and for an app that declares the
        # repo itself this is the step that puts it there. PROVISION: a git
        # clone into the shared repos/ tree.
        if provision:
            await self._register_repos(manifest)
        volumes = self._container_volumes(manifest, package_dir, granted=granted)

        ctx = AppContext(
            runtime=self, app_id=slug, version=manifest.version,
            granted_permissions=granted, config=config, package_dir=package_dir,
            provision=provision,
        )
        loaded = LoadedApp(
            manifest=manifest, plugin=_ContainerPlugin(), ctx=ctx,
            package_dir=package_dir, granted_permissions=granted, config=config,
            signed=signed, module_prefix="",
        )

        # Elevated host access, if this app asked for any. Resolved HERE, not
        # in the supervisor, because this is the only place that holds all
        # three inputs at once: the manifest's request, the app's granted
        # capabilities, and the host's own AW_HOST_POWER opt-in. A missing leg
        # raises and the load fails — deliberately louder than starting a
        # container that comes up without the device it needs, which surfaces
        # as "the app is broken" with the real cause nowhere in sight.
        #
        # runtime.host_power_optional goes through resolve_optional instead:
        # same capability-leg check, but a host that hasn't opted in DROPS
        # the grant rather than failing the load — see
        # src/apps/hostpower.py's resolve_optional docstring. The two sets
        # are disjoint (a grant name only appears in one of the two manifest
        # keys) so the union below never double-grants.
        host_power = hostpower.resolve(slug, manifest.host_power, granted)
        optional_granted = hostpower.resolve_optional(
            slug, manifest.host_power_optional, granted)
        optional_dropped = [
            name for name in manifest.host_power_optional
            if name not in optional_granted
        ]
        host_power = tuple(host_power) + tuple(optional_granted)
        # Scoped vault access for the mounter only, and only when its root
        # bind actually resolved: the key is limited to the secrets app's
        # read/request routes, never the master key. No key = the app cannot
        # fetch credentials = it cannot mount (safe direction).
        if remote_mounts.declares_mounter(manifest):
            # Proof-of-core token: independent of the root bind (the control
            # API must be gated even on an Unsupported host). Main container
            # only; sidecars and every other app get neither env nor header.
            env.update(remote_mounts.proxy_env(slug))
        if (remote_mounts.declares_mounter(manifest)
                and any(v.get("mode") == remote_mounts.MOUNTER_BIND_MODE
                        for v in volumes.values())):
            from src.apps.containers import workspace_host
            env.update(remote_mounts.vault_env(
                slug, workspace_host(), int(os.environ.get("AW_PORT", "9030"))))

        self.containers.register(
            slug, image, port, run_flags=run_flags, resources=resources, env=env,
            volumes=volumes, host_power=host_power,
            publish=rt.get("publish") or [],
            emit_app_events="notifications:send" in granted,
            version=str(manifest.version or "") or None)
        self.journal.record(slug, "container:register", image,
                            {"port": port, "run_flags": run_flags, "resources": resources,
                             "host_power": list(host_power),
                             "host_power_optional_dropped": optional_dropped})
        # Companion containers, before the app's own: aw-app-crispal's MCP
        # dials the WordPress/MySQL pair as soon as it comes up, and starting
        # them after it would make every boot's first tool call fail.
        self._register_sidecars(manifest, package_dir, config, granted)
        try:
            if config.get("auto_start", True) and provision:
                for key in self.containers.sidecar_keys(slug):
                    await asyncio.to_thread(self.containers.start, key)
                # Blocking docker/podman API call (image pull + container run) —
                # offloaded to a thread so it can't freeze the workspace's single
                # asyncio event loop (every other request/WS/terminal) for
                # however long the pull takes. Reported live 2026-08-05.
                await asyncio.to_thread(self.containers.start, slug)
            # runtime.ui_sidecar re-points this app's route (and therefore its
            # subdomain, its Apps-grid tile and any managed_app window) at a
            # sidecar. For aw-app-crispal the app container is a headless MCP
            # server and the UI is the WordPress next to it; without this the
            # window opened an MCP endpoint and rendered nothing a human wants.
            target = manifest.ui_sidecar
            proxy_key = (
                self.containers.sidecar_key(slug, target) if target else slug
            )
            proxy = ContainerReverseProxy(
                self.containers.base_url(proxy_key),
                # Only the main container holds the token; a ui_sidecar target
                # must never receive it.
                proxy_token=((lambda: remote_mounts.read_proxy_token(slug))
                             if remote_mounts.declares_mounter(manifest)
                             and proxy_key == slug else None))
            self._attach_mount(loaded, proxy)
        except Exception:
            # residue-free failed load: drop the Mount + stop the container +
            # forget journal entries for this app.
            if loaded.mount is not None and loaded.mount in self.host.router.routes:
                self.host.router.routes.remove(loaded.mount)
            if loaded.host_mount is not None and loaded.host_mount in self.host.router.routes:
                self.host.router.routes.remove(loaded.host_mount)
            if provision:
                await asyncio.to_thread(self.containers.stop_all_for, slug)
            else:
                self.containers.forget_all_for(slug)
            self.journal.clear_app(slug)
            raise

        self._apps[slug] = loaded
        # Same PROVISION block as the Tier-1 path — shared package dir, shared
        # skills/ tree, shared Postgres. See load().
        if provision:
            self._render_mcp_template(loaded)
            self._render_gateway_profiles(loaded)
            self._register_skills(loaded)
            self._register_knowledge(loaded)
            self._register_tasks(loaded)
            self._register_agents(loaded)
            # (repos were cloned before the volume resolution above)
        self._invalidate_openapi()
        log.info("apps: %s container app %s v%s (image=%s)",
                 "loaded" if provision else "attached", slug, manifest.version, image)
        return manifest

    def _register_sidecars(self, manifest: Manifest, package_dir: str,
                           config: dict[str, Any],
                           granted: list[str] | None = None) -> None:
        """Register every ``runtime.sidecars`` entry of a Tier-2 app.

        Each gets the app's own placeholder vocabulary for volumes and the
        same ``${config.x}`` expansion for env, so a sidecar's database
        password comes from the app's settings rather than being frozen into
        the manifest. Registration only — ``_load_container`` starts them.

        A sidecar that fails to register is fatal, unlike a skill or a seeded
        task: the app was declared to need it, and an aw-app-crispal whose
        MySQL never came up is a WordPress serving a database-connection
        error, not a degraded-but-useful app.
        """
        slug = manifest.id
        for spec in manifest.sidecars:
            name = str(spec.get("name") or "").strip()
            volumes = self._container_volumes(
                manifest, package_dir, declared=spec.get("volumes") or [],
                granted=granted)
            key = self.containers.register_sidecar(
                slug, name,
                image=str(spec.get("image") or ""),
                port=spec.get("port"),
                run_flags=spec.get("run_flags") or [],
                resources=spec.get("resources") or {},
                env=expand_env(spec.get("env") or {}, config, manifest.id),
                volumes=volumes,
            )
            self.journal.record(slug, "container:register", spec.get("image"),
                                {"sidecar": name, "key": key})
            log.info("apps: registered sidecar %s for %s", key, slug)

    def _container_host_bind_path(self, container_path: str) -> str:
        """Translate workspace-internal paths to the host bind-mount path.

        Tier-2 app containers are created by the host's rootless Podman socket.
        The workspace process sees installed apps under the container path
        (``/opt/aw-workspace``), but host Podman must receive the host-side bind
        source (``~/aw-workspace`` by default). Without this translation Podman
        tries to create ``/opt/aw-workspace`` on the host and fails for rootless
        users.
        """
        host_root = os.environ.get("AW_WORKSPACE_HOST_DIR", "").strip()
        container_root = os.path.realpath(
            os.environ.get("AW_WORKSPACE_CONTAINER_DIR", DEFAULT_WORKSPACE_CONTAINER_DIR)
        )
        real_path = os.path.realpath(container_path)
        if real_path == container_root:
            rel = ""
        elif real_path.startswith(container_root + os.sep):
            rel = os.path.relpath(real_path, container_root)
        else:
            return real_path
        if not host_root:
            if os.environ.get("AW_CONTAINER_SOCKET"):
                raise ContainerError(
                    "Tier-2 app volume source resolves inside "
                    f"{container_root}, but AW_WORKSPACE_HOST_DIR is not set. "
                    "The workspace is using a host container-engine socket, so "
                    "bind mounts must be translated to the host workspace path."
                )
            return real_path
        return os.path.realpath(os.path.join(host_root, rel))

    def _container_volumes(self, manifest: Manifest, package_dir: str,
                           declared: list[dict] | None = None,
                           granted: list[str] | None = None) -> dict[str, dict]:
        """Resolve package-relative ``runtime.volumes`` into Docker binds.

        ``declared`` overrides which list is resolved, so a sidecar
        (``runtime.sidecars[].volumes``) gets the identical placeholder
        vocabulary and the identical escape checks as the app's own container
        — the whole point of declaring companions in the manifest instead of
        letting an app shell out to podman itself.

        Shape:

            "runtime": {
              "volumes": [
                {"source": "back/config", "target": "/app/config", "mode": "rw"}
              ]
            }

        ``source`` normally stays inside the installed app package. The special
        source ``$AW_APPS_ROOT`` mounts the installed-apps root read-only so
        infrastructure apps can inspect sibling app packages without declaring
        arbitrary host paths. ``$AW_WORKSPACE_REPOS`` similarly mounts
        ``paths.repos_dir()`` (``/opt/aw-workspace/repos`` — where a workspace
        terminal clones repos for general dev work) read-only, so an app can
        read something already checked out there instead of needing its own
        redundant clone (Frederico, 2026-08-05: "I want to point at a folder and
        have it mapped" — kb should be able to map a repo already present in the
        workspace's own repos/ dir, not be forced through its own git clone).
        ``$AW_MCP_JSON`` mounts ONLY the workspace's root
        ``.mcp.json`` file (never a wider host path) read-write, so an app that
        is itself an MCP endpoint (today: aw-mcp-gateway) can register its own
        entry there on boot — gated behind the high-risk ``mcp:register-gateway``
        permission (ADR Decision 4 trust tiering) since it's the one volume kind
        that lets a container touch something outside its own package.

        ``$AW_APP_DATA`` mounts a per-app directory under the workspace home
        (``paths.workspace_home()/data/<app_id>``, the same durable-storage
        tree ``bin/``/``secrets/``/``skills/`` already live under — see
        ``paths.py``'s module docstring) read-write. Package-relative volumes
        look persistent but are NOT: ``uninstall`` (``fetch.remove_app_repo``)
        deletes the entire installed package directory, including anything
        mounted from inside it — found live 2026-08-03 when reinstalling
        aw-mcp-gateway silently wiped its ``back/config/gateway.json`` (the
        persisted bearer token) back to the repo's fresh default. Any app
        with real state to keep across uninstall/update (a database
        directory, generated config, tokens) should mount ``$AW_APP_DATA``
        instead. Gated behind ``fs:workspace-data`` (already the Tier-1
        equivalent — "read/write under the app's own data dir") rather than
        a new capability, since the blast radius is the same: an app's own
        namespaced slice, nothing else's.

        ``$AW_WORKSPACE_ROOT`` mounts ``paths.workspace_root()``
        (``/opt/aw-workspace``) — the whole tree, not one subtree: ``repos/``
        and ``skills/`` and ``.aw-workspace/`` (secrets, the workspace
        ``.env``, every app's data dir) at once. Deliberately the last resort
        of this vocabulary, for the one app whose job IS to BE the user's
        workspace — aw-app-code-server, whose window is a VS Code rooted at
        it. An app that needs a single subtree keeps declaring the
        placeholder that names it. Gated behind ``fs:workspace-read`` like
        the narrower reads above; mounting it ``rw`` additionally demands
        ``fs:workspace-write``, a HIGH-risk capability (signed/marketplace
        apps only), because writing here means rewriting core's own source,
        another app's data, or the secret store — categorically not the same
        request as reading, so it takes its own grant rather than riding on
        the read one.

        ``$AW_WORKSPACE_FOLDERS`` is the general form of ``$AW_WORKSPACE_REPOS``
        and the one that finally drops the repo binding: it expands to one bind
        per **mapped folder** (``src/api/folders.py``) at ``<target>/<name>``,
        so a user can point at any directory — not only a git checkout that
        happens to sit under ``repos/`` — and every app declaring the
        placeholder picks it up (Frederico 2026-08-08). Also reuses
        ``fs:workspace-data``; see ``$AW_KB_DIR`` below for the same rationale.

        ``$AW_KB_DIR`` mounts ``paths.workspace_home()/knowledge_base`` — unlike
        ``$AW_APP_DATA`` this is a shared, TOP-LEVEL, non-namespaced location
        (deliberately not ``data/<app_id>``), so the kb app's indexed markdown
        tree is directly browsable from a workspace terminal at
        ``/opt/aw-workspace/.aw-workspace/knowledge_base`` rather than buried
        inside its own private data dir. Reuses ``fs:workspace-data`` rather
        than a new capability since only the kb app is expected to declare it.

        ``$AW_WORKSPACE_SKILLS`` mounts ``paths.skills_dir()`` read-only — the
        workspace's top-level ``skills/`` tree, holding this repo's own skills
        AND every installed app's contributed ones. Read-only because a
        container has no business editing the skill corpus; ``agent sync``
        owns that tree. Added because ``load_skill`` in the kb app read a path
        no volume ever provided, so it failed for every skill (see the note at
        the placeholder's handler below).
        """
        # What the app was actually GRANTED, not merely what it declared.
        # Every other placeholder below gates on manifest.permissions, which
        # is declaration-only — fine while the caps involved are low-risk,
        # but a high-risk one has to survive filter_grants or "high-risk"
        # means nothing. Callers that cannot supply it fall back to the
        # declared set, matching the historical behaviour.
        effective = list(granted) if granted is not None else list(manifest.permissions)
        binds: dict[str, dict] = {}
        package_root = os.path.realpath(package_dir)
        entries = declared if declared is not None else (manifest.runtime.get("volumes") or [])
        for raw in entries:
            if not isinstance(raw, dict):
                raise ContainerError(
                    f"app {manifest.id!r} runtime.volumes entries must be objects")
            source = str(raw.get("source") or "").strip()
            target = str(raw.get("target") or "").strip()
            mode = str(raw.get("mode") or "rw").strip()
            if not source or not target:
                raise ContainerError(
                    f"app {manifest.id!r} runtime.volumes entries need source and target")
            if mode not in ("rw", "ro"):
                raise ContainerError(
                    f"app {manifest.id!r} volume mode must be 'rw' or 'ro'")
            if source == "$AW_APPS_ROOT":
                if mode != "ro":
                    raise ContainerError(
                        f"app {manifest.id!r} $AW_APPS_ROOT volume must be read-only")
                # mkdir on the container-local path — this process only has
                # that one mounted (see the bug note below) — THEN translate
                # for the bind-mount source the host's podman needs.
                os.makedirs(apps_root(), exist_ok=True)
                host_path = self._container_host_bind_path(apps_root())
                binds[host_path] = {"bind": target, "mode": mode}
                continue
            if source == "$AW_WORKSPACE_REPOS":
                if mode != "ro":
                    raise ContainerError(
                        f"app {manifest.id!r} $AW_WORKSPACE_REPOS volume must be read-only")
                # Read-only is not the same as ungated: this is the user's
                # entire checkout tree — every repo, including private ones and
                # whatever credentials a .env in one of them happens to hold.
                # $AW_APP_DATA, $AW_KB_DIR and $AW_WORKSPACE_FOLDERS all demand
                # a capability for far less; this one demanded nothing until
                # 2026-08-16, so an app could mount the lot while its manifest
                # said it touched no filesystem at all.
                if "fs:workspace-read" not in manifest.permissions:
                    raise ContainerError(
                        f"app {manifest.id!r} $AW_WORKSPACE_REPOS volume requires the "
                        f"'fs:workspace-read' permission declared in its manifest")
                # paths.repos_dir() — /opt/aw-workspace/repos, where a user/agent
                # working from a workspace terminal clones repos for general
                # dev work (git app's watchdog scans it too). Read-only so an
                # app with a legitimate reason to READ a repo already checked
                # out here (e.g. kb mapping it without a redundant clone of
                # its own) can, without being able to touch the user's actual
                # working checkout.
                os.makedirs(paths.repos_dir(), exist_ok=True)
                host_path = self._container_host_bind_path(paths.repos_dir())
                binds[host_path] = {"bind": target, "mode": mode}
                continue
            if source.startswith("$AW_WORKSPACE_REPO:"):
                # ONE repo out of repos/, by name, at the declared mode — the
                # counterpart of contributes.repos (src/apps/repos.py). An app
                # that declares the checkout is usually the app that has to
                # SERVE it: aw-app-crispal mounts repos/crispal as the
                # WordPress document root, and WordPress writes there (uploads,
                # cache, plugin updates), so $AW_WORKSPACE_REPOS — read-only by
                # design, and the whole tree at that — cannot express it.
                # Naming one repo keeps the blast radius to the checkout the
                # app already declared rather than every repo the user has.
                # "$AW_WORKSPACE_REPO:<name>[/sub/path]" — the optional subpath
                # is what makes this usable at all for a real checkout: the
                # WordPress document root is repos/crispal/sapatariacrispal.com/
                # public_html, and two plugin dirs are mounted from elsewhere
                # in the same tree.
                ref = source.split(":", 1)[1].strip().strip("/")
                repo_name, _, subpath = ref.partition("/")
                if "repos:contribute" not in manifest.permissions:
                    raise ContainerError(
                        f"app {manifest.id!r} $AW_WORKSPACE_REPO volume requires the "
                        f"'repos:contribute' permission declared in its manifest")
                try:
                    repo_root = repos_mod.resolve_dest(repo_name)
                except RepoError as e:
                    raise ContainerError(f"app {manifest.id!r} {source}: {e}") from e
                repo_path = os.path.realpath(os.path.join(repo_root, subpath))
                if repo_path != repo_root and not repo_path.startswith(repo_root + os.sep):
                    raise ContainerError(
                        f"app {manifest.id!r} {source}: subpath escapes repos/{repo_name}")
                # No mkdir: an empty directory bind-mounted as a document root
                # looks like a working install serving nothing. Fail loudly so
                # the missing clone is visible at install time instead.
                if not os.path.isdir(repo_path):
                    raise ContainerError(
                        f"app {manifest.id!r} {source}: {ref} is not checked "
                        f"out — declare it in contributes.repos or clone it first")
                host_path = self._container_host_bind_path(repo_path)
                binds[host_path] = {"bind": target, "mode": mode}
                continue
            if source == "$AW_MCP_JSON":
                if mode != "rw":
                    raise ContainerError(
                        f"app {manifest.id!r} $AW_MCP_JSON volume must be read-write")
                if "mcp:register-gateway" not in manifest.permissions:
                    raise ContainerError(
                        f"app {manifest.id!r} $AW_MCP_JSON volume requires the "
                        f"'mcp:register-gateway' permission declared in its manifest")
                mcp_json_path = os.path.join(
                    os.path.realpath(os.environ.get(
                        "AW_WORKSPACE_CONTAINER_DIR", DEFAULT_WORKSPACE_CONTAINER_DIR)),
                    ".mcp.json")
                if not os.path.isfile(mcp_json_path):
                    with open(mcp_json_path, "w") as f:
                        f.write('{"mcpServers": {}}\n')
                host_path = self._container_host_bind_path(mcp_json_path)
                binds[host_path] = {"bind": target, "mode": mode}
                continue
            if source == "$AW_APP_DATA" or source.startswith("$AW_APP_DATA/"):
                if mode != "rw":
                    raise ContainerError(
                        f"app {manifest.id!r} $AW_APP_DATA volume must be read-write")
                if "fs:workspace-data" not in manifest.permissions:
                    raise ContainerError(
                        f"app {manifest.id!r} $AW_APP_DATA volume requires the "
                        f"'fs:workspace-data' permission declared in its manifest")
                # A trailing subpath carves the app's data dir into per-purpose
                # slices, which an app with more than one stateful container
                # needs: aw-app-crispal's MySQL owns data/crispal/mysql and must
                # not be handed the same directory its MCP keeps a sqlite queue in.
                data_root = os.path.join(paths.workspace_home(), "data", manifest.id)
                subpath = source[len("$AW_APP_DATA"):].strip("/")
                data_dir = os.path.realpath(os.path.join(data_root, subpath))
                if data_dir != data_root and not data_dir.startswith(data_root + os.sep):
                    raise ContainerError(
                        f"app {manifest.id!r} {source}: subpath escapes the app data dir")
                os.makedirs(data_dir, exist_ok=True)
                host_path = self._container_host_bind_path(data_dir)
                binds[host_path] = {"bind": target, "mode": mode}
                continue
            if source == "$AW_KB_DIR":
                if mode != "rw":
                    raise ContainerError(
                        f"app {manifest.id!r} $AW_KB_DIR volume must be read-write")
                if "fs:workspace-data" not in manifest.permissions:
                    raise ContainerError(
                        f"app {manifest.id!r} $AW_KB_DIR volume requires the "
                        f"'fs:workspace-data' permission declared in its manifest")
                # Deliberately NOT namespaced under data/<app_id> like $AW_APP_DATA —
                # this mounts workspace_home()/knowledge_base directly, a shared,
                # top-level, workspace-visible location (Frederico 2026-08-04: wants
                # the KB's indexed markdown tree browsable at
                # /opt/aw-workspace/.aw-workspace/knowledge_base from a workspace
                # terminal, not buried inside the kb app's own private data dir).
                # Only the kb app is expected to ever declare this.
                kb_dir = os.path.join(paths.workspace_home(), "knowledge_base")
                os.makedirs(kb_dir, exist_ok=True)
                host_path = self._container_host_bind_path(kb_dir)
                binds[host_path] = {"bind": target, "mode": mode}
                continue
            if source == "$AW_WORKSPACE_SKILLS":
                if "fs:workspace-read" not in manifest.permissions:
                    raise ContainerError(
                        f"app {manifest.id!r} $AW_WORKSPACE_SKILLS volume requires the "
                        f"'fs:workspace-read' permission declared in its manifest")
                if mode != "ro":
                    raise ContainerError(
                        f"app {manifest.id!r} $AW_WORKSPACE_SKILLS volume must be read-only")
                # paths.skills_dir() — the workspace's top-level skills/ tree,
                # which is where BOTH this repo's own skills and every app's
                # contributed skills land (see the copy in _activate).
                #
                # Added 2026-08-13: the kb app's load_skill reads
                # $KB_SKILLS_DIR (default /app/skills) off its own filesystem,
                # but nothing ever mounted the workspace skills tree into a
                # container, so load_skill failed for EVERY skill — including
                # ones that were correctly installed and indexed. Agents whose
                # whole system prompt is "call load_skill and follow it" were
                # therefore running with no instructions at all, and said
                # nothing about it.
                skills = paths.skills_dir()
                os.makedirs(skills, exist_ok=True)
                host_path = self._container_host_bind_path(skills)
                binds[host_path] = {"bind": target, "mode": mode}
                continue
            if source == "$AW_WORKSPACE_ROOT":
                if "fs:workspace-read" not in manifest.permissions:
                    raise ContainerError(
                        f"app {manifest.id!r} $AW_WORKSPACE_ROOT volume requires the "
                        f"'fs:workspace-read' permission declared in its manifest")
                if mode == "rw" and "fs:workspace-write" not in effective:
                    raise ContainerError(
                        f"app {manifest.id!r} read-write $AW_WORKSPACE_ROOT volume requires "
                        f"the 'fs:workspace-write' permission declared in its manifest")
                if mode not in ("ro", "rw"):
                    raise ContainerError(
                        f"app {manifest.id!r} $AW_WORKSPACE_ROOT volume mode must be "
                        f"'ro' or 'rw'")
                # The widest bind this vocabulary grants: the whole workspace
                # tree, repos/ AND skills/ AND .aw-workspace/ (secrets, the
                # workspace .env, every app's data dir) at once. Only ever
                # justified for an app whose entire job is to be the user's
                # workspace — aw-app-code-server, whose window is a VS Code
                # rooted at it (Frederico 2026-08-22: "make Code Server open
                # /opt/aw-workspace by default"). Anything that needs one
                # subtree should keep declaring the narrow placeholder that
                # names it; this one is not a convenience.
                #
                # ``rw`` takes a SECOND, high-risk capability rather than
                # riding on fs:workspace-read, because the two are not the
                # same request at all: read exposes the tree, write lets the
                # container rewrite core's own source, swap an app's data
                # under it, or edit the secret store. High-risk also means
                # signed/marketplace apps only (ADR Decision 4), so a
                # side-loaded app can never obtain it — deliberate, since
                # side-loading is how an unreviewed manifest gets in.
                root = paths.workspace_root()
                host_path = self._container_host_bind_path(root)
                binds[host_path] = {"bind": target, "mode": mode}
                continue
            if source == "$AW_WORKSPACE_FOLDERS":
                # The repo-binding escape hatch. Unlike every other placeholder
                # this one expands to *N* binds — one per folder the user mapped
                # (see src/api/folders.py) — landing each at <target>/<name>.
                # An app therefore declares ONE volume and transparently gains
                # every folder the user points at afterwards, with no manifest
                # change and no requirement that the folder be a git checkout
                # under repos/ (which is exactly what $AW_WORKSPACE_REPOS could
                # never express).
                #
                # Per-folder mode wins over the declared one, but is CLAMPED by
                # it: a manifest asking for "ro" can never be widened to "rw" by
                # a folder the user happened to map read-write, so the app's own
                # declaration stays the ceiling.
                if "fs:workspace-data" not in manifest.permissions:
                    raise ContainerError(
                        f"app {manifest.id!r} $AW_WORKSPACE_FOLDERS volume requires the "
                        f"'fs:workspace-data' permission declared in its manifest")
                for folder in self._mapped_folders():
                    folder_mode = "ro" if mode == "ro" else folder.get("mode", "ro")
                    src_path = folder["path"]
                    # No mkdir: a mapped folder is something that already exists
                    # (possibly only on the host — see folders.describe()'s
                    # `exists`), never something we conjure into being.
                    host_path = self._container_host_bind_path(src_path)
                    binds[host_path] = {
                        "bind": f"{target.rstrip('/')}/{folder['name']}",
                        "mode": folder_mode,
                    }
                continue
            if source in (remote_mounts.MOUNTER_SOURCE, remote_mounts.SUBSCRIBER_SOURCE):
                # Remote-folder publishing (card 43d5bf3b): the shared root
                # aw-remote-host prepared. Authorization failures raise;
                # an unsupported host expands to nothing (app shows
                # Unsupported) -- never a fallback bind. The propagation
                # suffix rides in the mode string to the engine.
                try:
                    if source == remote_mounts.MOUNTER_SOURCE:
                        resolved = remote_mounts.mounter_bind(
                            manifest.id, mode, granted, list(manifest.permissions))
                    else:
                        resolved = remote_mounts.subscriber_bind(
                            manifest.id, mode, list(manifest.permissions))
                except ValueError as e:
                    raise ContainerError(str(e)) from e
                if resolved is not None:
                    binds[resolved[0]] = {"bind": target, "mode": resolved[1]}
                continue
            if os.path.isabs(source):
                raise ContainerError(
                    f"app {manifest.id!r} volume source must be package-relative")
            if source.startswith("$"):
                # An unrecognised placeholder used to fall through to the
                # package-relative branch below, where os.path.join happily
                # produced "<package>/$AW_WHATEVER", mkdir'd it, and mounted
                # an empty directory. The container then started perfectly
                # with nothing where its data was supposed to be — the exact
                # silent-degradation shape this workspace keeps losing days
                # to. The common way to hit it is an app built against a
                # placeholder NEWER than the workspace it lands on, which is
                # precisely when a clear error matters most.
                raise ContainerError(
                    f"app {manifest.id!r} declares unknown volume source {source!r} — "
                    f"this workspace does not support that placeholder "
                    f"(it may need updating)")
            local_path = os.path.realpath(os.path.join(package_root, source))
            if not (local_path == package_root or local_path.startswith(package_root + os.sep)):
                raise ContainerError(
                    f"app {manifest.id!r} volume source escapes the package dir")
            # A package-relative source may be a single FILE, not a directory:
            # a config drop-in (php.ini, my.cnf, an apache vhost) shipped in
            # the package and mounted read-only at an exact path inside the
            # image. Blindly mkdir'ing that path replaces the file with an
            # empty directory and the container silently starts with the
            # image's default config instead.
            if os.path.isfile(local_path):
                binds[self._container_host_bind_path(local_path)] = {
                    "bind": target, "mode": mode}
                continue
            # mkdir BEFORE translating to the host bind-mount path — a
            # Tier-2 install (host podman socket, AW_WORKSPACE_HOST_DIR set)
            # runs this process inside the workspace container, which only
            # has the container-local path mounted; the translated host
            # path (e.g. /home/aw-remote-host/aw-workspace/...) isn't
            # visible here at all, so os.makedirs on it always raised
            # PermissionError/FileNotFoundError — found live installing
            # mcp-gateway on workspace "aw". The container-local mkdir
            # reaches the same directory via the bind mount either way.
            os.makedirs(local_path, exist_ok=True)
            host_path = self._container_host_bind_path(local_path)
            binds[host_path] = {"bind": target, "mode": mode}
        return binds

    # ---- mapped folders --------------------------------------------------

    @staticmethod
    def _mapped_folders() -> list[dict]:
        """The user's mapped folders (``src/api/folders.py``), or ``[]``.

        Imported lazily and defensively: ``_container_volumes`` also runs in
        unit tests and offline tooling with no DB behind it, and "no folders
        mapped" is the correct degradation there — an unreachable settings
        table must not make every Tier-2 app fail to load.
        """
        try:
            from src.api.folders import list_folders
            return list_folders()
        except Exception:  # noqa: BLE001 — no DB / not migrated yet
            log.debug("apps: mapped-folder lookup failed; treating as none", exc_info=True)
            return []

    def _declares_mapped_folders(self, manifest: Manifest) -> bool:
        return any(
            isinstance(v, dict) and str(v.get("source") or "").strip() == "$AW_WORKSPACE_FOLDERS"
            for v in (manifest.runtime.get("volumes") or [])
        )

    async def remap_folders(self) -> list[str]:
        """Recreate every container app that mounts ``$AW_WORKSPACE_FOLDERS``.

        Bind mounts are frozen at container creation, so the folder set an app
        sees is whatever existed when it last started. Called after a folder is
        mapped/unmapped so the change lands without the user having to know
        that, and restricted to apps that actually declare the placeholder —
        mapping a folder shouldn't bounce unrelated containers.

        Returns the slugs that were recreated (best-effort per app: one app
        failing to come back is logged, not propagated, so the rest still get
        the new mapping).
        """
        remapped: list[str] = []
        for slug, loaded in list(self._apps.items()):
            if loaded.manifest.tier != "container":
                continue
            if not self._declares_mapped_folders(loaded.manifest):
                continue
            try:
                volumes = self._container_volumes(
                    loaded.manifest, loaded.package_dir,
                    granted=loaded.granted_permissions)
                # set_volumes + start, NOT register: the app is already
                # registered and nothing but the bind set is changing.
                self.containers.set_volumes(slug, volumes)
                await asyncio.to_thread(self.containers.start, slug)
                remapped.append(slug)
                log.info("apps: remapped folders into %s (%d binds)", slug, len(volumes))
            except Exception:  # noqa: BLE001 — one app must not block the others
                log.exception("apps: could not remap folders into %s", slug)
        return remapped

    # ---- import isolation ----------------------------------------------

    def _install_pip_requires(self, manifest: Manifest) -> None:
        """Install ``runtime.pip_requires`` into this process's environment.

        A Tier-1 app is imported into the workspace process, so its deps must
        live in the workspace's own environment — an app cannot install them
        for itself before its own module is importable. Nine installed apps
        declared this key and nothing read it, so the declaration was
        decoration: aw-app-tasks' croniter and aw-app-presentations' playwright
        were both absent in a fresh workspace while the manifest said otherwise.
        The failure is silent in the worst way — the app loads, only the feature
        that needs the dep is dead, and it reports a missing package rather than
        a missing install step.

        Idempotent via a marker keyed on the requirement list, so this costs one
        pip subprocess the first time an app's deps change and nothing after —
        important because this runs on every app load, i.e. on every boot.

        Failures are logged, not raised: pip cannot reach the index on an
        offline host, and half this workspace works fine without any given
        optional dep. The subsequent import raises on its own if the dep was
        genuinely required, which is a better error than one from here.
        """
        reqs = manifest.pip_requires
        if not reqs:
            return
        import hashlib
        import subprocess

        key = hashlib.sha256("\n".join(sorted(set(reqs))).encode()).hexdigest()[:16]
        marker_dir = os.path.join(paths.workspace_home(), "pip-requires")
        marker = os.path.join(marker_dir, f"{manifest.id}.{key}")
        if os.path.exists(marker):
            return

        log.info("apps: installing pip_requires for %s: %s", manifest.id, reqs)
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "pip", "install", "--quiet", *reqs],
                capture_output=True, text=True, timeout=600,
            )
        except Exception as exc:  # noqa: BLE001 — never block a load on this
            log.warning("apps: pip_requires install failed for %s: %s", manifest.id, exc)
            return
        if proc.returncode != 0:
            log.warning("apps: pip_requires install failed for %s (exit %s): %s",
                        manifest.id, proc.returncode, (proc.stderr or "")[-500:])
            return

        os.makedirs(marker_dir, exist_ok=True)
        # Drop stale markers for this app so a changed list doesn't accumulate.
        for old in os.listdir(marker_dir):
            if old.startswith(f"{manifest.id}.") and old != os.path.basename(marker):
                try:
                    os.remove(os.path.join(marker_dir, old))
                except OSError as exc:
                    log.debug("apps: stale pip_requires marker cleanup failed for %s: %s",
                              old, exc)
        with open(marker, "w") as fh:
            fh.write("\n".join(sorted(set(reqs))))
        log.info("apps: pip_requires satisfied for %s", manifest.id)

    def _import_plugin(self, manifest: Manifest, package_dir: str) -> tuple[Plugin, str]:
        """Load the entrypoint under a synthetic ``aw_apps.<slug>`` namespace.

        The per-app namespace package is rooted at ``package_dir`` (its
        ``__path__``), so a **flat** entrypoint (``plugin:AppPlugin``) and a
        **packaged** one (``git_app.plugin:GitAppPlugin`` with intra-package
        relative imports like ``from . import installer``) both resolve — and
        neither pollutes the global module namespace (everything lives under
        ``aw_apps.<slug>.*``, dropped wholesale on unload). No two apps collide
        even if both ship a ``plugin.py``.
        """
        module_path, _, class_name = manifest.entrypoint.partition(":")
        if not module_path or not class_name:
            raise RuntimeError(
                f"entrypoint {manifest.entrypoint!r} must be \"module:ClassName\"")

        module_prefix = f"aw_apps.{manifest.id}"
        # umbrella namespace package (shared, path-less) …
        if "aw_apps" not in sys.modules:
            umbrella = types.ModuleType("aw_apps")
            umbrella.__path__ = []  # namespace package
            sys.modules["aw_apps"] = umbrella
        # … and the per-app package rooted at this app's dir.
        base_pkg = types.ModuleType(module_prefix)
        base_pkg.__path__ = [package_dir]  # type: ignore[attr-defined]
        sys.modules[module_prefix] = base_pkg

        mod_name = f"{module_prefix}.{module_path}"
        try:
            module = importlib.import_module(mod_name)
        except Exception:
            self._unimport(module_prefix)
            raise

        cls = getattr(module, class_name, None)
        # Duck-typed Plugin contract: an app package can't import the host's
        # ``Plugin`` base (there is no installable host package), so we accept
        # any class exposing a callable ``activate`` rather than requiring a
        # subclass. Subclassing ``src.apps.base.Plugin`` stays a convenience.
        if cls is None or not isinstance(cls, type) or not callable(getattr(cls, "activate", None)):
            self._unimport(module_prefix)
            raise RuntimeError(
                f"entrypoint {manifest.entrypoint!r} must be a class with an "
                f"async activate(ctx) method"
            )
        return cls(), module_prefix

    def _unimport(self, module_prefix: str) -> None:
        """Best-effort unload: drop the app's modules from ``sys.modules``.

        C-extension modules can't truly unload — acceptable; a leaked module
        with no references is inert (ADR).
        """
        if not module_prefix:
            return
        for name in [n for n in sys.modules if n == module_prefix or n.startswith(module_prefix + ".")]:
            sys.modules.pop(name, None)

    def _invalidate_openapi(self) -> None:
        """Bust the host OpenAPI cache so /openapi.json reflects the change."""
        self.host.openapi_schema = None


class ManifestFileMissing(RuntimeError):
    pass
