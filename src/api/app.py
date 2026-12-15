"""aw-workspace FastAPI application factory — F2 skeleton.

Full runtime (apps/terminal/presentation/gateway/redis) is F5 — this only
proves the two F2 primitives wire together: a schema-isolated engine
(``src.api.db``) and offline EdDSA identity verification
(``src.api.identity``).
"""
from __future__ import annotations

import asyncio
import logging
import os
import re

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException as StarletteHTTPException

if TYPE_CHECKING:
    from src.apps.boot_reconcile_coord import BootReconcileCoordinator

from src.api import boot_info
from src.api.db import create_all_tables, get_session, get_workspace_schema
from src.api.components import register_component_routes
from src.api.agent_routes import register_agent_routes, sync_on_boot
from src.api.folders import register_folder_routes
from src.api.about import register_about_routes
from src.api.guest_users import register_guest_user_routes
from src.api.marketplace import (guard_protected_setting, reconcile_sources_on_boot, register_agent_access_routes,
                                 register_marketplace_ops_routes, register_marketplace_routes)
from src.api.marketplace_mcp import register_marketplace_mcp_routes
from src.api.identity import _extract_token, decode_identity_jwt, require_identity
from src.api.models import Setting
from src.api.notifications import register_notification_routes
from src.api import scoped_api_keys as scoped_keys
from src.api.observability import register_observability_routes
from src.api.skills_routes import register_skills_routes
from src.api.terminal import register_terminal_routes
from src.api.vpn import register_vpn_routes
from src.api.workspace_api_key import (
    get_or_create_workspace_api_key,
    regenerate_workspace_api_key,
)
from src.api.workspace_url import publish_workspace_api_url
from src.apps.degradations import health_report_cached
from src.apps.routes import (attach_on_boot, early_attach_on_boot,
                             reconcile_on_boot, register_apps_routes)

log = logging.getLogger(__name__)

_APP_PATH_RE = re.compile(r"^/api/apps/([^/]+)(?:/|$)")
NOT_ATTACHED_RETRY_AFTER_S = 5


async def _http_exception_handler(request: Request, exc: StarletteHTTPException):
    if exc.status_code == 404 and exc.detail == "Not Found":
        resp = await _not_attached_response(request)
        if resp is not None:
            return resp
    return await http_exception_handler(request, exc)


def _requested_app_id(request: Request) -> str | None:
    """The app a request addresses: ``/api/apps/<id>/...`` or host ``<id>.app.*``."""
    m = _APP_PATH_RE.match(request.url.path)
    if m:
        return m.group(1)
    host = (request.headers.get("host") or "").split(":")[0]
    if ".app." in host:
        return host.split(".app.", 1)[0] or None
    return None


async def _not_attached_response(request: Request) -> JSONResponse | None:
    """503 ``app_not_attached`` when the 404 is for an app that is installed in
    the shared mirror but not attached on THIS worker (boot in progress);
    ``None`` for everything else (unknown app, loaded app, non-app path), which
    keeps its normal 404. Lives on the not-found path rather than as a
    catch-all route: app mounts are appended to the router after boot, so a
    boot-time catch-all would shadow them."""
    app_id = _requested_app_id(request)
    state = request.app.state
    runtime = getattr(state, "app_runtime", None)
    reconciler = getattr(state, "app_reconciler", None)
    if not app_id or runtime is None or reconciler is None or runtime.is_loaded(app_id):
        return None
    try:
        rows = await asyncio.to_thread(reconciler.local.list)
    except Exception:  # noqa: BLE001: cannot tell: stay a plain 404
        return None
    if not any(r.get("app_id") == app_id for r in rows):
        return None
    return JSONResponse(
        status_code=503,
        content={"detail": "app_not_attached", "app_id": app_id,
                 "boot_phase": getattr(state, "boot_phase", "unknown")},
        headers={"Retry-After": str(NOT_ATTACHED_RETRY_AFTER_S)})

#: Lock D: whoever holds ``<AW_WORKSPACE_HOME>/locks/watchdog-leader.lock``
#: runs this workspace's periodic watchdog tasks. Named here because the
#: lifespan is its only wirer — ``cat`` it to see the leader's pid.
WATCHDOG_LEADER_LOCK = "watchdog-leader"


def _spa_origin_regex() -> str:
    """CORS allow-origin regex for callers that talk to this workspace.

    Three-plane split: the SPA is served at ``https://<slug>.workspace.<domain>``
    and calls this API cross-origin (same apex) at ``api.<slug>.workspace.<domain>``,
    sending the apex ``aw_id_jwt`` cookie. Restrict to this workspace's own slug
    when known; fall back to any ``<slug>.workspace`` host in dev.

    Also allows browser-extension origins (``chrome-extension://…``,
    ``moz-extension://…``, ``safari-web-extension://…``) — apps like
    aw-app-proxy's aw-sync extension are, by design, called cross-origin
    from an extension popup, not from this workspace's own SPA. CORS here
    is a browser courtesy, not the security boundary: every one of these
    routes is still behind IdentityGuard's Bearer JWT check regardless of
    what Origin sent the request, so widening this doesn't widen who can
    actually call in — only who gets a CORS grant to try (found
    2026-08-02: the aw-sync extension's POSTs were silently blocked at
    the browser's own preflight, request never left the client)."""
    slug = os.environ.get("AW_WORKSPACE", "")
    spa = rf"https://{re.escape(slug)}\.workspace\..+" if slug else r"https://[^.]+\.workspace\..+"
    extensions = r"(?:chrome|moz|safari-web)-extension://.+"
    return rf"^(?:{spa}|{extensions})$"


def _is_app_mount_host(host: str) -> bool:
    """True for a Tier-2 container app's own hostname (``<app_id>.app.<anything>``,
    e.g. ``signoz.app.aw.workspace.aw.tekflox.com``) — the same shape
    ``src/apps/runtime.py``'s ``_attach_mount`` mounts a ``Host(f"{app_id}.app.
    {{_:str}}"...)`` route for."""
    return ".app." in f"{host}."


class _ScopedCORSMiddleware(CORSMiddleware):
    """Starlette's ``CORSMiddleware``, skipped entirely for an app-mount host.

    A Tier-2 container app (e.g. SigNoz) is reverse-proxied byte-for-byte
    (``src/apps/proxy.py``) and owns its own CORS policy end-to-end — some
    set a blanket ``Access-Control-Allow-Origin: *`` on every response.
    ``CORSMiddleware.send()`` stamps ``Access-Control-Allow-Credentials:
    true`` onto ANY response that carries an ``Origin`` header, regardless
    of whether that origin actually matched ``allow_origin_regex`` (it only
    gates whether to ALSO reflect an explicit ``Access-Control-Allow-
    Origin`` — see ``send()`` in Starlette's ``cors.py``). Left unscoped,
    that turns into ``Access-Control-Allow-Origin: *`` (the app's own,
    forwarded verbatim) plus ``Access-Control-Allow-Credentials: true``
    (stamped by this middleware for an origin it was never asked to allow)
    on every credentialed request to an app's own hostname — a combination
    the Fetch/CORS spec forbids and a spec-compliant browser refuses to use
    (confirmed live against aw-app-signoz, 2026-08-30: this is what turned
    a genuinely valid login session into an unusable one). This middleware
    exists only for the SPA<->API pair (``_spa_origin_regex``); an app-mount
    host was never in scope for it, so skip straight to the wrapped app and
    leave the app's own CORS headers untouched."""

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http":
            host = Headers(scope=scope).get("host", "").split(":", 1)[0]
            if _is_app_mount_host(host):
                await self.app(scope, receive, send)
                return
        await super().__call__(scope, receive, send)


#: Scope of the config-generation floor below. Every measured read path for an
#: app's config is under this prefix: the app's own mounted routes
#: (``Mount("/api/apps/<id>")``, ``src/apps/runtime.py``), ``GET
#: /api/apps/{slug}/config``, ``leaf_tool_call``, and the Tier-1 MCP endpoints
#: the gateway dials — which is the path the ``knowledge_search`` failure that
#: opened card 3fc5bf3b actually took. A future core route OUTSIDE it that
#: reads ``ctx.config`` is covered by the broadcast but not by this floor.
_CONFIG_FLOOR_PREFIX = "/api/apps/"


class _ConfigGenerationMiddleware:
    """Re-read app config at the request boundary when another worker saved it.

    The deterministic floor under the ``apps:changed`` broadcast (design doc
    ``docs/design/app-config-cross-worker-propagation.md``). ``POST
    /api/apps/<slug>/config`` lands on one of ``AW_WORKSPACE_WORKERS``
    processes and only that one updates its ``ctx.config``; the broadcast is
    what tells the other four, and when the broadcast dies — two ways it has,
    both now fixed — they answer from the old config indefinitely. Measured
    1-in-5 correct on 2026-10-17.

    So: one ``os.stat`` of ``<workspace_home>/app-config/.generation`` per
    request under :data:`_CONFIG_FLOOR_PREFIX` (µs), and only when that mtime
    has moved since this worker last looked does it pay anything more — read
    the token, and if the token really changed, ``await
    reconciler.refresh_configs_in_process()`` BEFORE dispatching. Config only:
    never an attach, never a detach, so no mounting work can ever land inside
    a request.

    **Pure ASGI, not ``BaseHTTPMiddleware``**, deliberately: that one runs the
    downstream app in a separate task, which breaks contextvars — this
    workspace has already been bitten by a contextvar lost across an
    async-boundary wrapper (``fastapi-sync-dependency-breaks-contextvars``),
    and there is nothing here that needs a ``Request`` object.

    Costs worth knowing, both named in the design doc: the first ``/api/apps/*``
    request after a save pays the mirror read plus every changed app's
    ``on_config_reloaded`` inline, so a slow hook now shows up as one slow
    unrelated request; and the whole mechanism assumes all workers share one
    filesystem, which is true of one container and false of a future
    multi-host core.
    """

    def __init__(self, app, *, host_app: FastAPI) -> None:
        self.app = app
        # The FastAPI instance, for app.state — NOT module globals: a test
        # building two apps in one process must not share this worker state.
        self.host_app = host_app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http" and (scope.get("path") or "").startswith(
                _CONFIG_FLOOR_PREFIX):
            try:
                await self._converge_if_generation_moved()
            except Exception:  # noqa: BLE001
                # A floor that can 500 a request is worse than no floor: the
                # broadcast is still the primary path and the next request
                # retries this one.
                log.exception("apps: the config-generation check raised — serving "
                              "this request without it")
        await self.app(scope, receive, send)

    async def _converge_if_generation_moved(self) -> None:
        from src.apps import config_store

        state = self.host_app.state
        mtime = await asyncio.to_thread(config_store.generation_mtime_ns)
        if mtime is None:
            return  # no config has ever been saved here — nothing to converge to
        # `!=`, never `>`: a restore or a copy can move an mtime backwards, and
        # "different from what I last saw" is the question being asked.
        if mtime == state.config_generation_mtime_ns:
            return
        # One worker, one convergence per save: a burst of requests arriving
        # right after a save all see the moved mtime, and the lock (held across
        # the re-check AND the refresh) means the first one does the work while
        # the rest wait for it and then find nothing left to do.
        async with state.config_generation_lock:
            current = await asyncio.to_thread(config_store.read_generation)
            if current is None:
                return
            mtime, token = current
            if token == state.config_generation_token:
                # mtime moved, content did not (a restore, a re-write of the
                # same token). Record the new mtime so this costs one read, not
                # one per request from here on.
                state.config_generation_mtime_ns = mtime
                return
            reconciler = getattr(state, "app_reconciler", None)
            if reconciler is None:
                return  # deliberately WITHOUT recording: a later request converges
            # The first observation after a boot counts as "moved" on purpose,
            # even though this worker loaded its config from the same mirror
            # moments ago: a save landing between this worker's attach and its
            # first request would otherwise be the one case the floor misses.
            # It is a no-op refresh (`_refresh_config` compares normalized
            # configs — see its docstring), paid once per worker lifetime.
            await reconciler.refresh_configs_in_process()
            # Recorded only AFTER a successful refresh. A refresh that raised
            # leaves the token unrecorded on purpose, so the next request
            # retries — the alternative is this worker quietly serving the
            # pre-save config forever, which is the bug class this exists for.
            state.config_generation_mtime_ns = mtime
            state.config_generation_token = token


def _read_setting(key: str) -> dict:
    """Blocking read of one generic settings row. Never call from the event
    loop directly — see ``_write_setting``."""
    with get_session() as session:
        row = session.get(Setting, key)
        return {"key": key, "value": row.value if row else None}


def _write_setting(key: str, value: dict) -> None:
    """Blocking upsert of one generic settings row.

    Split out of the route handler so the handler can hand it to
    ``asyncio.to_thread``: ``src.api.db.get_session`` is a SYNCHRONOUS
    session over a sync psycopg driver, and each worker process has its
    own single event-loop thread — true regardless of
    ``AW_WORKSPACE_WORKERS`` (which may be >1 as of W1/W2). Called inline
    from an ``async def`` it blocks that thread for the whole DB
    round-trip, freezing every other in-flight request on the SAME worker
    — including ones touching no DB at all."""
    with get_session() as session:
        row = session.get(Setting, key)
        if row is None:
            row = Setting(key=key, value=value)
        else:
            row.value = value
        session.add(row)
        session.commit()


async def _is_boot_provisioner(
    on_follower=None,
) -> tuple[bool, BootReconcileCoordinator | None]:
    """W3/W4: does THIS worker run the side-effecting boot reconcile?

    1. **At ``AW_WORKSPACE_WORKERS<=1`` — always yes**, without consulting
       any lock at all. There is no other worker to coordinate with, so any
       coordination here could only ever subtract behaviour, and the card's
       golden rule is that a single-worker deployment behaves identically.
       Getting this wrong is not theoretical: a plain ``cooldown_acquire``
       gate made a single worker that restarted twice inside the cooldown
       window skip its own boot reconcile AND its ``agent sync`` — caught
       by ``test_skills_routes`` before this landed.

    2. **At >1, one worker per FLEET BOOT wins it — and keeps it for the
       reconcile's actual runtime, not a fixed clock.** Returns
       ``(True, coordinator)`` for the leader — the caller must call
       ``finish()`` on it once the real pass ends — or ``(False, None)`` for
       a follower. Leadership is a held ``flock``; "this boot's pass already
       finished" is a done-marker file keyed on ``boot_info.boot_id()`` (see
       that module) so a later restart always gets its own claim rather than
       inheriting one opened by the boot before it — see boot_info's own
       docstring for the ``os.getppid()`` incident that keying used to
       reproduce.

       W4 (2026-09-18, incident: workspace ``crispal`` — see
       ``boot_reconcile_coord``'s module docstring): the ORIGINAL >1 path
       used ``cooldown_acquire``, a one-shot claim with a fixed 120s TTL —
       far shorter than a real reconcile pass (450s+ measured live). A
       worker respawned by uvicorn after that window elapsed re-won the
       (already-expired) claim and ran a SECOND full pass on top of a still
       -running first one; over 2+ hours this produced up to 21 concurrent
       passes on one boot.

    **Flock-only, as of 2026-10-03** (Frederico: "for defining the leader, it
    should be flock only, it's not a fallback, it's the only logic"). This
    used to ask a Redis-backed coordinator and, when Redis was unreachable —
    "the normal case today" by ``src/libs/redis_coord.py``'s own docstring —
    degrade open to ``(True, None)``: every worker leads, concurrently. That
    was the live behaviour, not the exception. ``flock`` has no reachability
    failure mode, so there is no longer a branch in which everybody leads.

    The ``except`` below is therefore about a broken lock directory
    (read-only, full), not about coordination being unavailable — it keeps
    the "apps must come up" posture for a case that should never happen, and
    it is safe in a way the old degrade-open never was: the provisioning
    mutex one layer down (Lock A, ``src/apps/lifecycle.py``) is itself an
    ``fcntl.flock`` now, so two passes serialize instead of racing ``apt``.
    """
    if int(os.environ.get("AW_WORKSPACE_WORKERS", "1") or "1") <= 1:
        return True, None
    from src.apps.boot_reconcile_coord import BootReconcileCoordinator

    coordinator = BootReconcileCoordinator(boot_info.boot_id())
    try:
        leading = await coordinator.coordinate(on_follower)
    except Exception:
        log.exception("apps: could not coordinate the boot reconcile (the lock "
                      "directory is unusable?) — this worker will run its own")
        return True, None
    if not leading:
        return False, None
    return True, coordinator


async def _boot_reconcile_and_sync(app: FastAPI) -> None:
    """Background half of boot: converge apps to the cloud registry, then
    mirror their skills — split out of the lifespan itself so it can run
    concurrently with request-serving instead of gating it. Both steps are
    documented never to raise (best-effort by design), so this is safe as a
    bare background task. See the call site in ``lifespan`` for why this
    isn't inline anymore.

    W3: only ONE worker runs the full (side-effecting) reconcile. It is the
    single most expensive thing this workspace does — a cold pass over ~47
    apps means ~47 GitHub fetches, pip installs, migrations and podman starts,
    measured at 450s+ live — and at ``AW_WORKSPACE_WORKERS>1`` every worker
    would otherwise run its own copy of it, concurrently, over the same venv
    and the same podman socket. The rest attach to whatever is already on disk
    (fast, no network, no side effects) and converge again off the
    ``apps:changed`` that pass publishes at its end. See src/apps/lifecycle.py.

    W4: the leader's coordinator (``None`` at <=1 workers — nothing to hold)
    keeps its ``flock`` held for the ENTIRE reconcile call below, and records
    this boot's done marker only in the ``finally`` — see
    ``_is_boot_provisioner`` and ``boot_reconcile_coord`` for the incident
    this closes. No heartbeat: the held fd is the liveness proof.
    """
    async def _early_attach() -> None:
        # Follower only, and BEFORE the wait for the leader's done marker:
        # serve what is already installed and current now, instead of
        # answering 404 for every app route for the whole leader pass.
        app.state.boot_phase = "follower_early_attach"
        log.info("apps: another worker is running this boot's app reconcile — "
                 "attaching what is already installed and current before waiting")
        await early_attach_on_boot(app)
        app.state.boot_phase = "follower_waiting_for_leader"

    app.state.boot_phase = "coordinating"
    provisioner, coordinator = await _is_boot_provisioner(_early_attach)

    try:
        if provisioner:
            app.state.boot_phase = "provisioning"
            # A follower promoted to leader (the old leader died) may hold
            # early-attached apps: unload them so the provisioning pass sees
            # them as absent and starts their services, instead of skipping
            # them as present_unchanged.
            await app.state.app_reconciler.release_early_attached()
            try:
                await reconcile_on_boot(app)
            finally:
                if coordinator is not None:
                    await coordinator.finish()
        else:
            app.state.boot_phase = "follower_attaching"
            log.info("apps: the leader finished this boot's app reconcile: "
                     "converging to what it left on disk")
            await attach_on_boot(app)
            app.state.app_reconciler.finish_early_attach()
    finally:
        app.state.boot_phase = "ready"
    # AFTER reconcile: an app's activate() copies its contributes.skills
    # into skills/ (AppRuntime._register_skills), so syncing earlier would
    # mirror a skills/ tree that's about to change.
    #
    # Skipped on a non-provisioning worker for the same reason its reconcile
    # was: `agent sync` is an exact-mirror rewrite of the shared skills/ tree
    # (and of the .claude/.cursor/.gemini mirrors), so N workers rewriting it
    # concurrently — while the provisioning worker is still materializing new
    # entries into it — produces a torn tree, not a redundant one.
    if provisioner:
        await sync_on_boot()


def create_app() -> FastAPI:
    create_all_tables()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # In-process broadcast needs the running loop to schedule sends from
        # sync callers (e.g. the apps facade) — see NotificationManager.set_loop.
        app.state.notification_mgr.set_loop(asyncio.get_running_loop())
        app.state.app_install_jobs.set_loop(asyncio.get_running_loop())
        # W4: same shape as the two calls above — starts the Redis relay
        # that makes a terminal_update fired on one worker reach a
        # /ws/status client connected to another.
        app.state.status_hub.set_loop(asyncio.get_running_loop())
        # Awaited, not fire-and-forget: each start_relay() only returns once
        # its psubscribe is confirmed, so no broadcast in the gap between
        # "server starts accepting requests" and "this worker's relay is up"
        # can be silently dropped (redis_coord's relay has no replay). Never
        # raises — see each start_relay()'s own docstring.
        app.state.notification_mgr.set_revision_provider(app.state.app_runtime.revision)
        async def _ui_changed() -> None:
            app.state.notification_mgr.schedule_ui_changed()

        app.state.app_reconciler.on_ui_changed = _ui_changed
        await app.state.notification_mgr.start_relay()
        await app.state.app_install_jobs.start_relay()
        await app.state.status_hub.start_relay()
        # A freshly-installed/recreated workspace always gets a workspace API
        # key with zero manual steps — get_or_create is a no-op once one
        # already exists in the settings table. MUST run before
        # reconcile_on_boot: an app's own activate() (e.g. aw-app-whiteboard's
        # mcp/self_register.py) reads AW_WORKSPACE_API_KEY from os.environ to
        # put in its self-registered mcp.json — publishing the key AFTER apps
        # already loaded would silently ship that entry with no auth header.
        get_or_create_workspace_api_key()
        # Publish this workspace's own external API URL next to the key, so an
        # aw-workspace-cli running in a spawned agent-runner container (no
        # loopback to the server) can reach it via the public tunnel edge.
        publish_workspace_api_url()
        # Restore any private-marketplace source Postgres forgot but the
        # local mirror still remembers (see marketplace.py's module
        # docstring — incident 2026-09-02). Local-only (Postgres + one
        # file, no network) so it's cheap enough to await inline, and MUST
        # run before the app reconciler below: a private app's image pull
        # needs its source's credential (registry_credential), so restoring
        # the source first is what lets a lost-Postgres crispal-style app
        # come back on the very first boot instead of needing a second,
        # manual `marketplace install --update` once someone notices.
        # W2: at AW_WORKSPACE_WORKERS>1 every worker would otherwise run
        # this at the same instant — harmless (each row is upserted only
        # if `get_source(sid) is None`, see reconcile_sources_on_boot's own
        # per-row check) but wasteful, N redundant Postgres round-trips for
        # convergence that only needs to happen once. This is a "which worker
        # runs this boot task" decision, so like every other one in this file
        # it is now decided by flock and nothing else: one non-blocking try,
        # held for the duration of the pass, and the losers skip. A worker
        # that boots after the winner has already released re-runs it, which
        # is harmless for the same per-row reason — and strictly better than
        # the Redis `cooldown_acquire` this replaces, where an unreachable
        # Redis (the normal case) meant every worker ran it.
        from src.apps import fs_lock
        _sources_fd = fs_lock.try_acquire(
            fs_lock.lock_path("boot-marketplace-sources"))
        if _sources_fd is not None:
            try:
                reconcile_sources_on_boot()
            finally:
                fs_lock.release(_sources_fd)
        # W1: gate WatchdogSupervisor's periodic tasks (CLI healer,
        # mcp-gateway rescan, zombie reaper, any app-contributed
        # watchdog:tasks) on a leader lease — at AW_WORKSPACE_WORKERS>1
        # every worker's supervisor registers the SAME tasks below via
        # reconcile_on_boot; without this gate that's N concurrent copies,
        # and N CLI healers racing the same apt/npm install path is
        # corruption, not just waste.
        #
        # Lock D (2026-10-03): `FlockLease`, not `RedisLease("core")`. The
        # Redis lease had a third state — "unknown", for a poll that raised
        # rather than answering — and that state deliberately left
        # WatchdogSupervisor at its default leader=True so a worker would
        # never go dark. With Redis unreachable (every environment here, see
        # src/libs/redis_coord.py) that was not a fallback, it was the only
        # path: confirmed live at 45/45 samples of GET /api/apps/-/watchdog
        # reporting NO leader, meaning the periodic tasks were either
        # ungated on every worker or not running at all. A flock cannot be
        # unreachable — EAGAIN is itself the fact that another worker holds
        # it — so the state is binary and the whole degrade-open branch is
        # gone. See src/apps/fs_lock.py's FlockLease.
        #
        # At AW_WORKSPACE_WORKERS<=1 no lease is started at all: there is no
        # rival to lose to, WatchdogSupervisor is ungated by default, and
        # GET /api/apps/-/watchdog reports gate:"ungated" (routes.py's
        # no-lease branch) — the single-worker golden rule, same as
        # _is_boot_provisioner's early return.
        async def _on_watchdog_lease_acquire() -> None:
            log.warning(
                "lifespan: won the watchdog leader flock — this worker runs the periodic watchdog tasks"
            )
            app.state.app_runtime.watchdog.resume()
            # W7 one-shot, DELETE ONE RELEASE AFTER W7 (together with
            # src/api/terminal_screen_sweep.py). `/opt/aw-workspace` is a bind
            # mount, so this deploy landed on a RUNNING container whose pre-W7
            # code left GNU screen servers behind with user shells inside them
            # — and nothing in terminal_manager lists or kills them any more.
            # Under the lease so only the leader sweeps; a no-op on any
            # container built from the post-W7 Dockerfile (no `screen` binary).
            from src.api.terminal_screen_sweep import sweep_orphaned_screens
            asyncio.ensure_future(asyncio.to_thread(sweep_orphaned_screens))

        async def _on_watchdog_lease_release() -> None:
            log.warning(
                "lifespan: lost/did not win the watchdog leader flock — pausing this worker's periodic watchdog tasks"
            )
            app.state.app_runtime.watchdog.pause()

        app.state.watchdog_lease = None
        if int(os.environ.get("AW_WORKSPACE_WORKERS", "1") or "1") > 1:
            from src.apps.fs_lock import FlockLease
            watchdog_lease = FlockLease(
                WATCHDOG_LEADER_LOCK,
                on_acquire=_on_watchdog_lease_acquire,
                on_release=_on_watchdog_lease_release,
            )
            # Awaited, not backgrounded: start() contends once inline, and
            # until a loser has been told it lost it is still running every
            # periodic task (WatchdogSupervisor defaults to leader).
            await watchdog_lease.start()
            app.state.watchdog_lease = watchdog_lease
        # W3: subscribe to apps:changed BEFORE the boot reconcile starts, so
        # this worker cannot miss the broadcast the provisioning worker fires
        # at the end of its pass. redis_coord's relay is subscribe-then-listen
        # with no replay — a publish that lands before start_relay() is simply
        # not delivered, and the worker would then serve a stale app set until
        # its next restart. Never raises: with Redis unreachable it logs and
        # returns False, which at AW_WORKSPACE_WORKERS=1 costs nothing (there
        # is no other worker whose changes this would have carried).
        async def _on_apps_changed(payload: dict) -> None:
            await app.state.app_reconciler.converge_in_process()
            # After converging, so the revision announced is one this worker
            # actually serves.
            app.state.notification_mgr.schedule_ui_changed()

        await app.state.app_lifecycle.start(_on_apps_changed)
        # Subscribe this worker to service:cmd/service:reply, so a manual
        # start/restart that lands here for a service another worker actually
        # owns is forwarded to that worker instead of being a safe no-op.
        # Same best-effort posture as the relays above: never raises, and with
        # Redis unreachable every worker simply acts locally — today's
        # behaviour. See src/apps/service_relay.py.
        await app.state.service_relay.start()
        # Converge the running app set to the cloud registry, then (only
        # after) mirror contributes.skills — a fresh/recreated workspace
        # auto-reinstalls the user's apps this way (F3). Backgrounded, NOT
        # awaited here: this used to run inline before `yield`, which means
        # Starlette served ZERO requests — including /api/health — until it
        # finished. reconciler.reconcile() walks every configured app
        # SERIALLY, each GitHub fetch (src/apps/fetch.py) carrying its own
        # 60s timeout x 3 retries, so one slow/unreachable app could black
        # out the whole public edge for minutes on every redeploy (proven:
        # commit 89f7b99's redeploy stalled 4m14s this way, see bug
        # 3cf5bf3b-9510-8149-be2d-db20915f6872). The server now starts
        # accepting requests immediately; apps converge shortly after in the
        # background. reconcile_on_boot itself also bounds the reconcile
        # pass with an overall timeout, so a hung fetch can't stall
        # convergence forever either. Kept on app.state so it isn't
        # garbage-collected mid-flight (asyncio only holds a weak ref to a
        # bare fire-and-forget task).
        app.state.boot_reconcile_task = asyncio.ensure_future(_boot_reconcile_and_sync(app))
        yield
        # Cancel rather than leave it running past shutdown: reconcile_on_boot
        # walks every configured app serially, each network fetch (GitHub
        # tarball / catalog) carrying its own retries, and nothing here was
        # cancelling it on a short-lived process (e.g. a test's TestClient)
        # exiting mid-reconcile — see incident 2026-09-03 (commit e9c8745),
        # where exactly that kept a pytest process retrying real GitHub
        # fetches long after the test that started it had finished. This
        # bounds the *next* iteration of reconcile's per-app loop; a fetch
        # already in flight runs via asyncio.to_thread, whose worker thread
        # cancellation can't reach — real tests must not rely on this and
        # should stub reconcile_on_boot instead (see test_skills_routes.py).
        task = app.state.boot_reconcile_task
        if not task.done():
            task.cancel()
        # None at AW_WORKSPACE_WORKERS<=1 — no lease was ever started.
        # Best-effort regardless: stop() releasing the flock promptly is what
        # lets a surviving worker take leadership on its next poll instead of
        # waiting for this process to actually die, but a shutdown must not
        # block or crash on the teardown of a lock we may never have held.
        try:
            if app.state.watchdog_lease is not None:
                await app.state.watchdog_lease.stop()
        except Exception:
            log.exception("lifespan: watchdog_lease.stop() raised during shutdown")
        # W3: drop the apps:changed subscription + the install-job mirror's
        # client. Same best-effort posture as the lease above — a shutdown
        # must not hang on a Redis that has already gone away.
        try:
            await app.state.app_lifecycle.stop()
            await app.state.app_install_jobs.aclose()
        except Exception:
            log.exception("lifespan: app lifecycle teardown raised during shutdown")
        try:
            await app.state.service_relay.stop()
        except Exception:
            log.exception("lifespan: service relay teardown raised during shutdown")
        # W4: drop the three WS-registry Redis relays the same best-effort way.
        try:
            await app.state.notification_mgr.aclose()
        except Exception:
            log.exception("lifespan: notification relay teardown raised during shutdown")
        try:
            await app.state.status_hub.aclose()
        except Exception:
            log.exception("lifespan: status_hub relay teardown raised during shutdown")
        # W7: end every session this worker owns — otherwise its owner key,
        # meta hash and streams keep advertising a terminal nobody can serve
        # for up to _OWNER_TTL after this process is gone (see
        # TerminalManager.cleanup's own docstring). Sync and Redis-blocking,
        # so it goes through to_thread same as every other manager call from
        # async code — same best-effort posture as the teardowns above.
        try:
            await asyncio.to_thread(
                app.state.terminal_mgr.cleanup, asyncio.get_running_loop()
            )
        except Exception:
            log.exception("lifespan: terminal manager cleanup raised during shutdown")

    app = FastAPI(title="aw-workspace", version="0.1.0", lifespan=lifespan)
    app.add_exception_handler(StarletteHTTPException, _http_exception_handler)

    # This process's own OTel graph (logs + traces to whatever Observability
    # currently resolves to) — unconditional and BEFORE add_middleware:
    # set_tracer_provider is one-shot and Starlette refuses middleware once
    # the app has started serving, so this can't be deferred until an app
    # (aw-app-signoz) is actually installed. See src/api/otel.py.
    from src.api.otel import init_otel
    init_otel(app)

    # The config-generation floor (card 3fc5bf3b). Per-worker state lives on
    # app.state so two apps in one test process cannot share it; the lock is
    # created here rather than lazily because Starlette may run concurrent
    # requests through this middleware from the first one onward.
    app.state.config_generation_mtime_ns = None
    app.state.config_generation_token = None
    app.state.config_generation_lock = asyncio.Lock()
    # Added BEFORE the CORS middleware below, which makes CORS the OUTER layer
    # (add_middleware inserts at position 0 and the stack is built outermost-
    # first): a preflight OPTIONS is then answered by CORS and never reaches
    # this check at all.
    app.add_middleware(_ConfigGenerationMiddleware, host_app=app)

    # SPA→API is cross-origin (same apex) and credentialed — allow the SPA
    # origin with credentials so the apex aw_id_jwt cookie is accepted and
    # preflight (OPTIONS) succeeds. allow_credentials forbids a "*" origin,
    # hence the per-workspace regex.
    app.add_middleware(
        _ScopedCORSMiddleware,
        allow_origin_regex=_spa_origin_regex(),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/api/health")
    async def health(strict: bool = False):
        """Is this workspace up — and is anything in it silently off?

        ``status`` was a hardcoded ``"ok"`` until 2026-10-11, when a dead
        ``proxy:proxy-server`` took every browser-automation MCP family down
        for ≥27 minutes while this endpoint reported "ok" the whole time. It
        now answers ``"degraded"`` with a ``degraded[]`` list whenever a
        component configured to auto-start is not running
        (``src/apps/degradations.py`` — the same check ``doctor`` trusts, NOT
        a doctor sweep: that one shells out to system CLIs, probes podman and
        HTTP-calls every app's self-check route, which would turn every
        healthcheck poll into seconds of load).

        **A degraded workspace still answers HTTP 200, deliberately.** A 5xx
        here makes any container-orchestrator healthcheck restart core — the
        exact restart that caused the outage above — and conflates "serving
        but degraded" with "down". ``?strict=1`` opts into 503 for callers
        that genuinely want gate semantics.

        Breaking change for anyone string-matching ``status == "ok"``: a
        degraded workspace now fails that comparison. That alarm is the
        feature.
        """
        report = await asyncio.to_thread(
            health_report_cached, getattr(app.state, "app_runtime", None))
        payload = {
            "status": report["status"],
            "workspace": os.environ.get("AW_WORKSPACE", ""),
            "version": os.environ.get("AW_WORKSPACE_VERSION", ""),
            "boot_id": boot_info.boot_id(),
            "git_head": boot_info.git_head(),
            "started_at": boot_info.started_at(),
            "degraded": report["degraded"],
        }
        if report.get("health_scope"):
            payload["health_scope"] = report["health_scope"]
        if strict and report["degraded"]:
            return JSONResponse(payload, status_code=503)
        return payload

    @app.get("/api/auth/status")
    async def auth_status(request: Request, authorization: str = Header(default="")):
        """Login-gate check for the cloud SPA. Validates the apex aw_id_jwt
        cookie offline against the cloud JWKS (never 401s — the SPA reads the
        boolean and renders its login/dashboard accordingly). Minimal stub for
        Milestone 1; membership/role enforcement is a later card."""
        token = _extract_token(request, authorization)
        claims = decode_identity_jwt(token) if token else None
        return {"authenticated": bool(claims), "mode": "identity"}

    # Workspace API key (Integrations settings item): a single shared secret
    # other apps/MCPs present as an X-Api-Key header to authenticate into
    # this workspace (see src/api/workspace_api_key.py + IdentityGuard's
    # _default_verify_http). Owner-only (JWT-gated) — the key itself is
    # only ever handed out over these two identity-gated routes.
    @app.get("/api/settings/workspace-api-key")
    async def get_workspace_api_key_route(identity: dict = Depends(require_identity)):
        return {"key": await asyncio.to_thread(get_or_create_workspace_api_key)}

    @app.post("/api/settings/workspace-api-key/regenerate")
    async def regenerate_workspace_api_key_route(identity: dict = Depends(require_identity)):
        return {"key": await asyncio.to_thread(regenerate_workspace_api_key)}

    # Scoped API keys (docs/design/scoped-api-keys.md) — the second
    # credential class, next to the master key above. A *scope* is a named,
    # reusable set of app-route rules; a *key* binds to one scope, has a
    # selectable expiry and revokes instantly. Enforcement is entirely in
    # IdentityGuard (src/apps/runtime.py); these routes only manage the
    # definitions.
    #
    # All of them sit behind require_identity, which now 403s a scoped key on
    # framework routes — so a scoped key can never reach here to mint itself
    # a wider one. Only a workspace-authenticated caller (who already holds
    # full access) can define scopes or mint keys, which is why this adds no
    # privilege-escalation path.
    @app.get("/api/settings/api-scopes")
    async def list_api_scopes_route(identity: dict = Depends(require_identity)):
        return {"scopes": await asyncio.to_thread(scoped_keys.list_scopes)}

    @app.post("/api/settings/api-scopes")
    async def create_api_scope_route(payload: dict,
                                     identity: dict = Depends(require_identity)):
        try:
            scope = await asyncio.to_thread(
                scoped_keys.create_scope, payload.get("name", ""), payload.get("rules"))
        except ValueError as exc:
            # "already exists" is the one ValueError that is a conflict rather
            # than a malformed request.
            status = 409 if "already exists" in str(exc) else 400
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        return scope

    @app.put("/api/settings/api-scopes/{scope_id}")
    async def update_api_scope_route(scope_id: str, payload: dict,
                                     identity: dict = Depends(require_identity)):
        """Edit a scope in place. Required because DELETE is refused while any
        key references it (below) — without this there would be no way to
        change a live scope's rules at all. Takes effect on the very next
        request: nothing caches rules (see src/api/scoped_api_keys.py)."""
        try:
            scope = await asyncio.to_thread(
                scoped_keys.update_scope, scope_id,
                name=payload.get("name"), rules=payload.get("rules"))
        except ValueError as exc:
            status = 409 if "already exists" in str(exc) else 400
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        if scope is None:
            raise HTTPException(status_code=404, detail="no such scope")
        return scope

    @app.delete("/api/settings/api-scopes/{scope_id}")
    async def delete_api_scope_route(scope_id: str,
                                     identity: dict = Depends(require_identity)):
        result = await asyncio.to_thread(scoped_keys.delete_scope, scope_id)
        if result == "not_found":
            raise HTTPException(status_code=404, detail="no such scope")
        if result == "in_use":
            raise HTTPException(
                status_code=409,
                detail="keys still reference this scope — delete them first")
        return {"ok": True}

    @app.get("/api/settings/api-keys")
    async def list_scoped_api_keys_route(identity: dict = Depends(require_identity)):
        return {"keys": await asyncio.to_thread(scoped_keys.list_keys)}

    @app.post("/api/settings/api-keys")
    async def create_scoped_api_key_route(payload: dict,
                                          identity: dict = Depends(require_identity)):
        """Mint a key. The response is the ONLY place the full token ever
        appears — only its sha256 is stored, so a lost token is re-minted,
        never recovered. ``expires_in_seconds: null`` means never expires."""
        try:
            key = await asyncio.to_thread(
                scoped_keys.create_key, payload.get("name", ""),
                payload.get("scope_id", ""), payload.get("expires_in_seconds"))
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return key

    @app.post("/api/settings/api-keys/{key_id}/revoke")
    async def revoke_scoped_api_key_route(key_id: str,
                                          identity: dict = Depends(require_identity)):
        key = await asyncio.to_thread(scoped_keys.revoke_key, key_id)
        if key is None:
            raise HTTPException(status_code=404, detail="no such key")
        return key

    @app.delete("/api/settings/api-keys/{key_id}")
    async def delete_scoped_api_key_route(key_id: str,
                                          identity: dict = Depends(require_identity)):
        """Drop the row entirely — what the scope-delete 409 above tells you
        to do first. Revoking keeps the key listed (and its scope pinned) for
        the audit trail; deleting is how a scope is actually freed."""
        if not await asyncio.to_thread(scoped_keys.delete_key, key_id):
            raise HTTPException(status_code=404, detail="no such key")
        return {"ok": True}

    # Recovery endpoint for a sibling process (aw-workspace-cli, an agent
    # runner container) whose local .env is missing/stale: unauthenticated
    # and MUST NEVER return or log the key — it just re-runs the server's own
    # boot-time publish (get_or_create_workspace_api_key(), same call as the
    # lifespan startup above), which mints-if-absent and rewrites
    # <AW_WORKSPACE_HOME>/.env. The caller then re-reads .env from disk. This
    # keeps the trust boundary exactly what it is today — filesystem read
    # access to the 0600 .env — instead of adding a new secret-over-HTTP path.
    @app.post("/api/workspace-api-key/sync-env")
    async def sync_workspace_api_key_env():
        await asyncio.to_thread(get_or_create_workspace_api_key)
        return {"ok": True}

    # Terminal feature (strangler migration #1): PTY shells on this BYOD host.
    # Safe at AW_WORKSPACE_WORKERS>1 since W5 and, since W7, without the GNU
    # `screen` dependency: the PTY is still forked by exactly one worker (a
    # master fd cannot cross a process boundary), but its bytes travel over
    # two Redis Streams per session, so any worker can serve
    # /ws/terminal/<id>. So this is no longer the piece that pins the
    # workspace to one worker — W1 (watchdog), W2 (boot), W3 (app lifecycle),
    # W4 (WS registries) and W5/W7 (here) together cover the boot/runtime
    # state, and AW_WORKSPACE_WORKERS ships as 5 (10 as of W6, lowered for
    # typical BYOD hardware).
    # Caveat worth keeping in view: terminals degrade to a worker-owned PTY
    # wherever Redis is unreachable, which is single-worker behaviour and the
    # golden rule of the whole series — never "no Redis, no terminals". The
    # price W7 charges instead: a PTY now dies with its owning worker
    # (deploy, crash or recycle), where a screen used to survive one.
    app.state.terminal_mgr = register_terminal_routes(app)

    # Notification engine (strangler migration): POST /api/notify + WS
    # /ws/notifications, backed by this workspace's own Postgres schema. Any
    # Tier-1 app can also fire through it via AppContext.notifications
    # (src/apps/base.py), which reaches the same manager off app.state.
    register_notification_routes(app)

    # Mapped folders: point the workspace at ANY directory (no git repo
    # required) and hand it to apps by name — the repo-bound
    # $AW_WORKSPACE_REPOS placeholder's general replacement. See
    # src/api/folders.py.
    register_folder_routes(app)

    # Observability: where this workspace sends OTLP telemetry (Desligado /
    # Local auto-detected via aw-app-signoz / Custom endpoint+key). See
    # src/api/observability.py.
    register_observability_routes(app)

    # Marketplace sources: user-managed list of marketplaces the catalog is
    # merged from, including private ones (per-source credential in the
    # secret store, bound to its host). Settings → Marketplace drives this.
    # See src/api/marketplace.py.
    register_marketplace_routes(app)
    register_marketplace_ops_routes(app)
    register_agent_access_routes(app)
    register_marketplace_mcp_routes(app)

    # POST /api/agent/sync — the HTTP face of `aw-workspace-cli agent sync`,
    # so the SPA can re-run the fan-out without a terminal. See
    # src/api/agent_routes.py.
    register_agent_routes(app)

    # Settings > General > Skills: list/create/delete native skills and open
    # one in code-server. See src/api/skills_routes.py.
    register_skills_routes(app)

    # Settings > General > Users: CRUD for scoped guest logins, stored in this
    # workspace's own schema. The SPA calls this origin (apiBase.js rewrites
    # relative /api/* to api.<slug>.workspace.<apex>), which is why the
    # aw-backend copy of this feature never answered it. See
    # src/api/guest_users.py — admin CRUD only, no guest login yet.
    register_guest_user_routes(app)

    # Settings > About: read-only version + machine facts. See src/api/about.py.
    register_about_routes(app)

    # Settings NEW > General > VPNs: stored VPN config profiles (upload, edit,
    # delete, Nord import). Phase 1 stores and validates; NOTHING dials — the
    # dialer is a Tier-2 app holding the `tun` host-power grant. These routes
    # live HERE, not on aw-backend, because apiBase.js rewrites the SPA's
    # relative /api/vpn/* to this origin. See src/api/vpn.py.
    register_vpn_routes(app)

    # Decoupled-apps framework (F1): plugin runtime + /api/apps management.
    # Tier-1 apps hot-load into THIS process — no restart. Installed apps are
    # reloaded from the local registry on startup.
    register_apps_routes(app)

    # Legacy component compatibility for the cloud SPA: exposes Tier-2 app
    # containers through /api/components and /ws/logs so managed app title-bar
    # controls operate against this workspace backend.
    register_component_routes(app)

    # Generic settings KV, registered LAST: Starlette matches routes in
    # registration order, not by specificity, so a catch-all `{key}` route
    # registered earlier than a literal one (e.g. `/workspace-api-key`,
    # `/observability`) would shadow it forever — every dedicated settings
    # item above depends on being reachable, so this must come after all of
    # them. Found 2026-08-29 verified live: `/api/settings/workspace-api-key`
    # was silently returning `{"key": "workspace-api-key", "value": null}`
    # (the catch-all's own shape, looked up under the wrong storage key)
    # instead of the real key, ever since that route was added.
    @app.get("/api/settings/{key}")
    async def get_setting(key: str, identity: dict = Depends(require_identity)):
        return await asyncio.to_thread(_read_setting, key)

    @app.put("/api/settings/{key}")
    async def put_setting(key: str, value: dict, identity: dict = Depends(require_identity)):
        # The generic KV must not be a side door around the JWT-only route.
        guard_protected_setting(key, identity)
        await asyncio.to_thread(_write_setting, key, value)
        return {"key": key, "value": value, "schema": get_workspace_schema()}

    return app
