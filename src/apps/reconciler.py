"""Apps reconciler (ADR Decision 5 — the core of F3).

One mechanism drives everything: compute **desired** state (the cloud registry's
``app_installs`` rows for this workspace — source of truth) vs **actual** state
(the plugins currently loaded in this process), then converge — install the
missing, uninstall the extra. This single reconcile IS both:

* **auto-reinstall on workspace recreation** — a fresh runtime boots with an
  empty loaded-set; the registry still lists the user's apps, so reconcile
  fetches + hot-loads each one with no manual step; and
* **"Install My Apps"** — the endpoint just re-runs reconcile against the same
  registry after the user's rows have been written.

The install flow is: fetch the app repo (``fetch``) → validate its manifest (F1)
→ resolve + enforce granted permissions (F2) → **hot-load** into the runtime (F1,
no restart) → write the local mirror + cloud registry rows. Uninstall reverses
it: unload (F1 drain + Action-Journal reverse-replay) → drop the mirror/registry
rows → remove the cloned repo.

Everything effectful (fetch/remove, cloud I/O, local-mirror persistence) is
injected so the reconciler is unit-testable without a network or a live cloud —
the defaults wire the real git fetch, the ``CloudRegistry`` HTTP client, and the
workspace's ``AppInstall`` PG mirror.

**The install path is async-CONCURRENT since 2026-09-28.** A boot reconcile
runs up to ``AW_APPS_RECONCILE_CONCURRENCY`` (default 3) app installs at once
inside ONE pass — see :meth:`Reconciler._install_missing`. So anything added
below this line that touches process-global state (env vars, cwd, ``os.chdir``,
signal handlers, a shared on-disk staging path) has to be concurrency-aware, or
take one of the locks that already exist for exactly that: the per-``app_id``
locks in this module, ``AppRuntime._activate_lock`` (the Tier-1
``self._loading`` singleton) and ``AppRuntime._repos_lock`` (the shared
``repos/`` clone tree). ``_install_pip_requires`` is deliberately left as a
SYNC call on the event-loop thread — that is what serializes pip against the
one venv the whole workspace shares; do not "improve" it to ``to_thread``
without adding an explicit pip lock.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from src.apps import config_store
from src.apps import fetch as fetch_mod
from src.apps import gateway_profiles
from src.apps import knowledge as knowledge_mod
from src.apps import mcp_template
from src.apps.capabilities import filter_grants
from src.apps.manifest import load_manifest
from src.apps.registry_client import CloudRegistry
from src.apps.runtime import AppRuntime, _public_paths_for
from src.libs import skills_sync

if TYPE_CHECKING:  # pragma: no cover
    from src.apps.lifecycle import AppLifecycle

log = logging.getLogger(__name__)

# Apps the FRAMEWORK ITSELF cannot function without, in the order they must be
# installed; everything else follows behind them sorted by ``app_id``. Applied
# to ``desired_active`` in :meth:`Reconciler._reconcile_provisioned` — see the
# comment there for the full reasoning, including why this is deliberately NOT
# the place to express an ordinary app-to-app dependency.
BOOT_PRIORITY: tuple[str, ...] = ("mcp-gateway",)

# How many MISSING apps a single reconcile pass installs at once, once
# BOOT_PRIORITY has gone up serially. Read per pass (not at import) so an
# operator — or a test — can change it without a reimport.
#
# ``1`` is the rollback switch and reproduces the old fully-serial pass exactly:
# same submission order, same completion order, no pool at all. The default of
# 3 is deliberately small. The 2026-09-17 incident (see
# ``src/apps/boot_reconcile_coord.py``) took the container to 99% memory and 88%
# of its PID ceiling with ~21 concurrent FULL passes — 47 fetches + pip installs
# + podman starts each. Three concurrent app installs inside ONE pass is an
# order of magnitude below even a single duplicated pass, and the per-slot cost
# that matters is one heavy container create (kali/blender/signoz class).
_RECONCILE_CONCURRENCY_ENV = "AW_APPS_RECONCILE_CONCURRENCY"
_DEFAULT_RECONCILE_CONCURRENCY = 3
# A pooled install waiting on another app's keyed lock. Generous — a real
# install can legitimately take minutes (image pull) — but finite, because a
# manifest dependency cycle reached from two concurrent roots would otherwise
# hang the whole pass silently instead of raising the way the single-task stack
# check (:meth:`_install_dependencies`) does.
_APP_LOCK_TIMEOUT = 300.0


def _boot_order_key(item: tuple[str, Any]) -> tuple[int, str]:
    """BOOT_PRIORITY first in its declared order, everything else by app_id."""
    app_id = item[0]
    return (BOOT_PRIORITY.index(app_id) if app_id in BOOT_PRIORITY else len(BOOT_PRIORITY),
            app_id)


def _reconcile_concurrency() -> int:
    raw = os.environ.get(_RECONCILE_CONCURRENCY_ENV, "").strip()
    if not raw:
        return _DEFAULT_RECONCILE_CONCURRENCY
    try:
        return max(1, int(raw))
    except ValueError:
        log.warning("apps: %s=%r is not an integer — using %d",
                    _RECONCILE_CONCURRENCY_ENV, raw, _DEFAULT_RECONCILE_CONCURRENCY)
        return _DEFAULT_RECONCILE_CONCURRENCY


class UnresolvableAppError(ValueError):
    """An app id in desired state has neither a ``repo`` to fetch nor an
    on-disk ``package_dir`` — raised by :meth:`Reconciler._resolve_package_dir`.

    A distinct type (rather than a bare ``ValueError``) so
    :meth:`Reconciler._install_missing` can single this condition out from
    every other install failure and warn about it once per ``app_id``
    instead of re-logging a full traceback on every reconcile pass forever.
    """


@dataclass
class AppSpec:
    """Normalized desired-state for one app (from a cloud or local row)."""

    app_id: str
    version: str = ""
    repo: str | None = None
    ref: str = "HEAD"
    granted_permissions: list[str] = field(default_factory=list)
    config: dict[str, Any] = field(default_factory=dict)
    signed: bool = False
    package_dir: str | None = None  # already-on-disk source (skip fetch)
    state: str = "installed"
    # Paths the registry row currently publishes under routes:public — read
    # so an upgrade that DROPS them still republishes an empty set.
    public_paths: list[str] = field(default_factory=list)

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "AppSpec":
        app_id = row.get("app_id") or row.get("slug") or ""
        return cls(
            app_id=app_id,
            version=row.get("version", "") or "",
            repo=row.get("repo"),
            ref=row.get("ref") or "HEAD",
            granted_permissions=list(row.get("granted_permissions") or []),
            config=dict(row.get("config") or {}),
            signed=bool(row.get("signed", False)),
            package_dir=row.get("package_dir"),
            state=row.get("state", "installed") or "installed",
            public_paths=list(row.get("public_paths") or []),
        )


# --- local mirror (workspace ``AppInstall`` PG table) ------------------------


class LocalMirror:
    """The workspace's own ``AppInstall`` rows — a cache of what's loaded so the
    process can boot its apps without a cloud round-trip. The cloud registry is
    the source of truth; this mirrors it."""

    def list(self) -> list[dict[str, Any]]:
        from sqlmodel import select

        from src.api.db import get_session
        from src.api.models import AppInstall

        with get_session() as session:
            rows = list(session.exec(select(AppInstall).where(AppInstall.enabled == True)))  # noqa: E712
            return [
                {"app_id": r.slug, "version": r.version, "package_dir": r.package_dir,
                 "repo": r.repo, "ref": r.ref, "granted_permissions": r.granted_permissions,
                 "config": r.config, "signed": r.signed, "state": "installed"}
                for r in rows
            ]

    def upsert(self, spec: "AppSpec", package_dir: str) -> None:
        from src.api.db import get_session
        from src.api.models import AppInstall

        with get_session() as session:
            row = session.get(AppInstall, spec.app_id)
            if row is None:
                row = AppInstall(slug=spec.app_id, version=spec.version,
                                 package_dir=package_dir)
            row.version = spec.version
            row.package_dir = package_dir
            row.repo = spec.repo
            row.ref = spec.ref
            row.granted_permissions = spec.granted_permissions
            row.config = spec.config
            row.signed = spec.signed
            row.enabled = True
            session.add(row)
            session.commit()

    def forget(self, app_id: str) -> None:
        from src.api.db import get_session
        from src.api.models import AppInstall

        with get_session() as session:
            row = session.get(AppInstall, app_id)
            if row is not None:
                session.delete(row)
                session.commit()

    def update_config(self, app_id: str, config: dict[str, Any]) -> None:
        from src.api.db import get_session
        from src.api.models import AppInstall

        with get_session() as session:
            row = session.get(AppInstall, app_id)
            if row is not None:
                row.config = config
                session.add(row)
                session.commit()


async def _no_ui_changed() -> None:
    """Default ``Reconciler.on_ui_changed``: nothing to nudge (unit tests,
    no notification manager wired)."""


class Reconciler:
    """Converges the running app set to the cloud registry's desired state."""

    def __init__(self, runtime: AppRuntime, *, cloud: CloudRegistry | None = None,
                 local: LocalMirror | None = None,
                 fetch: Callable[..., str] = fetch_mod.fetch_app_repo,
                 remove: Callable[[str], bool] = fetch_mod.remove_app_repo,
                 lifecycle: "AppLifecycle | None" = None) -> None:
        self.runtime = runtime
        self.cloud = cloud if cloud is not None else CloudRegistry()
        self.local = local if local is not None else LocalMirror()
        self._fetch = fetch
        self._remove = remove
        # app_id -> mirror-row fingerprint at follower early attach.
        self._early_fp: dict[str, tuple] = {}
        # W3: the apps:changed publisher + the cross-worker provisioning
        # mutex. Optional so every existing unit test that builds a bare
        # Reconciler keeps working unchanged (and behaves exactly as it did
        # before — no broadcast, no shared lock, which is right for a single
        # process). Wired for real in src/apps/routes.py.
        self.lifecycle = lifecycle
        # Local ``ui_changed`` emitter, wired by the lifespan; see
        # ``_trigger_broadcast``.
        self.on_ui_changed: Callable[[], Awaitable[None]] = _no_ui_changed
        # Set by reconcile_on_boot for the boot pass only (src/apps/boot_progress.py);
        # None for every other pass, which publishes no progress.
        self.progress = None
        # Set while a reconcile() pass is running so the per-app install/
        # uninstall calls inside it COALESCE into one gateway reload at the
        # end instead of firing one HTTP rescan per app — a fresh workspace
        # reconciles ~20 apps at boot, and each /reload re-dials every
        # upstream. None = not in a pass (reload immediately).
        self._pending_gateway_reload: bool | None = None
        # Same coalescing, same shape, for the apps:changed broadcast: one
        # publish per logical change, or one per reconcile pass, never one per
        # app inside a pass. None = not in a pass (publish immediately).
        self._pending_broadcast: bool | None = None
        # Re-entrancy depth for the provisioning mutex. install() calls itself
        # for dependencies and reconcile() calls it per app, so the lock has
        # to be taken at the OUTERMOST provisioning entry only —
        # asyncio.Lock is not re-entrant and a nested acquire would deadlock
        # the whole worker on its own install.
        self._provision_depth = 0
        # One lock per app_id, guarding _install_provisioned. Needed because a
        # pass now installs several apps CONCURRENTLY and two of them can share
        # a required dependency: both would see is_loaded(dep)==False before
        # either registered it at runtime, both would install it, and the loser
        # would die on runtime.load's "already loaded" ValueError. Keyed rather
        # than global so the point of the pool — overlapping podman starts —
        # survives. Created lazily; safe because there is no await between the
        # lookup and the insert.
        self._app_locks: dict[str, asyncio.Lock] = {}
        # app_ids already warned about via UnresolvableAppError (neither a
        # repo nor an on-disk package_dir). Per-instance, not persisted —
        # a process restart re-surfaces the warning once, so a genuinely new
        # regression is never silently eaten forever. Shared by both call
        # sites that can hit this condition (_install_missing's install_one,
        # and activation_audit's I1 repair loop) via _note_unresolvable, so
        # whichever one discovers it first silences the other too.
        self._warned_unresolvable: set[str] = set()
        # Serializes the skill-mirror fan-out ONLY — deliberately a separate,
        # cheap, in-process lock rather than reusing _provisioning()'s
        # cross-worker mutex, since the whole point of running the fan-out
        # outside that lock is to not make every other worker's next install
        # wait on this one's Redis round-trip. Without this, two installs of
        # DIFFERENT apps (which _provisioning() does not serialize against
        # each other once each has released it) could each launch their own
        # asyncio.to_thread(skills_sync.sync_all) and interleave writes/
        # deletes against the same shared mirror dirs.
        self._skill_mirror_lock = asyncio.Lock()

    # ---- MCP gateway rescan triggers ---------------------------------------

    def _app_touches_mcp(self, manifest, package_dir: str | None) -> bool:
        """Would installing/removing this app change what the MCP Gateway's
        app-scan finds? Manifest signal (``contributes.mcp``) OR an
        ``mcp.json`` actually on disk in the package dir — aw-app-browser and
        aw-app-code-server ship the file with no ``contributes.mcp`` block,
        so the manifest alone under-reports.

        ``mcp.template.json`` counts too. It is checked separately rather than
        relying on the rendered ``mcp.json`` sitting next to it, because on a
        FIRST install the reconciler asks this before the app has activated —
        so the rendered file does not exist yet and the gateway would never be
        told to rescan (src/apps/mcp_template.py).

        ``contributes.mcp.profiles`` is asked for by NAME rather than left to
        ``contributes_mcp``'s truthiness, which covers it only by coincidence
        today (a profiles block makes ``contributes.mcp`` a non-empty dict).
        An app that declares profiles and nothing else ships no ``mcp.json``
        and no template, so if that coincidence ever narrows, its file would
        sit in the package dir and never be applied — the exact silent
        degradation the profile mechanism exists to remove."""
        if manifest is not None and (manifest.contributes_mcp
                                     or manifest.gateway_profiles
                                     or manifest.reload_mcp_gateway_on_save):
            return True
        if package_dir and (
            os.path.isfile(os.path.join(package_dir, "mcp.json"))
            or os.path.isfile(os.path.join(package_dir, mcp_template.TEMPLATE_NAME))
            or os.path.isfile(os.path.join(package_dir, gateway_profiles.OUTPUT_NAME))
        ):
            return True
        return False

    async def _trigger_gateway_reload(self) -> None:
        """Reload now, or mark it pending when inside a reconcile() pass.
        Deferred import: routes.py imports FROM this module, so a top-level
        import here would cycle."""
        if self._pending_gateway_reload is not None:
            self._pending_gateway_reload = True
            return
        from src.apps.routes import _reload_mcp_gateway
        await _reload_mcp_gateway(self.runtime)
        await self._notify_workspace_mcp_changed()

    async def _notify_workspace_mcp_changed(self) -> None:
        """Tell every loaded plugin that this workspace's shared MCP surface
        moved (``Plugin.on_workspace_mcp_changed``).

        Fired from inside ``_trigger_gateway_reload`` rather than from its
        three callers, so it inherits that method's coalescing for free: every
        caller already means "the surface moved", and inside a reconcile()
        pass the reload is deferred to one flush at the end — a boot over ~50
        apps therefore notifies ONCE, not fifty times.

        Every loaded plugin is told, including the app that triggered the
        change. Deliberately not special-cased: a subscriber's answer is the
        same whichever app moved, and the triggering app's own ``activate()``
        has already run by the time we get here — a second, idempotent
        notification is redundant, not wrong.

        Each plugin gets its own try/except. This is awaited on the install
        critical path, so one bad plugin must not fail an unrelated app's
        install."""
        for slug in self.runtime.loaded_slugs():
            loaded = self.runtime.get(slug)
            if loaded is None:  # unloaded from under us mid-walk
                continue
            # Duck-typed, exactly like on_config_reloaded's call site above:
            # some in-repo test plugins predate the Plugin base class, and a
            # Tier-2 app has no plugin at all.
            hook = getattr(loaded.plugin, "on_workspace_mcp_changed", None)
            if not callable(hook):
                continue
            try:
                await hook(loaded.ctx)
            except Exception:  # noqa: BLE001
                log.exception("apps: %s.on_workspace_mcp_changed failed", slug)

    def _ensure_mcp_scan_visible(self, app_id: str, package_dir: str) -> None:
        """A sideloaded app's ``package_dir`` (a dev checkout, e.g. under
        ``repos/`` — see ``POST /api/apps/install``'s ``package_dir`` branch)
        can sit anywhere on disk. The MCP Gateway's own ``scan_app_mcp_servers()``
        only ever walks ``AW_APP_SCAN_ROOTS`` (default ``fetch.apps_root()``,
        i.e. ``/opt/aw-workspace/apps``) — the ONE tree a marketplace install
        actually lands in, because ``fetch_app_repo`` always extracts straight
        into ``apps_root()/<slug>``.

        A sideloaded app whose ``package_dir`` is NOT under that root is fully
        loaded and functional (it answers its own ``/mcp`` route correctly)
        yet permanently invisible to the gateway — no amount of ``/reload`` or
        the periodic rescan watchdog helps, because the scan never looks at
        the directory the app actually lives in. Confirmed live on
        aw-windows-pilot, 2026-08-26: 21 working tools, 0 seen by the gateway,
        for as long as the app had been installed.

        A symlink at ``apps_root()/<slug>`` pointing at the real ``package_dir``
        was the first attempt here and it does NOT work: the mcp-gateway app
        is Tier-2 (its own container) and its manifest
        (``aw-mcp-gateway/aw-app.json``) bind-mounts ONLY ``$AW_APPS_ROOT`` —
        read-only, and nothing else of the host filesystem. A symlink pointing
        outside that root (e.g. into ``repos/``) is dangling from inside that
        container's mount namespace; the scan finds the link, tries to read
        through it, gets nothing, and silently moves on — confirmed live via a
        direct ``POST /reload`` that came back with ``"added": []``.

        So this COPIES the ``mcp.json`` file's bytes into
        ``apps_root()/<slug>/mcp.json`` instead — the one artifact the scan
        actually reads (``config.scan_app_mcp_servers()``), and small enough
        to refresh cheaply on every install/update. Skipped entirely (with a
        warning) when any declared server sets ``cwd_app_dir: true`` — that
        flag makes a stdio server's ``cwd`` (and therefore its relative-path
        ``command``/``args``) resolve against the REAL package_dir; a bare
        mcp.json copy would silently point it at an empty directory. That
        combination needs a real (repo=) install, not this workaround.

        Same treatment for ``gateway-profiles.json`` (``contributes.mcp.profiles``,
        see ``gateway_profiles.py``) — the gateway scans it from the same
        ``apps_root()/<slug>`` tree, by the same ``scan_app_gateway_profiles()``
        mechanism as ``mcp.json``, and a sideloaded app's profile is just as
        invisible until this copies it too. By the time this runs,
        ``runtime.load()``/``_load_container()`` has already called
        ``_render_gateway_profiles()`` for this app (``provision=True``, same
        activation pass that renders ``mcp.json``), so the file already exists
        at ``package_dir/gateway-profiles.json`` whenever the manifest declares
        any profiles — nothing here needs to render it itself. Unlike
        ``mcp.json`` this has no ``cwd_app_dir``-style escape hatch to check: a
        profile is a literal scope declaration with no server of its own to
        run, so a bare copy is always safe. Confirmed live 2026-10-05: a
        sideloaded aw-app-crispal's ``crispal-full`` profile (and
        aw-app-marketing's ``marketing`` profile) never reached the gateway's
        scan root, leaving their scoped agents with zero tools."""
        dest_dir = fetch_mod.package_dir_for(app_id)
        if os.path.abspath(dest_dir) == os.path.abspath(package_dir):
            return  # marketplace install already lives there

        src = os.path.join(package_dir, "mcp.json")
        if os.path.isfile(src):
            try:
                with open(src, encoding="utf-8") as f:
                    spec = json.load(f)
            except (OSError, ValueError):
                log.exception("apps: could not read %s to check mcp-gateway scan "
                              "visibility for %s", src, app_id)
                spec = None
            servers = spec.get("mcpServers") if isinstance(spec, dict) else None
            if isinstance(servers, dict) and any(
                    isinstance(s, dict) and s.get("cwd_app_dir") for s in servers.values()):
                log.warning(
                    "apps: %s's mcp.json sets cwd_app_dir — a bare copy into %s "
                    "would break its relative paths, and the mcp-gateway "
                    "container cannot see %s directly. This sideloaded app needs "
                    "a real (repo=) install to be visible to the gateway.",
                    app_id, dest_dir, package_dir)
            elif spec is not None:
                try:
                    os.makedirs(dest_dir, exist_ok=True)
                    shutil.copyfile(src, os.path.join(dest_dir, "mcp.json"))
                    log.info("apps: copied %s's mcp.json into %s for mcp-gateway scan "
                             "visibility (sideloaded package_dir %s is outside the "
                             "gateway container's mount)", app_id, dest_dir, package_dir)
                except OSError:
                    log.exception("apps: failed to copy mcp.json for mcp-gateway scan "
                                  "visibility (%s)", app_id)

        profiles_src = os.path.join(package_dir, gateway_profiles.OUTPUT_NAME)
        if os.path.isfile(profiles_src):
            try:
                os.makedirs(dest_dir, exist_ok=True)
                shutil.copyfile(profiles_src, os.path.join(dest_dir, gateway_profiles.OUTPUT_NAME))
                log.info("apps: copied %s's %s into %s for mcp-gateway scan "
                         "visibility (sideloaded package_dir %s is outside the "
                         "gateway container's mount)", app_id, gateway_profiles.OUTPUT_NAME,
                         dest_dir, package_dir)
            except OSError:
                log.exception("apps: failed to copy %s for mcp-gateway scan "
                              "visibility (%s)", gateway_profiles.OUTPUT_NAME, app_id)

    # ---- W3: the provision/attach seam --------------------------------------

    @contextlib.asynccontextmanager
    async def _provisioning(self):
        """Hold the cross-worker provisioning mutex for a side-effecting pass.

        Re-entrant by depth: ``install`` recurses into itself for app
        dependencies and ``reconcile`` calls it once per app, so only the
        outermost call actually takes the lock. No lifecycle wired (unit
        tests, the CLI) → a plain no-op, which is the correct single-process
        behaviour and keeps this off the shipped ``workers=1`` path entirely.
        """
        if self.lifecycle is None or self._provision_depth > 0:
            self._provision_depth += 1
            try:
                yield
            finally:
                self._provision_depth -= 1
            return
        async with self.lifecycle.provision_lock("apps"):
            self._provision_depth += 1
            try:
                yield
            finally:
                self._provision_depth -= 1

    @property
    def is_provisioning(self) -> bool:
        """True while THIS worker is inside its own ``_provisioning()`` pass.

        Read by the activation audit (design §A.2) to skip a run entirely
        rather than race a provisioning pass's uninstall/install halves — an
        upgrade is uninstall-then-install, and the audit firing between the
        two halves would see a desired app as "not loaded" and repair-install
        it mid-upgrade (see the design's "Risks for the Coders").
        """
        return self._provision_depth > 0

    async def _trigger_broadcast(self, reason: str, app_id: str | None = None) -> None:
        """Publish ``apps:changed`` now, or mark it pending inside a pass.

        Exactly the ``_trigger_gateway_reload`` pattern one method up, for
        exactly the same reason: a boot reconcile over ~47 apps must not fan
        out 47 broadcasts, each of which makes every OTHER worker walk its
        whole loaded set.
        """
        if self._pending_broadcast is not None:
            self._pending_broadcast = True
            return
        published = True
        if self.lifecycle is not None:
            published = await self.lifecycle.publish(reason, app_id)
        # With the relay up, this worker hears its own publish and
        # ``_on_apps_changed`` emits ``ui_changed`` after converging. Without
        # it (no Redis, or the publish failed) nothing would ever tell the
        # browser, so emit locally here: ``lifecycle.publish`` is a silent
        # no-op in exactly that case.
        if published is False:
            try:
                await self.on_ui_changed()
            except Exception:  # noqa: BLE001 -- a UI nudge must never fail an install
                log.exception("apps: local ui_changed fallback raised")

    async def attach(self, app_id: str, rows: dict[str, dict[str, Any]] | None = None,
                     _stack: tuple[str, ...] = ()) -> None:
        """The ATTACH half: make THIS process serve an app another worker has
        already provisioned. Pure in-process — see ``src/apps/lifecycle.py``.

        Deliberately does not touch ``self._fetch``, ``self.local.upsert``,
        ``self.cloud``, ``config_store.save`` or the gateway reload. It reads
        the shared mirror and loads what is already on disk; if the package
        dir isn't there yet, the provisioning worker hasn't finished and this
        raises rather than fetching it — a converge path that could fetch is
        the failure mode this whole card exists to prevent.

        Config and the granted-permission set come from the mirror row as
        recorded, never re-derived: ``Manifest.generated_config`` would MINT A
        NEW SECRET here (a fresh database password for an app whose datadir
        already has the old one), and re-reading ``manifest.permissions``
        would let two workers disagree about an app's effective grant.
        """
        if self.runtime.is_loaded(app_id):
            return
        if app_id in _stack:
            raise ValueError(f"cyclic app dependency chain: {' -> '.join((*_stack, app_id))}")
        if rows is None:
            rows = {r["app_id"]: r for r in await asyncio.to_thread(self.local.list)
                    if r.get("app_id")}
        row = rows.get(app_id)
        if row is None:
            raise ValueError(f"app {app_id!r} has no local mirror row to attach from")
        spec = AppSpec.from_row(row)
        package_dir = spec.package_dir or fetch_mod.package_dir_for(app_id)
        if not os.path.isdir(package_dir):
            raise ValueError(
                f"app {app_id!r} is not on disk at {package_dir!r} — the "
                "provisioning worker has not fetched it (yet). Attaching must "
                "never fetch; this converges on the next apps:changed.")
        manifest = load_manifest(package_dir)
        # Dependencies first, same ordering guarantee _install_dependencies
        # gives the provisioning path — an app whose activate() calls into a
        # dependency needs it loaded already. Resolved from the mirror alone:
        # no cloud round-trip, no catalog lookup, no install.
        for dep in self._required_app_dependencies(manifest):
            await self.attach(dep["id"], rows, (*_stack, app_id))
        await self.runtime.load(
            package_dir, granted_permissions=spec.granted_permissions,
            config=spec.config, signed=spec.signed, provision=False)

    async def detach(self, app_id: str) -> None:
        """The ATTACH half's inverse: stop serving an app in THIS process.

        Reverts nothing shared — no repo removal, no mirror/registry row, no
        ``uninstall.sh``, no ``podman stop``. The worker that ran
        :meth:`uninstall` did all of that once.
        """
        if self.runtime.is_loaded(app_id):
            await self.runtime.unload(app_id, provision=False)

    async def converge_in_process(self) -> dict[str, Any]:
        """Re-converge this worker's LOADED set to the shared mirror.

        The ``apps:changed`` handler. Attaches what the mirror lists and this
        process doesn't serve, detaches what it serves and the mirror no
        longer lists, re-attaches anything whose recorded version moved under
        it (another worker's upgrade), and refreshes the in-process config of
        anything whose mirror row's ``config`` moved under it (another
        worker's ``POST /api/apps/{slug}/config``). By construction it cannot
        reach pip, git or podman: every path in it goes through
        :meth:`attach`/:meth:`detach`/:meth:`_refresh_config`, none of which
        provision.

        Serialized against this process's own provisioning passes — see
        ``AppLifecycle.in_process_exclusive`` for why detaching on absence
        makes that mandatory rather than merely tidy.
        """
        if self.lifecycle is not None:
            async with self.lifecycle.in_process_exclusive():
                return await self._converge_in_process()
        return await self._converge_in_process()

    async def attach_current_in_process(self) -> dict[str, Any]:
        """Follower pre-wait attach: serve what is already installed AND current.

        Attach-only, never detach, never remount. An app is attached only when
        its on-disk manifest parses and its version equals the mirror row's
        desired version (and so does every required app dependency). A package
        the leader is still fetching or upgrading either has no manifest yet,
        or a different version, and is skipped: it arrives through the
        end-of-pass ``apps:changed`` or the post-wait ``converge_in_process``.
        Provisions nothing (the ``provision=False`` attach path).
        """
        if self.lifecycle is not None:
            async with self.lifecycle.in_process_exclusive():
                return await self._attach_current_in_process()
        return await self._attach_current_in_process()

    @staticmethod
    def _row_fingerprint(row: dict[str, Any]) -> tuple:
        return (row.get("version"), bool(row.get("signed")),
                tuple(sorted(row.get("granted_permissions") or [])))

    def finish_early_attach(self) -> None:
        """This worker is a settled follower: stop tracking early attaches."""
        self._early_fp.clear()

    async def release_early_attached(self) -> list[str]:
        """Unload (no provisioning side effects) whatever the follower pre-wait
        attach mounted. Called when this worker is promoted to leader: the
        provisioning reconcile must see those apps as not loaded, otherwise it
        classifies them present_unchanged and never starts their services."""
        released = list(self._early_fp)
        self._early_fp.clear()
        for app_id in released:
            try:
                await self.detach(app_id)
            except Exception:  # noqa: BLE001
                log.exception("apps: could not release early-attached %s", app_id)
        return released

    def _on_disk_current(self, app_id: str, rows: dict[str, dict[str, Any]],
                         _stack: tuple[str, ...] = ()) -> bool:
        """True when ``app_id`` (and its required app dependencies) is on disk
        at exactly the mirror's version. Sync: reads manifests from disk."""
        row = rows.get(app_id)
        if row is None or app_id in _stack:
            return False
        package_dir = row.get("package_dir") or fetch_mod.package_dir_for(app_id)
        try:
            if not os.path.isdir(package_dir):
                return False
            manifest = load_manifest(package_dir)  # half-written dir => raises
            if (manifest.id != app_id or not row.get("version")
                    or manifest.version != row["version"]):
                return False
            return all(self._on_disk_current(d["id"], rows, (*_stack, app_id))
                       for d in self._required_app_dependencies(manifest))
        except Exception:  # noqa: BLE001: unreadable/partial package: skip it
            return False

    async def _attach_current_in_process(self) -> dict[str, Any]:
        rows = {r["app_id"]: r for r in await asyncio.to_thread(self.local.list)
                if r.get("app_id")}
        attached: list[str] = []
        skipped: list[str] = []
        errors: list[dict[str, str]] = []
        for app_id in rows:
            if self.runtime.is_loaded(app_id):
                continue
            if not await asyncio.to_thread(self._on_disk_current, app_id, rows):
                skipped.append(app_id)
                continue
            before = set(self.runtime.loaded_slugs())
            try:
                await self.attach(app_id, rows)
                # attach() also loads required dependencies recursively, and a
                # package swapped after validation registers under ITS manifest
                # id: judge everything this call newly loaded, not just app_id.
                new = [a for a in self.runtime.loaded_slugs() if a not in before]
                bad = False
                for a in new:
                    loaded = self.runtime.get(a)
                    if a not in rows or loaded is None or \
                            loaded.manifest.version != rows[a].get("version"):
                        bad = True
                if not bad and self.runtime.get(app_id) is None:
                    bad = True
                if bad:
                    # The leader replaced a package between the check and the
                    # load: do not keep serving bytes the mirror does not
                    # describe. It converges after the leader's pass.
                    for a in reversed(new):
                        await self.detach(a)
                    skipped.append(app_id)
                    continue
                for a in new:
                    self._early_fp[a] = self._row_fingerprint(rows[a])
                    attached.append(a)
            except Exception as e:  # noqa: BLE001
                log.exception("apps: early attach failed for %s", app_id)
                errors.append({"app_id": app_id, "action": "attach", "error": str(e)})
        log.info("apps: early attach: attached=%d skipped=%s errors=%d",
                 len(attached), skipped, len(errors))
        return {"attached": attached, "skipped": skipped, "errors": errors}

    async def _converge_in_process(self) -> dict[str, Any]:
        rows = {r["app_id"]: r for r in await asyncio.to_thread(self.local.list)
                if r.get("app_id")}
        attached: list[str] = []
        detached: list[str] = []
        reconfigured: list[str] = []
        errors: list[dict[str, str]] = []

        # Detach first: an app removed elsewhere must stop answering here
        # before anything slower happens, and a version change is modelled as
        # detach + attach exactly like reconcile()'s upgrade path.
        for app_id in list(self.runtime.loaded_slugs()):
            row = rows.get(app_id)
            loaded = self.runtime.get(app_id)
            stale = bool(row) and bool(row.get("version")) and bool(loaded) and \
                row.get("version") != loaded.manifest.version
            # An early-attached app was mounted with the mirror row as it was
            # BEFORE the leader's pass: a same-version change of trust or
            # grants must remount it, which the version check alone misses.
            early_fp = self._early_fp.get(app_id)
            if row is not None and early_fp is not None and \
                    early_fp != self._row_fingerprint(row):
                stale = True
            if row is not None and not stale:
                continue
            try:
                await self.detach(app_id)
                detached.append(app_id)
            except Exception as e:  # noqa: BLE001 — one bad app must not block the rest
                log.exception("apps: converge failed to detach %s", app_id)
                errors.append({"app_id": app_id, "action": "detach", "error": str(e)})

        for app_id in rows:
            if self.runtime.is_loaded(app_id):
                continue
            try:
                await self.attach(app_id, rows)
                attached.append(app_id)
            except Exception as e:  # noqa: BLE001
                log.exception("apps: converge failed to attach %s", app_id)
                errors.append({"app_id": app_id, "action": "attach", "error": str(e)})

        # Keep early-attach ownership across broadcasts (a promoted follower
        # must still release them): re-baseline to what is mounted now, and
        # forget what is no longer loaded. finish_early_attach() ends it.
        for app_id in list(self._early_fp):
            row = rows.get(app_id)
            if row is None or not self.runtime.is_loaded(app_id):
                self._early_fp.pop(app_id, None)
            else:
                self._early_fp[app_id] = self._row_fingerprint(row)

        # Third case, beside attach and detach: an app that stays loaded at the
        # same version whose CONFIG moved under this worker — another worker
        # served POST /api/apps/{slug}/config and only updated its OWN
        # in-memory copy. The mirror row has carried `config` all along
        # (LocalMirror.list, above); this is the one place that reads it.
        for app_id, row in rows.items():
            loaded = self.runtime.get(app_id)
            if loaded is None:  # not served here (or just detached) — nothing to refresh
                continue
            try:
                if await self._refresh_config(loaded, row.get("config")):
                    reconfigured.append(app_id)
            except Exception as e:  # noqa: BLE001 — one bad app must not block the rest
                log.exception("apps: converge failed to refresh config for %s", app_id)
                errors.append({"app_id": app_id, "action": "config", "error": str(e)})

        # Routes moved in this process, so its OpenAPI/contributions views did
        # too — but nothing SHARED changed, so no gateway reload and no
        # re-broadcast (which would loop: every worker publishing on every
        # received publish).
        if attached or detached or reconfigured or errors:
            log.info("apps: converged in-process — attached=%s detached=%s "
                     "reconfigured=%s errors=%d",
                     attached, detached, reconfigured, len(errors))
        return {"attached": attached, "detached": detached,
                "reconfigured": reconfigured, "errors": errors}

    async def refresh_configs_in_process(self) -> list[str]:
        """Bring this worker's LOADED apps' configs up to the shared mirror —
        and nothing else. Returns the app_ids that actually moved.

        The narrow sibling of :meth:`converge_in_process`, for the one caller
        that must never do mounting work: the config-generation middleware
        (``src/api/app.py``), which runs this INLINE, before dispatching an
        ``/api/apps/*`` request, whenever the on-disk generation token has
        moved since this worker last looked.

        So it deliberately has no attach and no detach half. An attach loads a
        plugin module and runs ``activate()``; a detach unmounts routes — work
        measured in seconds for some apps, and absolutely not something to put
        in front of a user's request. A package that appeared or vanished is
        the broadcast's and the convergence watchdog's business. Config is the
        one thing cheap enough to make deterministic here, and it is also the
        thing that was wrong (card 3fc5bf3b).

        Reaches ``on_config_reloaded`` and provably not ``on_config_saved``:
        the only path through here is the existing :meth:`_refresh_config`,
        whose docstring enumerates every PROVISION effect it must not touch.
        The two-hook contract is therefore unchanged — ``on_config_saved``
        stays exactly-once-in-total, called only from
        ``routes.save_app_config``.
        """
        if self.lifecycle is not None:
            async with self.lifecycle.in_process_exclusive():
                return await self._refresh_configs_in_process()
        return await self._refresh_configs_in_process()

    async def _refresh_configs_in_process(self) -> list[str]:
        rows = {r["app_id"]: r for r in await asyncio.to_thread(self.local.list)
                if r.get("app_id")}
        reconfigured: list[str] = []
        for app_id, row in rows.items():
            loaded = self.runtime.get(app_id)
            if loaded is None:  # not served by this worker — nothing to refresh
                continue
            try:
                if await self._refresh_config(loaded, row.get("config")):
                    reconfigured.append(app_id)
            except Exception:  # noqa: BLE001 — one bad app must not block the rest
                log.exception("apps: config-generation refresh failed for %s", app_id)
        if reconfigured:
            # The per-worker evidence that this actually fans out: one line per
            # worker pid, which is what acceptance #2 of card 3fc5bf3b reads.
            log.info("apps: reconfigured=%s pid=%d (config generation moved)",
                     reconfigured, os.getpid())
        return reconfigured

    async def _refresh_config(self, loaded, row_config: dict[str, Any] | None) -> bool:
        """Bring ONE loaded app's in-process config up to the mirror row's.
        True if it actually moved. The ATTACH half of a config save: it
        refreshes what this process needs to answer correctly and nothing
        shared — no ``config_store.save``, no ``local.update_config``, no
        ``cloud.put_desired``, no ``_apply_runtime_config``, no
        ``_render_mcp_template``, no gateway reload and no ``on_config_saved``.
        Every one of those is PROVISION and the request worker already did each
        exactly once.

        Both sides go through ``config_with_defaults`` before comparing, and
        that normalization is load-bearing rather than tidy: a save persists
        the POST-defaults dict (``routes.save_app_config``) while an install
        persists ``spec.config`` PRE-defaults (:meth:`install`'s ``upsert``).
        Compared raw, an app installed with a defaults-bearing schema differs
        from its own mirror row forever — so every converge would "see a
        change", refresh, and call the app's hook on every ``apps:changed``,
        for as long as the workspace is up. A unit test whose manifest
        declares no defaults cannot catch that (see
        ``test_lifecycle_split.py``'s config cases, which declare one).
        """
        desired = loaded.manifest.config_with_defaults(dict(row_config or {}))
        if desired == loaded.manifest.config_with_defaults(loaded.config or {}):
            return False
        loaded.config = desired
        # In place, NOT rebound: AppContext copies the dict it is handed
        # (src/apps/base.py), so anything that captured ctx.config at activate
        # time holds that exact object — rebinding leaves it reading dead
        # values forever, which is the very bug that made one app invent its
        # own `_live_config` cache. routes.save_app_config mutates in place for
        # the same reason; the two paths must not diverge.
        loaded.ctx.config.clear()
        loaded.ctx.config.update(desired)
        # Duck-typed, exactly like on_config_saved's call site: some in-repo
        # test plugins predate the Plugin base class, and a Tier-2 app has no
        # plugin at all.
        on_config_reloaded = getattr(loaded.plugin, "on_config_reloaded", None)
        if callable(on_config_reloaded):
            await on_config_reloaded(loaded.ctx)
        return True

    # ---- resolve a package dir for a spec (fetch unless already on disk) ----

    #: A ``ref`` we can compare against an installed ``aw-app.json`` version.
    #: Deliberately strict: ``HEAD``, a branch or a bare sha carries no version
    #: to match, so it must always fall through to a real fetch.
    _VERSION_REF = re.compile(r"^v?\d+(\.\d+)*$")

    @staticmethod
    def _same_version(ref: str | None, installed: str | None) -> bool:
        if not ref or not installed:
            return False
        if not Reconciler._VERSION_REF.match(ref.strip()):
            return False
        return ref.strip().lstrip("v") == str(installed).strip().lstrip("v")

    def _package_dir_if_current(self, spec: AppSpec) -> str | None:
        """The on-disk package dir when it is ALREADY the version ``spec``
        wants — otherwise ``None``, meaning "fetch it".

        Why this exists. Every boot re-fetched every app unconditionally: the
        only skip in the whole path is ``already-loaded``, which is in-process
        and therefore empty on a fresh process. Measured on the aw host
        2026-10-09, that is not merely a wasted download — ``fetch_app_repo``
        replaces the package dir by ``os.replace``, so it takes the app's own
        ``.data`` with it. The google-workspace-mcp venv (246s) and the
        codegraph bundle (98s) were rebuilt from scratch on every single boot,
        and both sit behind ``CommandInstaller._run``'s global installer lock,
        delaying every app queued behind them.

        It is also what makes an app shippable IN the image at all: a fresh
        workspace is seeded from the image by ``podman cp`` (aw-remote-host's
        bootstrap/workspace/install.sh), and without this check the first
        reconcile would throw that seed away and re-download it.

        **The rule is by VERSION, not by presence**, and the difference
        matters: keeping a ``.data`` built for v1 while serving v2 is worse
        than rebuilding it. So a version change still takes the normal fetch
        path, whose rename-swap wipes ``.data`` — which is exactly the
        behaviour wanted there, and comes for free.

        Integrity: ``fetch_app_repo`` only ever publishes a package dir via an
        atomic rename, so a dir that exists is a complete tree, not a
        half-written one. A missing or unparseable ``aw-app.json`` is still
        treated as absent rather than trusted — that is the one state this
        can see that the rename cannot rule out.
        """
        if not spec.repo:
            return None
        dest = fetch_mod.package_dir_for(spec.app_id)
        manifest = os.path.join(dest, "aw-app.json")
        try:
            with open(manifest, encoding="utf-8") as f:
                installed = json.load(f).get("version")
        except (OSError, ValueError):
            return None
        if not self._same_version(spec.ref, installed):
            return None
        log.info("apps: %s already on disk at %s — skipping the fetch",
                 spec.app_id, installed)
        return dest

    def _resolve_package_dir(self, spec: AppSpec) -> str:
        if spec.repo:
            current = self._package_dir_if_current(spec)
            if current is not None:
                return current
            return self._fetch(spec.repo, spec.ref, slug=spec.app_id)
        if spec.package_dir and os.path.isdir(spec.package_dir):
            return spec.package_dir
        raise UnresolvableAppError(
            f"app {spec.app_id!r} has neither a repo to fetch nor an on-disk package_dir")

    def _note_unresolvable(self, app_id: str) -> bool:
        """Record one hit of :class:`UnresolvableAppError` for ``app_id``.

        Returns True the first time this is called for ``app_id`` on this
        instance — the caller should warn loudly and record an error then.
        Returns False every time after, for as long as the condition
        persists — the caller should stay quiet. Shared between
        :meth:`_install_missing` and ``activation_audit``'s I1 repair loop
        so whichever discovers the app first silences the other too.
        """
        if app_id in self._warned_unresolvable:
            return False
        self._warned_unresolvable.add(app_id)
        return True

    def _clear_unresolvable(self, app_id: str) -> None:
        """Drop ``app_id``'s suppression marker on a successful install.

        Without this, an app that was unresolvable, got fixed (or dropped
        and recreated with a valid repo), installed successfully, and LATER
        regressed again within the same process lifetime would stay
        silently suppressed forever by :meth:`_note_unresolvable` — the
        exact silent-degradation failure mode this whole mechanism exists
        to avoid, just shifted from "every pass" to "the second occurrence".
        """
        self._warned_unresolvable.discard(app_id)

    # ---- app dependency resolution -----------------------------------------

    @staticmethod
    def _required_app_dependencies(manifest) -> list[dict[str, Any]]:
        """Required ``dependencies.apps`` entries from a manifest.

        The manifest schema keeps ``dependencies`` forward-compatible as a
        loose object, so the reconciler validates only the app-dependency shape
        it actually enforces. Missing ``required`` means required, matching
        AW's component ``depends`` behavior.
        """
        apps = manifest.dependencies.get("apps", [])
        if apps is None:
            return []
        if not isinstance(apps, list):
            raise ValueError(
                f"app {manifest.id!r} dependencies.apps must be a list")
        deps: list[dict[str, Any]] = []
        for raw in apps:
            if isinstance(raw, str):
                dep = {"id": raw}
            elif isinstance(raw, dict):
                dep = dict(raw)
            else:
                raise ValueError(
                    f"app {manifest.id!r} dependency entries must be objects or strings")
            dep_id = str(dep.get("id") or "").strip()
            if not dep_id:
                raise ValueError(
                    f"app {manifest.id!r} dependency entry is missing id")
            if dep.get("required", True) is False or dep.get("optional") is True:
                continue
            dep["id"] = dep_id
            deps.append(dep)
        return deps

    def _known_dependency_rows(self) -> dict[str, dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        if self.cloud.configured:
            try:
                rows.extend(self.cloud.list_desired())
            except Exception:
                log.exception("apps: could not read cloud registry while resolving dependencies")
        try:
            rows.extend(self.local.list())
        except Exception:
            log.exception("apps: could not read local mirror while resolving dependencies")

        out: dict[str, dict[str, Any]] = {}
        for row in rows:
            app_id = row.get("app_id") or row.get("slug")
            if app_id and app_id not in out:
                out[str(app_id)] = dict(row)
        return out

    def _catalog_dependency_row(self, app_id: str) -> dict[str, Any] | None:
        try:
            from src.apps.catalog import get_catalog
            apps = get_catalog().get("apps", [])
        except Exception:
            log.exception("apps: could not read catalog while resolving dependency %s", app_id)
            return None

        entry = next(
            (a for a in apps if (a.get("id") or a.get("slug")) == app_id),
            None,
        )
        if entry is None:
            return None
        return {
            "app_id": app_id,
            "version": entry.get("version", "") or "",
            "repo": entry.get("repo"),
            "ref": entry.get("ref") or "HEAD",
            "granted_permissions": entry.get("granted_permissions") or [],
            "config": entry.get("config") or {},
            "signed": bool(entry.get("signed", False)),
            "state": "installed",
        }

    def _dependency_spec(self, dep: dict[str, Any],
                         known_rows: dict[str, dict[str, Any]] | None = None,
                         parent_package_dir: str | None = None) -> AppSpec:
        app_id = dep["id"]
        # ``package_dir_relative`` resolves against wherever THIS install of
        # the parent app actually landed — apps_root()/<parent> for a
        # marketplace install, an arbitrary repos/ checkout for a sideload —
        # instead of a path baked in at manifest-authoring time. A dependency
        # nested inside the parent's own repo (e.g. aw-app-crispal/deploy)
        # must use this, not a literal ``package_dir``: a hardcoded absolute
        # path is only ever correct for the one install mode it was written
        # for. See crispal-dev:sideload-breaks-on-crispal-deploy-package-dir.
        package_dir = dep.get("package_dir")
        relative = dep.get("package_dir_relative")
        if not package_dir and relative and parent_package_dir:
            package_dir = os.path.join(parent_package_dir, relative)
        if dep.get("repo") or package_dir:
            return AppSpec(
                app_id=app_id,
                version=dep.get("version", "") or "",
                repo=dep.get("repo"),
                ref=dep.get("ref") or "HEAD",
                granted_permissions=list(dep.get("granted_permissions") or []),
                config=dict(dep.get("config") or {}),
                signed=bool(dep.get("signed", False)),
                package_dir=package_dir,
            )

        rows = known_rows if known_rows is not None else self._known_dependency_rows()
        if app_id in rows:
            return AppSpec.from_row(rows[app_id])

        catalog_row = self._catalog_dependency_row(app_id)
        if catalog_row is not None:
            return AppSpec.from_row(catalog_row)

        raise ValueError(
            f"required dependency {app_id!r} is not installed and was not found "
            "in the registry, local mirror, or marketplace catalog")

    async def _install_dependencies(self, manifest, *, write_cloud: bool,
                                    stack: tuple[str, ...],
                                    parent_package_dir: str | None = None) -> list[str]:
        installed: list[str] = []
        # to_thread: _known_dependency_rows does BOTH a cloud-registry HTTP
        # call and a local-mirror DB read, either of which would otherwise
        # block the single event-loop thread for its full round-trip.
        known_rows = await asyncio.to_thread(self._known_dependency_rows)
        for dep in self._required_app_dependencies(manifest):
            dep_id = dep["id"]
            if dep_id in stack:
                chain = " -> ".join((*stack, dep_id))
                raise ValueError(f"cyclic app dependency chain: {chain}")
            if self.runtime.is_loaded(dep_id):
                # Silent path #3 of design §A.1: a dependency already loaded
                # is a bare `continue`. The dependency's OWN disposition
                # (installed/upgraded/present_unchanged/skipped) is still
                # accounted for separately, via its own entry in
                # `desired_active` if it has one — this line exists purely so
                # the skip itself leaves a trace, per §A.1's "each gain one
                # INFO line".
                log.info("apps: dependency %s of %s is already loaded — "
                         "skipping its install", dep_id, manifest.id)
                continue
            dep_spec = self._dependency_spec(dep, known_rows, parent_package_dir=parent_package_dir)
            # _install_provisioned, not install: the caller already holds the
            # provisioning mutex and will publish once for the whole install.
            # One apps:changed per transitive dependency would make every
            # other worker walk its full loaded set N times for one click.
            await self._install_provisioned(dep_spec, write_cloud=write_cloud,
                                            _dependency_stack=(*stack, dep_id))
            installed.append(dep_id)
        return installed

    def _loaded_dependency_closure(self, roots: set[str]) -> set[str]:
        """Loaded required dependencies reachable from desired root apps.

        Used by reconcile's removal pass so an implicitly loaded dependency
        such as proxy is not immediately removed just because the desired cloud
        row only named browser.
        """
        protected = set(roots)
        changed = True
        while changed:
            changed = False
            for app_id in list(protected):
                loaded = self.runtime.get(app_id)
                if loaded is None:
                    continue
                for dep in self._required_app_dependencies(loaded.manifest):
                    dep_id = dep["id"]
                    if dep_id not in protected:
                        protected.add(dep_id)
                        changed = True
        return protected

    # ---- install / uninstall -----------------------------------------------

    async def _sync_public_paths(self, manifest: Any, loaded: Any,
                                 previously_published: list[str] | None = None) -> None:
        """Tell the cloud registry which public paths this load opened.

        Runs on every load regardless of ``write_cloud``: an update applied by
        :meth:`reconcile` is a ``write_cloud=False`` install, and it is the one
        that brings a new manifest's paths. Only apps that declare
        ``routes:public`` or any ``public_paths`` pay the round-trip; the
        effective set is ``[]`` unless ``routes:public`` was actually granted,
        so a refused grant clears the edge too. Best-effort — the workspace's
        own IdentityGuard still refuses anything not opened here.

        Must run AFTER ``put_desired`` on a fresh install (the backend 404s a
        publish for a row that does not exist yet). An app whose new manifest
        dropped its paths still publishes ``[]`` when the row had some
        (``previously_published``), so the edge closes them too.
        """
        if not self.cloud.configured:
            return
        if (not manifest.public_paths and "routes:public" not in manifest.permissions
                and not previously_published):
            return
        paths = _public_paths_for(loaded) if loaded is not None else []
        try:
            await asyncio.to_thread(self.cloud.put_public_paths, manifest.id, paths)
        except Exception:
            log.exception("apps: public_paths of %s did not reach the cloud registry",
                          manifest.id)

    async def install(self, spec: AppSpec, *, write_cloud: bool = True,
                      _dependency_stack: tuple[str, ...] = (),
                      sync_skill_mirrors: bool = True) -> dict[str, Any]:
        """Fetch → validate → enforce → hot-load → persist. Returns a summary.

        W3: this is the PROVISION half in full (see ``src/apps/lifecycle.py``)
        — it fetches, pip-installs, migrates, starts containers and writes the
        shared mirror/registry rows, and it must therefore run in exactly one
        worker per change. It is serialized across workers by
        :meth:`_provisioning` and announced to them by the ``apps:changed``
        broadcast at the end. The other workers reach the same end state
        through :meth:`attach`, which can do none of those things.

        ``sync_skill_mirrors`` fans skills/ out to .claude/.cursor/.gemini
        right here, in-request, so a mid-life update doesn't leave those
        mirrors stale until the next boot or a manual ``agent sync``
        (``_register_skills``/``skill_sources.refresh`` inside
        ``runtime.load`` already refresh ``skills/`` itself — this is only
        the mirror fan-out, which they deliberately skip). Callers that
        converge many apps in one pass (reconcile's own install_one/upgrade
        loop) pass ``False`` and let the pass fan out once at its own level
        instead of once per app.
        """
        async with self._provisioning():
            summary = await self._install_provisioned(
                spec, write_cloud=write_cloud, _dependency_stack=_dependency_stack)
        # Outside the lock: the shared state is already committed, so holding
        # the mutex across the fan-out would only make every other worker's
        # next install wait on this one's Redis round-trip. _skill_mirror_lock
        # still serializes the fan-out itself against a concurrent install of
        # a DIFFERENT app in this same process (see its own docstring).
        if sync_skill_mirrors:
            try:
                async with self._skill_mirror_lock:
                    await asyncio.to_thread(skills_sync.sync_all)
            except Exception:
                log.exception(
                    "apps: skill mirror fan-out failed after installing %s",
                    summary.get("app_id"))
        await self._trigger_broadcast("install", summary.get("app_id"))
        return summary

    def _app_lock(self, app_id: str) -> asyncio.Lock:
        lock = self._app_locks.get(app_id)
        if lock is None:
            lock = self._app_locks[app_id] = asyncio.Lock()
        return lock

    async def _install_provisioned(self, spec: AppSpec, *, write_cloud: bool = True,
                                   _dependency_stack: tuple[str, ...] = ()) -> dict[str, Any]:
        """Serialize per app_id, then do the install (:meth:`_install_locked`).

        A spec with no ``app_id`` yet (the id only becomes known from the
        manifest) cannot be keyed and goes straight through — that is the
        explicit sideload path, never the concurrent reconcile one, which
        always has the id from its desired row.
        """
        if not spec.app_id:
            return await self._install_locked(
                spec, write_cloud=write_cloud, _dependency_stack=_dependency_stack)
        lock = self._app_lock(spec.app_id)
        try:
            await asyncio.wait_for(lock.acquire(), timeout=_APP_LOCK_TIMEOUT)
        except (asyncio.TimeoutError, TimeoutError) as e:
            raise TimeoutError(
                f"waited {_APP_LOCK_TIMEOUT:.0f}s for another concurrent install of "
                f"{spec.app_id!r} to finish — most likely a dependency cycle "
                "reached from two apps at once") from e
        try:
            # Whoever held the lock may have been installing this very app as
            # ITS dependency. Re-check rather than duplicating the work. Only on
            # the reconcile/dependency path: the user-facing explicit install
            # (write_cloud=True) must keep raising "already loaded", which is a
            # real answer to a real request rather than a race.
            if not write_cloud and self.runtime.is_loaded(spec.app_id):
                loaded = self.runtime.get(spec.app_id)
                return {"app_id": spec.app_id,
                        "version": loaded.manifest.version if loaded else spec.version,
                        "granted_permissions": loaded.granted_permissions if loaded else [],
                        "package_dir": loaded.package_dir if loaded else None,
                        "dependencies_installed": [],
                        "skipped": "already-loaded"}
            return await self._install_locked(
                spec, write_cloud=write_cloud, _dependency_stack=_dependency_stack)
        finally:
            lock.release()

    async def _install_locked(self, spec: AppSpec, *, write_cloud: bool = True,
                              _dependency_stack: tuple[str, ...] = ()) -> dict[str, Any]:
        # _resolve_package_dir does a synchronous tarball download + extract
        # (fetch.fetch_app_repo, httpx.stream + tarfile) when spec.repo is set
        # — offloaded to a thread so a reconcile pass fetching/upgrading an
        # app's code doesn't freeze the whole workspace's single asyncio
        # event loop for the length of that HTTP download. Reported live
        # 2026-08-06 (measured a ~15s stall of an unrelated /api/health call
        # during a two-app upgrade reconcile).
        package_dir = await asyncio.to_thread(self._resolve_package_dir, spec)
        manifest = load_manifest(package_dir)
        if spec.app_id and manifest.id != spec.app_id:
            raise ValueError(
                f"manifest id {manifest.id!r} != requested app_id {spec.app_id!r}")
        spec.app_id = manifest.id
        if not spec.version:
            spec.version = manifest.version
        # What the durable snapshot holds as THIS install begins (see the
        # mid-install check below).
        baseline = config_store.load(manifest.id)
        # Nothing on this path carries config unless a caller supplied it: a
        # marketplace-catalog row has none, a dependency row has none, and a
        # fresh install after a delete has none — so without this the app
        # comes up on schema defaults alone and that emptiness is then
        # written back over the cloud row below, making the loss permanent.
        # Restore-on-empty only: a spec that DOES carry config is stating an
        # intent the snapshot must not override.
        if not spec.config:
            restored = config_store.load(manifest.id)
            if restored:
                log.info("apps: restored %d saved config value(s) for %s",
                         len(restored), manifest.id)
                spec.config = restored
        # Mint any x-generate secret that still has no value — AFTER the
        # restore above, so a reinstall reuses the value the app already has
        # rather than rotating a database password out from under its datadir.
        minted = manifest.generated_config(spec.config)
        if minted:
            log.info("apps: generated %s for %s", ", ".join(sorted(minted)), manifest.id)
            spec.config = {**spec.config, **minted}
        # The REQUEST is always what this version's manifest declares — never
        # the grant carried on the spec. That grant is the *effective* result
        # of the last install (written back below, and mirrored to the cloud),
        # so feeding it back in as the request pins an app to the permissions
        # of the version it was first installed at: an update that declares a
        # NEW permission never gets it, and the app degrades silently if it
        # guards on ctx.has(). Hit on aw-app-diff-tool 2026-08-12, where a
        # newly-declared fs:workspace-data stayed ungranted through
        # `POST /api/apps/{slug}/update` (which explicitly preserves the old
        # grant) — only a full uninstall+reinstall picked it up.
        #
        # Nothing narrows the manifest's set today: no consent screen exists,
        # so every caller (SPA, CLI, cloud row) passes the manifest's list or
        # nothing at all. When one does land, it needs its own field for what
        # the user DENIED — a subtractive record survives an update, whereas
        # this additive one cannot tell "user withheld it" from "the version
        # installed never asked for it".
        #
        # Trust filtering is unaffected: runtime.load still strips high-risk
        # capabilities from an unsigned app, so this widens what an app may
        # ASK for, never what it is granted.
        granted_req = list(manifest.permissions)

        deps_installed = await self._install_dependencies(
            manifest, write_cloud=write_cloud, stack=_dependency_stack or (manifest.id,),
            parent_package_dir=package_dir)

        # runtime.load enforces the F2 grant filter (trust tier) itself and
        # returns the manifest; capture the *effective* grant for the mirror.
        #
        # A load that raises PART WAY through has usually already journaled
        # some side effects — a registered container above all. Leaving those
        # behind makes the next attempt fail with "container already
        # registered for 'x'", so the app is not merely down, it is *stuck*
        # down: install says "already installed", update says "not installed".
        # Hit for real on aw-app-crispal, 2026-08-16. unload() replays the
        # journal, which is exactly the cleanup owed here.
        try:
            await self.runtime.load(package_dir, granted_permissions=granted_req,
                                    config=spec.config, signed=spec.signed)
        except Exception:
            log.exception("apps: load of %s failed — reverting its side effects "
                          "so a retry starts clean", manifest.id)
            try:
                await self.runtime.unload(manifest.id)
            except Exception:
                log.exception("apps: could not revert the failed load of %s", manifest.id)
            raise
        loaded = self.runtime.get(manifest.id)
        effective = loaded.granted_permissions if loaded else granted_req
        spec.granted_permissions = effective

        # to_thread, same as the cloud/fetch calls around it: LocalMirror talks
        # to Postgres through the SYNCHRONOUS get_session, and reconcile()
        # walks every installed app SERIALLY on the single event-loop thread.
        # Left inline, a boot-time reconcile over ~47 apps put dozens of
        # blocking DB round-trips on the one thread that serves every request,
        # freezing unrelated requests for seconds right after boot.
        # A convergence/audit-driven install (write_cloud=False: boot reconcile,
        # the 900s pass, activation_audit's I1 repair) carries a spec.config
        # resolved BEFORE the fetch/deps/load above — many seconds. A
        # save_app_config that landed meanwhile wrote the durable snapshot
        # first (file, then mirror), so persisting spec.config as-is silently
        # reverts it (planned_intake_live true->false, 2026-12-08). Evidence of
        # a save is the snapshot CHANGING since this install began
        # (``baseline``) — not merely differing from spec.config, which is
        # also true for an upgrade whose desired config legitimately differs
        # from the outgoing app's snapshot.
        def _saved_mid_install() -> dict[str, Any] | None:
            if write_cloud:
                return None
            now = config_store.load(manifest.id)
            return now if now and now != baseline else None

        async def _adopt(fresh: dict[str, Any]) -> None:
            log.info("apps: %s config was saved during its install — keeping "
                     "the newer saved values", manifest.id)
            spec.config = fresh
            live = self.runtime.get(manifest.id)
            if live is not None:  # the loaded app got the stale dict
                live.config = dict(fresh)
                live.ctx.config.clear()
                live.ctx.config.update(fresh)

        fresh = await asyncio.to_thread(_saved_mid_install)
        if fresh:
            await _adopt(fresh)
        await asyncio.to_thread(self.local.upsert, spec, package_dir)
        # A save can also land during the upsert await above: re-check, and if
        # so converge the mirror onto it too.
        fresh = await asyncio.to_thread(_saved_mid_install)
        if fresh and fresh != spec.config:
            await _adopt(fresh)
            await asyncio.to_thread(self.local.upsert, spec, package_dir)
        # Refresh the snapshot from whatever this install actually resolved,
        # so an app configured before this mechanism existed is protected by
        # the first reconcile that loads it, not only by its next config save.
        # No-ops when spec.config is empty, so it can never blank a good file.
        # The check and the write are one synchronous step (no await between),
        # so within this worker nothing interleaves; a save in ANOTHER worker
        # inside that microsecond window is the one residual race.
        if _saved_mid_install() is None:
            config_store.save(manifest.id, spec.config)
        if write_cloud and self.cloud.configured:
            try:
                await asyncio.to_thread(
                    self.cloud.put_desired,
                    manifest.id, version=spec.version, repo=spec.repo, ref=spec.ref,
                    granted_permissions=effective, config=spec.config,
                    signed=spec.signed)
            except Exception:
                log.exception("apps: install of %s did not reach the cloud registry",
                              manifest.id)
        await self._sync_public_paths(manifest, loaded, spec.public_paths)

        # An app that self-registers an mcp.json on activate() (e.g.
        # aw-app-whiteboard) only gets picked up by an ALREADY-RUNNING
        # mcp-gateway on its own next reload/restart — mcp-gateway's own
        # boot-time scan can't see a file that doesn't exist yet if this app
        # gets installed/updated afterward. Gated on _app_touches_mcp, NOT
        # on the narrower reload_on_save opt-in (see manifest.contributes_mcp).
        if self._app_touches_mcp(loaded.manifest if loaded else manifest, package_dir):
            self._ensure_mcp_scan_visible(manifest.id, package_dir)
            await self._trigger_gateway_reload()

        # An install of aw-app-signoz specifically is exactly what flips
        # "auto" mode's answer from nothing to something — no gate on
        # manifest.id here, ensure_export_state itself decides that by
        # asking signoz_installed(). See src/api/otel.py.
        from src.api.otel import ensure_export_state
        ensure_export_state(self.runtime)

        return {"app_id": manifest.id, "version": spec.version,
                "granted_permissions": effective, "package_dir": package_dir,
                "dependencies_installed": deps_installed}

    async def uninstall(self, app_id: str, *, remove_repo: bool = True,
                        write_cloud: bool = True,
                        purge_secrets: bool = True) -> dict[str, Any]:
        """Unload (drain + journal reverse) → drop mirror/registry rows → rm repo.

        ``purge_secrets=False`` is what the upgrade path passes: an upgrade is
        uninstall + install, and an app's ``ctx.secrets`` namespace must not be
        emptied just because its version moved.

        W3: the PROVISION half of a removal — same rules as :meth:`install`.
        Every other worker stops serving the app via :meth:`detach`, which
        removes its mount and nothing else.
        """
        async with self._provisioning():
            summary = await self._uninstall_provisioned(
                app_id, remove_repo=remove_repo, write_cloud=write_cloud,
                purge_secrets=purge_secrets)
        await self._trigger_broadcast("uninstall", app_id)
        return summary

    async def _uninstall_provisioned(self, app_id: str, *, remove_repo: bool = True,
                                     write_cloud: bool = True,
                                     purge_secrets: bool = True) -> dict[str, Any]:
        # Probe BEFORE unloading: once the app is unloaded and its repo
        # removed, both the manifest and the on-disk mcp.json are gone and
        # there is no way left to tell whether the gateway needs a rescan.
        loaded_before = self.runtime.get(app_id)
        touched_mcp = self._app_touches_mcp(
            loaded_before.manifest if loaded_before else None,
            loaded_before.package_dir if loaded_before else None,
        )
        # Snapshot the settings BEFORE anything drops them. forget() deletes
        # the mirror row and delete_desired() deletes the cloud row, so after
        # this point the app's config exists nowhere — which is how a
        # delete+install (the routine way to force a rebuilt image) silently
        # reset aw-app-crispal to schema defaults and killed the Arvin bridge
        # for a day. install() reads this back. See config_store.py.
        if loaded_before is not None:
            config_store.save(app_id, loaded_before.config)
        else:
            for row in await asyncio.to_thread(self.local.list):
                if row.get("app_id") == app_id:
                    config_store.save(app_id, row.get("config"))
                    break
        if self.runtime.is_loaded(app_id):
            await self.runtime.unload(app_id, purge_secrets=purge_secrets)
        await asyncio.to_thread(self.local.forget, app_id)
        # _remove (fetch.remove_app_repo) already shutil.rmtree's whatever
        # sits at apps_root()/<slug> — for a sideloaded app that's the real
        # mcp.json COPY _ensure_mcp_scan_visible left behind (a real dir, not
        # a symlink into the original package_dir), so no special-casing is
        # needed here to clean it up.
        removed_repo = await asyncio.to_thread(self._remove, app_id) if remove_repo else False
        if write_cloud and self.cloud.configured:
            try:
                await asyncio.to_thread(self.cloud.delete_desired, app_id)
            except Exception:
                log.exception("apps: uninstall of %s did not reach the cloud registry",
                              app_id)

        # Drop the now-dead upstream from the gateway. reload() is
        # differential, so this is what turns a removed mcp.json into a
        # "removed" upstream instead of a stale entry that fails on every
        # tools/call until something else happens to reload.
        if touched_mcp:
            await self._trigger_gateway_reload()

        # Symmetric with install(): uninstalling aw-app-signoz is exactly
        # what "auto" mode needs to notice so it stops trying to export.
        from src.api.otel import ensure_export_state
        ensure_export_state(self.runtime)

        return {"app_id": app_id, "uninstalled": True, "repo_removed": removed_repo}

    # ---- the reconcile itself ----------------------------------------------

    async def reconcile(self, desired: list[dict[str, Any]] | None = None, *,
                        sync_skill_mirrors: bool = True) -> dict[str, Any]:
        """Converge actual (loaded) → desired (registry). Install missing,
        uninstall extra. ``desired`` defaults to the cloud registry, falling
        back to the local mirror when the cloud isn't configured/reachable.

        W3: the heavyweight PROVISION pass — network fetches, pip installs and
        podman starts, per app, serially. It must run in ONE worker; the
        others converge to its result via :meth:`converge_in_process` off the
        single ``apps:changed`` this publishes at the end. Callers decide who
        that one worker is (see ``src/api/app.py``'s boot path); this method
        just makes sure two of them can never overlap.

        ``sync_skill_mirrors`` (default True) fans ``skills/`` out to
        .claude/.cursor/.gemini ONCE after the pass, when it actually
        installed or upgraded something — the pass's own internal
        ``install()`` calls always pass ``sync_skill_mirrors=False`` so N
        converged apps don't each redo the same mirror copy. This is what
        makes the single-app ``POST /api/apps/{slug}/update`` route (which
        goes through this method, not ``install()`` directly) refresh the
        mirrors in-request. Boot (``reconcile_on_boot``) and the periodic
        convergence watchdog pass ``False`` — boot is already followed by
        ``sync_on_boot()``, and an unattended background pass has no reason
        to eagerly rewrite shared mirror dirs on its own schedule.
        """
        async with self._provisioning():
            result = await self._reconcile_provisioned(desired)
        if sync_skill_mirrors and (result.get("installed") or result.get("upgraded")):
            try:
                async with self._skill_mirror_lock:
                    await asyncio.to_thread(skills_sync.sync_all)
            except Exception:
                log.exception("apps: skill mirror fan-out failed after reconcile")
        # Design §A.2: end of EVERY reconcile pass (boot and the 900s
        # convergence tick both go through this method), outside the
        # provisioning lock this pass just released — a repair install
        # re-acquires it itself. Best-effort: an audit failure must not turn
        # a successful reconcile into a failed one.
        try:
            from src.apps.activation_audit import run_once as _run_activation_audit
            audit_result = await _run_activation_audit(self, self.runtime)
            if audit_result.get("repairs") or audit_result.get("errors"):
                result["activation_audit"] = audit_result
        except Exception:
            log.exception("apps: activation audit failed after reconcile")
        # Deploy reconciliation C2 (card 4165bf3b-9510-81f4): feed
        # aw-backend's component inventory (C1) and nudge the runners app's
        # /deploy-check pass, but only when this pass actually changed
        # something — a no-op convergence tick has nothing new to report.
        # ``reconcile_on_boot`` separately reports unconditionally on every
        # boot regardless of this condition (a boot is itself a fact worth
        # asserting). Best-effort: see component_report.py docstring.
        if result.get("installed") or result.get("upgraded"):
            try:
                from src.apps.component_report import (
                    report_components_and_trigger_check,
                )
                await report_components_and_trigger_check(self.runtime)
            except Exception:
                log.exception("apps: component self-report after reconcile failed")
        return result

    async def _reconcile_provisioned(
            self, desired: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """Arm this pass's two coalescing flags, run it, and — after ANY exit —
        leave them disarmed (``None``).

        That invariant is the whole method. It used to hold only on the happy
        path: :meth:`_reconcile_pass` armed both flags at its top and cleared
        them at its bottom, with ~140 lines and no ``try``/``finally`` in
        between. An exception or a **cancellation** escaping the middle left
        ``_pending_broadcast = False`` — which is not "nothing pending", it is
        ":meth:`_trigger_broadcast`, you are inside a pass, defer" — on that
        worker *forever*. From then on every config save that worker served
        published nothing at all, so only the worker that answered the POST
        held the new config and the other four answered from the old one until
        a restart: measured as 1-in-5 fresh reads on 2026-10-17 (card
        3fc5bf3b), with no log line and a green ``doctor``.

        Cancellation is the likely trigger, not a theoretical one:
        ``reconcile_on_boot``'s ``asyncio.wait_for(..., 1200)``
        (``src/apps/routes.py``) cancels the pass mid-flight on a boot-budget
        overrun (the 2026-10-08 incident), and a manual ``POST
        /api/apps/reconcile`` cut by the tunnel edge at 30s has Starlette
        cancel the handler. The leader self-healed — its 900s convergence
        watchdog re-runs ``reconcile()``, which re-arms and re-flushes — which
        is exactly why this looked like an app bug: the boot provisioner (a
        different worker by design) stayed wedged and nothing said so.

        The flush order in the ``finally`` is load-bearing. Reset both flags
        FIRST, so an exception from the flush itself cannot re-wedge them; and
        skip the flush entirely under cancellation, because an ``await`` in a
        cancelled task re-raises immediately — attempting it before the reset
        would leave the wedge in place. Convergence a cancelled pass owes is
        the convergence watchdog's job, not this method's.
        """
        # Coalesce every gateway reload this pass would trigger into one at
        # the end (see _pending_gateway_reload). Set even on the error paths
        # inside the pass — an app that failed halfway may still have written
        # its mcp.json before failing.
        self._pending_gateway_reload = False
        # Same for the W3 apps:changed fan-out: one publish for the pass, not
        # one per app (see _trigger_broadcast).
        self._pending_broadcast = False
        cancelled = False
        try:
            return await self._reconcile_pass(desired)
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            # None on the happy path (the pass flushed and disarmed them
            # itself), so this is a no-op there rather than a second publish.
            wanted_reload = bool(self._pending_gateway_reload)
            self._pending_gateway_reload = None
            wanted_broadcast = bool(self._pending_broadcast)
            self._pending_broadcast = None
            if not cancelled and (wanted_reload or wanted_broadcast):
                log.warning("apps: reconcile pass did not finish — flushing its "
                            "pending effects anyway (gateway_reload=%s broadcast=%s)",
                            wanted_reload, wanted_broadcast)
                if wanted_reload:
                    try:
                        await self._trigger_gateway_reload()
                    except Exception:  # noqa: BLE001 — must not mask the real error
                        log.exception("apps: the post-failure gateway reload raised")
                if wanted_broadcast:
                    try:
                        await self._trigger_broadcast("reconcile")
                    except Exception:  # noqa: BLE001 — same
                        log.exception("apps: the post-failure apps:changed publish raised")

    async def _resolve_desired_active(
            self, desired: list[dict[str, Any]] | None = None,
    ) -> tuple[dict[str, "AppSpec"], str]:
        """``(desired_active, source)`` — the cloud-or-local resolution a
        reconcile pass starts from.

        Factored out so the activation audit's I1 check (design §A.2) reads
        the IDENTICAL desired set a reconcile pass would, rather than a
        second computation that could drift from it — ``desired`` lets a
        caller (only ``_reconcile_pass`` does) supply already-fetched rows
        instead of re-resolving.
        """
        source = "provided"
        if desired is None:
            if self.cloud.configured:
                try:
                    desired = await asyncio.to_thread(self.cloud.list_desired)
                    source = "cloud"
                except Exception:
                    log.exception("apps: reconcile could not read the cloud registry; "
                                  "falling back to the local mirror")
                    desired = await asyncio.to_thread(self.local.list)
                    source = "local-fallback"
            else:
                desired = await asyncio.to_thread(self.local.list)
                source = "local"

        specs = [AppSpec.from_row(r) for r in desired]
        desired_active = {s.app_id: s for s in specs if s.state != "disabled"}
        return desired_active, source

    async def _reconcile_pass(
            self, desired: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """One reconcile pass. Only ever called by :meth:`_reconcile_provisioned`,
        which owns arming and disarming the two coalescing flags this body
        relies on — do not call it directly, and do not arm them here."""
        desired_active, source = await self._resolve_desired_active(desired)
        # BOOT_PRIORITY first, everything else alphabetically behind it. Two
        # separate reasons, both real:
        #
        # * mcp-gateway is the entire workspace's MCP surface — every agent
        #   session is blind until that one container is up. On a cold recreate
        #   this pass is 450s+ of serial fetch/pip/podman (see
        #   ``reconcile_on_boot``'s own timeout comment in routes.py), and on
        #   2026-09-10 the gateway landed late enough in it that a human had to
        #   run ``aw-workspace-cli start mcp-gateway`` by hand 11 minutes after
        #   boot. Being first — alone, to completion, ahead of the install pool
        #   below — is worth more than sharing a slot with two other apps.
        # * The order was not merely unprioritised, it was NONDETERMINISTIC:
        #   ``LocalMirror.list`` is a plain select() with no ORDER BY and the
        #   cloud path returns whatever aw-backend's query yields, so the same
        #   workspace put mcp-gateway at a different position every boot. That
        #   is why this went unnoticed for months and then cost 11 minutes once
        #   — and why the ``app_id`` secondary key earns its place on its own,
        #   independently of the priority lane.
        #
        # NOT a general ordering mechanism, and please don't grow it into one.
        # A genuine inter-app ordering need — app A must be active before app B
        # — belongs in ``dependencies.apps`` (:meth:`_install_dependencies`),
        # which already installs dependencies first and, crucially, says so in
        # the manifest where the next reader will find it. BOOT_PRIORITY is a
        # core-owned answer to a different question: what the framework itself
        # cannot boot without.
        #
        # What this sort does and does not buy, since 2026-09-28: it fixes the
        # SUBMISSION order, which is what makes a boot reproducible and keeps
        # mcp-gateway at the head. It no longer fixes the order apps finish
        # ACTIVATING in — ``_install_missing`` runs the tail concurrently, so
        # completion order is whatever podman and GitHub answer. Any app that
        # turns out to need another one up first must declare it in
        # ``dependencies.apps``; a boot that "only works sometimes" is that
        # missing declaration surfacing, not the pool misbehaving.
        #
        # This sort also reorders the UPGRADE branch below, which is
        # uninstall-then-install — so a gateway version bump now takes the
        # gateway DOWN at the front of the pass, with every later app's
        # coalesced reload landing on a gateway that may still be re-pulling its
        # image. Not worse than today (today it happens at an arbitrary position
        # instead), but it is now deterministic, so it is worth saying out loud.
        desired_active = dict(sorted(desired_active.items(), key=_boot_order_key))
        actual_before = set(self.runtime.loaded_slugs())

        pass_started = time.monotonic()
        installed: list[str] = []
        removed: list[str] = []
        upgraded: list[str] = []
        errors: list[dict[str, str]] = []
        # Wall-clock per app, so "the boot is slow" is a number in the summary
        # and in the log line rather than an impression. Covers installs,
        # upgrades and removals — whatever this pass actually did to each app.
        durations: dict[str, float] = {}

        # Partition the desired set ONCE, up front, instead of asking
        # is_loaded() per app as the loop reaches it: the missing half is what
        # the pool below runs concurrently, and the present half stays strictly
        # sequential (its upgrade branch reads self.local.list mid-loop, which
        # would race the pooled installs' own local.upsert writes).
        missing: dict[str, AppSpec] = {}
        present: dict[str, AppSpec] = {}
        for app_id, spec in desired_active.items():
            (present if self.runtime.is_loaded(app_id) else missing)[app_id] = spec

        if self.progress is not None:
            await self.progress.begin(len(desired_active), len(present))

        # Phases 1+2: BOOT_PRIORITY serially to completion, then the rest
        # through the bounded pool.
        already_loaded, skipped_unresolvable = await self._install_missing(
            missing, installed, errors, durations)
        # Silent path #2 of design §A.1: an app partitioned as MISSING that
        # turned out already-loaded by the time its own install slot ran (a
        # concurrent peer's dependency resolution won the race). Recorded here
        # rather than left to merge invisibly into `present` below.
        already_loaded_set = set(already_loaded)
        # An app a pooled peer pulled in as ITS dependency is now loaded but was
        # partitioned as missing. Hand it to the present-side checks below —
        # that is where the old serial loop put it when it got there and found
        # it already up.
        for app_id in already_loaded:
            present[app_id] = missing[app_id]
        present = dict(sorted(present.items(), key=_boot_order_key))
        present_unchanged: list[str] = []

        # Phase 3, unchanged and still sequential: for apps present on both
        # sides, a version bump OR a trust/grant change in the registry is an
        # upgrade = uninstall + install with the new spec (config/permissions
        # survive — they come from the desired row, which is left untouched).
        # Don't re-write the desired row we're converging TO.
        for app_id, spec in present.items():
            app_started = time.monotonic()
            loaded = self.runtime.get(app_id)
            running_version = loaded.manifest.version if loaded else ""
            version_changed = bool(spec.version) and spec.version != running_version
            # `signed` flips when the cloud re-derives it from marketplace-
            # catalog membership (ADR Decision 4); granted_permissions can
            # change independently too (a consent-screen re-grant, or a
            # trust flip re-deriving the effective set — see
            # routes/app_installs.py's upsert_install). Neither used to be
            # detected here, so a currently-loaded app kept running with a
            # stale grant until something else forced a version bump.
            #
            # Compare against the grant a real install would actually
            # PRODUCE from `spec`, not the raw stored value — `loaded.
            # granted_permissions` is always that produced/effective set
            # (runtime.load's own return), but `spec.granted_permissions`
            # is whatever the cloud desired-row last had written to it, and
            # every automatic reconcile pass below calls install() with
            # write_cloud=False, so a correction computed during install
            # (e.g. runtime._load_container force-adding `containers:manage`
            # back into the grant for a tier=container app regardless of
            # `signed`, since F8 signing isn't wired up — see its own
            # comment) never makes it back to the cloud to compare against
            # next time. Without normalizing here first, that permanent gap
            # between "stored desired" and "actually effective" read as a
            # trust change on EVERY pass, forever — uninstalling and
            # reinstalling the app (and, for tier=container, its sidecars)
            # every ~30-40s, recomputing the exact same corrected grant each
            # time and never converging. Confirmed live on aw-app-crispal,
            # 2026-09-28.
            expected_granted, _ = filter_grants(spec.granted_permissions, signed=spec.signed)
            if loaded and loaded.manifest.tier == "container":
                expected_granted = list(dict.fromkeys(expected_granted + ["containers:manage"]))
            trust_changed = bool(loaded) and (
                loaded.signed != spec.signed
                or set(loaded.granted_permissions) != set(expected_granted)
            )
            if version_changed or trust_changed:
                # What we would put back. Read BEFORE the uninstall, which
                # forgets the row. NOTE this does NOT skip a re-fetch: below,
                # `previous.package_dir` is set, but `_resolve_package_dir`
                # checks `spec.repo` first, and `previous.repo` is always
                # populated from the local mirror row — so `install(previous)`
                # re-fetches over the network at the previous `ref` every
                # time. If the network can't serve that ref — the exact
                # moment a rollback is needed most — this "rollback" fails
                # too. `package_dir` is carried here but currently unused;
                # making it actually skip the re-fetch needs a dedicated
                # resolve path, not a priority-order change to
                # `_resolve_package_dir` (that method's callers, e.g. a
                # normal install, must always re-fetch to pick up updates
                # even when a stale `package_dir` already exists on disk).
                previous_row = next(
                    (r for r in await asyncio.to_thread(self.local.list)
                     if r.get("app_id") == app_id), None)
                previous = AppSpec.from_row(previous_row) if previous_row else None
                if previous is not None and loaded and loaded.package_dir:
                    previous.package_dir = loaded.package_dir
                try:
                    # remove_repo=False: an upgrade must not delete the
                    # running version's tree before the new one has actually
                    # landed. install() below fetches straight into this same
                    # `dest`; thanks to fetch_app_repo's atomic rename-swap
                    # (fixed together with this comment, 2026-08-19), a fetch
                    # failure now leaves `dest` untouched instead of gone.
                    await self.uninstall(app_id, write_cloud=False,
                                         purge_secrets=False, remove_repo=False)
                    # sync_skill_mirrors=False: this pass fans skill mirrors
                    # out once at its own level (see reconcile()), not once
                    # per upgraded app.
                    await self.install(spec, write_cloud=False, sync_skill_mirrors=False)
                    upgraded.append(app_id)
                except Exception as e:  # noqa: BLE001
                    log.exception("apps: reconcile failed to upgrade %s", app_id)
                    errors.append({"app_id": app_id, "action": "upgrade", "error": str(e)})
                    # An upgrade is uninstall + install, so a failed install
                    # leaves the app DOWN — not on its previous version, which
                    # is what "the update failed" sounds like it means. Put the
                    # old one back. Still re-fetches (see the note above), so
                    # this is genuinely best-effort: if the network can't
                    # serve `previous`'s ref either, this also fails — but
                    # remove_repo=False means the pre-upgrade tree was never
                    # deleted, so nothing is lost even when both attempts do.
                    if previous is not None and previous.package_dir:
                        try:
                            await self.install(previous, write_cloud=False,
                                              sync_skill_mirrors=False)
                            log.warning("apps: %s rolled back to %s after a failed "
                                        "upgrade", app_id, running_version or "?")
                            errors[-1]["rolled_back_to"] = running_version or "?"
                        except Exception:
                            log.exception("apps: %s could not be rolled back and is "
                                          "now DOWN", app_id)
                durations[app_id] = round(time.monotonic() - app_started, 1)
            elif app_id not in already_loaded_set:
                # Silent path #1 of design §A.1: an app that was already
                # loaded before this pass started (or settled into `present`
                # above with no version/trust change) is touched by NOTHING
                # else in this loop and used to vanish from the summary
                # entirely. `already_loaded_set` apps are excluded — they
                # already have their own disposition (`skipped_already_loaded`
                # below) and must not double-count.
                present_unchanged.append(app_id)

        # uninstall extra (loaded but not desired) — converge actual to desired;
        # leave the (absent) desired row alone.
        protected = self._loaded_dependency_closure(set(desired_active))
        for app_id in (actual_before | set(self.runtime.loaded_slugs())) - protected:
            app_started = time.monotonic()
            try:
                await self.uninstall(app_id, write_cloud=False)
                removed.append(app_id)
            except Exception as e:  # noqa: BLE001
                log.exception("apps: reconcile failed to uninstall %s", app_id)
                errors.append({"app_id": app_id, "action": "uninstall", "error": str(e)})
            durations[app_id] = round(time.monotonic() - app_started, 1)

        # Fire the single coalesced reload. Clearing the flag FIRST makes
        # _trigger_gateway_reload take its immediate path, and leaves the
        # reconciler back in "not in a pass" state even if the reload raises.
        wanted_reload = bool(self._pending_gateway_reload)
        self._pending_gateway_reload = None
        if wanted_reload:
            await self._trigger_gateway_reload()

        # Same clear-first ordering, same reason: leave the reconciler back in
        # "not in a pass" state even if the publish raises.
        wanted_broadcast = bool(self._pending_broadcast)
        self._pending_broadcast = None
        if wanted_broadcast:
            await self._trigger_broadcast("reconcile")

        # Roster sweep (design §B/§C): the backstop for every path where a
        # journal-only uninstall teardown could silently no-op (journal is
        # in-memory PER WORKER — AW_WORKSPACE_WORKERS>1 means an uninstall
        # can land on a worker that never provisioned the app). Runs here,
        # after this pass's final actual-loaded set is known, not against
        # `desired_active` — a failed install must not have its knowledge
        # dir swept out from under an app that is, in fact, still loaded
        # from a previous pass.
        swept = knowledge_mod.sweep(set(self.runtime.loaded_slugs()))
        if swept:
            log.info("apps: knowledge sweep removed orphaned namespace(s): %s", swept)

        # §A.1 total accounting (design doc): every app in `desired_active`
        # must land in exactly one explicit disposition. A violation used to
        # be invisible by construction — present_unchanged and
        # skipped_already_loaded above are what make it visible — so this is
        # the backstop for whatever disposition this pass forgets to assign
        # NEXT time the code changes, not a check expected to ever fire today.
        skipped_already_loaded = [
            {"app_id": app_id,
             "reason": "concurrent-install (already loaded by the time this "
                       "app's own install slot ran — a peer's dependency "
                       "resolution won the race)"}
            for app_id in sorted(already_loaded_set)]
        accounted = (set(installed) | set(upgraded) | set(present_unchanged)
                    | already_loaded_set | set(skipped_unresolvable)
                    | {e["app_id"] for e in errors if e.get("app_id")})
        unaccounted = sorted(set(desired_active) - accounted)
        if unaccounted:
            log.error("apps: reconcile total-accounting assertion FAILED for: %s — "
                      "see docs/design/service-supervision-activation-audit.md §A.1",
                      unaccounted)
            for app_id in unaccounted:
                errors.append({
                    "app_id": app_id, "action": "accounting",
                    "error": "no explicit disposition recorded for this pass — "
                             "total-accounting assertion failed (design §A.1)"})

        duration_s = round(time.monotonic() - pass_started, 1)
        concurrency = _reconcile_concurrency()
        result = {"source": source, "desired": sorted(desired_active),
                  "installed": installed, "upgraded": upgraded, "removed": removed,
                  "present_unchanged": present_unchanged,
                  "skipped_already_loaded": skipped_already_loaded,
                  "skipped_unresolvable": sorted(skipped_unresolvable),
                  "errors": errors, "mcp_gateway_reloaded": wanted_reload,
                  "apps_changed_published": wanted_broadcast,
                  "duration_s": duration_s, "concurrency": concurrency,
                  "app_durations_s": durations}
        # The slowest few by name, because that is the actionable half of a slow
        # boot — the full per-app map is in the summary for anyone who wants it.
        slowest = sorted(durations.items(), key=lambda kv: -kv[1])[:5]
        log.info("apps: reconciled (%s) in %.1fs at concurrency=%d — installed=%s "
                 "upgraded=%s removed=%s errors=%d mcp_reload=%s slowest=%s",
                 source, duration_s, concurrency, installed, upgraded, removed,
                 len(errors), wanted_reload,
                 ", ".join(f"{a}={s:.1f}s" for a, s in slowest))
        return result

    async def _install_missing(self, missing: dict[str, AppSpec],
                               installed: list[str], errors: list[dict[str, str]],
                               durations: dict[str, float]) -> tuple[list[str], list[str]]:
        """Install every MISSING app of one pass: BOOT_PRIORITY serially and to
        completion first, then the rest through a bounded pool.

        Returns ``(already_loaded, skipped_unresolvable)``: ``already_loaded``
        is the app_ids that turned out to be already loaded by the time their
        own task ran — a concurrent peer pulled them in as ITS dependency (see
        :meth:`_install_provisioned`'s re-check). ``skipped_unresolvable`` is
        app_ids hitting :class:`UnresolvableAppError` for at least a second
        time (see below) — the caller must still count them as accounted for
        (design §A.1) even though this pass added nothing to ``errors`` for
        them.

        Why BOOT_PRIORITY stays alone and first: mcp-gateway is the whole
        workspace's MCP surface, every agent session is blind until it is up,
        and on 2026-09-10 it landed late enough in a 450s+ serial pass that a
        human started it by hand 11 minutes into the boot. Being first is worth
        more than sharing its slot with two other apps.

        One app's failure is recorded and does not sink the pool: each task owns
        its own try/except, so ``errors`` stays per-app exactly as the serial
        loop's did.
        """
        already_loaded: list[str] = []
        skipped_unresolvable: list[str] = []

        async def install_one(app_id: str, spec: AppSpec) -> None:
            started = time.monotonic()
            ok = False
            if self.progress is not None:
                await self.progress.app_started(app_id)
            try:
                # sync_skill_mirrors=False: fanned out once at the reconcile()
                # level instead of once per installed app in this pool.
                summary = await self.install(spec, write_cloud=False,
                                             sync_skill_mirrors=False)
                self._clear_unresolvable(app_id)
                if summary.get("skipped") == "already-loaded":
                    already_loaded.append(app_id)
                else:
                    installed.append(app_id)
                ok = True
            except UnresolvableAppError as e:
                # Loud once per app_id (and recorded in errors once, so an
                # install-status caller sees it at least once), then quiet —
                # this condition does not change pass to pass, so re-raising
                # a full traceback on every ~13-minute reconcile forever is
                # pure noise (measured: 779 occurrences/app over 7 days).
                if self._note_unresolvable(app_id):
                    log.warning("apps: reconcile cannot install %s: %s", app_id, e)
                    errors.append({"app_id": app_id, "action": "install", "error": str(e)})
                else:
                    skipped_unresolvable.append(app_id)
            except Exception as e:  # noqa: BLE001 — one bad app must not block the rest
                log.exception("apps: reconcile failed to install %s", app_id)
                errors.append({"app_id": app_id, "action": "install", "error": str(e)})
            finally:
                durations[app_id] = round(time.monotonic() - started, 1)
                if self.progress is not None:
                    await self.progress.app_finished(app_id, ok)

        # `missing` is already sorted BOOT_PRIORITY-first, so this just splits
        # that order in two without re-deriving it.
        priority = [a for a in missing if a in BOOT_PRIORITY]
        rest = [a for a in missing if a not in BOOT_PRIORITY]

        for app_id in priority:
            await install_one(app_id, missing[app_id])

        concurrency = _reconcile_concurrency()
        if concurrency <= 1 or len(rest) <= 1:
            # The rollback switch: byte-for-byte the old serial pass — same
            # submission order, same completion order, no tasks, no semaphore.
            for app_id in rest:
                await install_one(app_id, missing[app_id])
            return already_loaded, skipped_unresolvable

        sem = asyncio.Semaphore(concurrency)

        async def guarded(app_id: str) -> None:
            async with sem:
                await install_one(app_id, missing[app_id])

        log.info("apps: installing %d app(s) at concurrency=%d (after %d priority app(s))",
                 len(rest), concurrency, len(priority))
        # gather, not as_completed: install_one swallows its own exceptions, so
        # there is nothing here to propagate and nothing to cancel — this is
        # purely "wait for the pool to drain".
        await asyncio.gather(*(guarded(app_id) for app_id in rest))
        return already_loaded, skipped_unresolvable
