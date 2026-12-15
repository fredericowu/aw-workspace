"""Marketplace operations layer: plan, guards, apply, audit.

One place for the rules every install/update path shares (the legacy
``POST /api/apps/install`` / ``/update`` routes, ``/api/marketplace/plan`` +
``/operations``, and the MCP tools built on top of them). Before this module
the install and update bodies were closures inside ``register_app_routes``;
the comments carried across here each record an incident, so the bodies were
MOVED, not rewritten.

* :func:`plan` is pure: it reads the runtime and the catalog and writes nothing.
* :func:`start_install` / :func:`start_update` run the existing background job.
* :class:`MarketplaceOperation` rows are the audit log and the durable job
  status (``InstallJobs`` is in-memory with a 15-minute Redis mirror and is
  lost on a core restart, which is exactly when a caller asks "what happened").

Nothing here restarts core or the gateway and nothing takes a credential.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import time
import types
import uuid
from typing import Any, Callable

import anyio
from sqlalchemy.exc import IntegrityError
from sqlmodel import select

from src.api.db import get_session
from src.api.models import MarketplaceOperation
from src.apps import catalog as catalog_mod
from src.apps.manifest import ManifestError

log = logging.getLogger(__name__)

#: Apps no agent-initiated flow may remove; kept here so slice 3 shares the list.
PROTECTED_APPS = frozenset({"mcp-gateway", "agents-platform-runners"})

#: Hazards that force a plan token and a detached (no-wait) apply.
DETACH_HAZARDS = frozenset({"gateway_restart", "run_host_reload"})

PLAN_TOKEN_TTL_S = 600

ACTIONS = ("install", "update")

# Operation statuses.
RUNNING = "running"
SUCCEEDED = "succeeded"
FAILED = "failed"
NOOP = "noop"
INTERRUPTED = "interrupted"
SUCCEEDED_UNOBSERVED = "succeeded_unobserved"
SCHEDULED = "scheduled"
ACTIVE_STATUSES = (RUNNING, SCHEDULED)


# --- plan token --------------------------------------------------------------


def _token_key() -> bytes:
    from src.api.workspace_api_key import get_workspace_api_key  # lazy: avoids import cycle

    return (get_workspace_api_key() or "").encode()


def _token_body(action: str, app_id: str, from_version: str, to_version: str,
                expires_at: int) -> bytes:
    return json.dumps([action, app_id, from_version, to_version, expires_at],
                      separators=(",", ":")).encode()


def sign_plan(action: str, app_id: str, from_version: str, to_version: str,
              *, now: float | None = None) -> tuple[str, int]:
    """Stateless HMAC token over the plan's identity, 10 min lifetime.

    Stateless so it verifies on any worker. Returns ``(token, expires_at)``.
    """
    expires_at = int((now if now is not None else time.time()) + PLAN_TOKEN_TTL_S)
    sig = hmac.new(_token_key(), _token_body(action, app_id, from_version, to_version,
                                              expires_at), hashlib.sha256).hexdigest()
    return f"{expires_at}.{sig}", expires_at


def verify_plan_token(token: str | None, action: str, app_id: str, from_version: str,
                      to_version: str, *, now: float | None = None) -> str | None:
    """None when valid, else the refusal code (``plan_token_required`` /
    ``plan_token_invalid`` / ``plan_token_expired``)."""
    if not token:
        return "plan_token_required"
    if not isinstance(token, str) or not token.isascii():
        return "plan_token_invalid"
    try:
        exp_s, sig = token.split(".", 1)
        expires_at = int(exp_s)
    except ValueError:
        return "plan_token_invalid"
    want = hmac.new(_token_key(), _token_body(action, app_id, from_version, to_version,
                                               expires_at), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, want):
        return "plan_token_invalid"
    if (now if now is not None else time.time()) > expires_at:
        return "plan_token_expired"
    return None


# --- planner -----------------------------------------------------------------


def _catalog_entry(catalog: dict, app_id: str) -> dict | None:
    return next((a for a in catalog.get("apps", [])
                 if (a.get("id") or a.get("slug")) == app_id), None)


def _required_dep_ids(entry: dict) -> list[str]:
    """Required ``dependencies.apps`` ids (same rule as ``Reconciler``)."""
    ids = []
    for raw in ((entry.get("dependencies") or {}).get("apps") or []):
        if isinstance(raw, str):
            dep_id, required = raw.strip(), True
        elif isinstance(raw, dict):
            dep_id = str(raw.get("id") or "").strip()
            required = raw.get("required", True) is not False and raw.get("optional") is not True
        else:
            continue
        if dep_id and required:
            ids.append(dep_id)
    return ids


def _dependents(runtime, app_id: str) -> list[str]:
    """Installed apps that require ``app_id``, from LOADED manifests only (an
    app that failed to load has no manifest to read, so it is not listed)."""
    from src.apps.reconciler import Reconciler

    out = []
    for slug in runtime.loaded_slugs():
        loaded = runtime.get(slug)
        if loaded is None or slug == app_id:
            continue
        try:
            deps = Reconciler._required_app_dependencies(loaded.manifest)
        except ValueError:
            continue
        if any(d.get("id") == app_id for d in deps):
            out.append(slug)
    return sorted(out)


def _manifest_refusals(entry: dict) -> list[dict]:
    """Refuse at PLAN time what the install would refuse mid-way: an update is
    uninstall + install, and a refused install leaves the app down."""
    from src.apps.manifest import validate_manifest

    repo = entry.get("repo")
    if not repo:
        return []
    data = catalog_mod._fetch_app_manifest(
        repo, entry.get("ref") or "master", source_id=entry.get("_source_id") or "")
    if data is None:
        return []
    try:
        validate_manifest(data)
    except ManifestError as e:
        msg = str(e)
        code = "core_too_old" if "needs aw-workspace" in msg else "invalid_manifest"
        refusal = {"code": code, "message": msg}
        if code == "core_too_old":
            refusal["restart_required"] = True
            refusal["next"] = ("update the workspace first (update_workspace, skill "
                               "aw-workspace-restart); this tool never restarts core")
        return [refusal]
    return []


def _is_sideloaded(loaded) -> bool:
    """Installed from a package dir outside the apps root (``sideload``)."""
    from src.apps.fetch import apps_root

    pkg = os.path.realpath(getattr(loaded, "package_dir", "") or "")
    root = os.path.realpath(apps_root())
    return bool(pkg) and not (pkg == root or pkg.startswith(root + os.sep))


def plan(action: str, app_id: str, *, runtime, catalog: dict | None = None,
         check_manifest: bool = True) -> dict[str, Any]:
    """Pure plan for ``install`` / ``update`` of ``app_id``. Blocking (may fetch
    the target manifest): call via ``asyncio.to_thread`` / ``anyio``."""
    if action not in ACTIONS:
        raise ValueError(f"unknown action {action!r}")
    catalog = catalog if catalog is not None else catalog_mod.get_catalog(True)
    entry = _catalog_entry(catalog, app_id)
    loaded = runtime.get(app_id)
    from_version = loaded.manifest.version if loaded is not None else ""
    to_version = (entry or {}).get("version") or ""
    refusals: list[dict] = []
    hazards: list[str] = []
    effect = action

    if entry is None:
        refusals.append({"code": "not_in_catalog",
                         "message": f"{app_id} is not in any configured marketplace source"})
    if action == "install" and loaded is not None:
        effect = "noop" if (not to_version or to_version == from_version) else "installed"
        if effect == "installed":
            refusals.append({"code": "already_installed",
                             "message": f"{app_id} {from_version} is installed; use update"})
    if action == "update":
        if loaded is None:
            refusals.append({"code": "not_installed", "message": f"{app_id} is not installed"})
        elif entry is not None:
            trust_stale = loaded.signed != catalog_mod.is_marketplace_app(app_id, entry.get("repo"))
            if to_version and to_version == from_version and not trust_stale:
                effect = "noop"
            else:
                effect = "upgrade"
    if entry is not None and effect not in ("noop",) and not refusals and check_manifest:
        refusals.extend(_manifest_refusals(entry))

    if app_id == "mcp-gateway" and effect != "noop":
        hazards.append("gateway_restart")
    if app_id == "agents-platform-runners" and effect != "noop":
        hazards.append("run_host_reload")
    if loaded is not None and effect != "noop" and _is_sideloaded(loaded):
        hazards.append("sideloaded_install")
    tier = getattr(getattr(loaded, "manifest", None), "tier", None)
    if tier == "container" and effect != "noop":
        hazards.append("container_recreate")
    if loaded is not None and effect != "noop" and (loaded.manifest.contributes or {}).get("mcp"):
        hazards.append("tools_stale_until_new_session")

    deps_to_install = [d for d in _required_dep_ids(entry or {}) if not runtime.is_loaded(d)]
    token = expires_at = None
    if not refusals:
        token, expires_at = sign_plan(action, app_id, from_version, to_version)
    return {
        "action": action,
        "app_id": app_id,
        "from_version": from_version,
        "to_version": to_version,
        "effect": effect,
        "dependencies_to_install": deps_to_install,
        "dependents": _dependents(runtime, app_id),
        "hazards": hazards,
        "refusals": refusals,
        "detach": bool(DETACH_HAZARDS.intersection(hazards)),
        "token_required": bool(hazards) and effect != "noop",
        "plan_token": token,
        "expires_at": expires_at,
    }


# --- operation rows ----------------------------------------------------------


def _now() -> float:
    return time.time()


class OperationConflict(Exception):
    """Another operation for this app is already running (the winner's id)."""

    def __init__(self, operation_id: str | None):
        super().__init__(operation_id)
        self.operation_id = operation_id


def _insert_operation(row: MarketplaceOperation) -> str:
    operation_id = row.id  # read before commit: commit expires the instance
    with get_session() as session:
        session.add(row)
        session.commit()
    return operation_id


def create_operation(action: str, app_id: str, *, requested_by: str, plan_json: dict | None = None,
                     from_version: str = "", to_version: str = "", status: str = RUNNING,
                     caller: dict | None = None, error: str | None = None,
                     runtime=None, is_live: Callable[[str], bool] | None = None) -> str:
    """Blocking. Returns the new operation id.

    An ACTIVE row is also the per-app reservation: a partial unique index
    (one active operation per app) makes the insert the atomic cross-worker
    guard, so two racing requests cannot both start a job. The loser gets
    :class:`OperationConflict` carrying the winner's id. A winner whose job is
    gone (core restarted) is resolved first and the insert retried once.
    """
    caller = caller or {}
    active = status in ACTIVE_STATUSES

    def _row() -> MarketplaceOperation:
        return MarketplaceOperation(
            id=uuid.uuid4().hex, action=action, app_id=app_id, status=status,
            from_version=from_version, to_version=to_version, requested_by=requested_by,
            caller_run_id=caller.get("run_id") or "", caller_agent=caller.get("agent") or "",
            caller_session_id=caller.get("session_id") or "",
            plan=plan_json or {}, hazards=list((plan_json or {}).get("hazards") or []),
            error=error, started_at=_now(),
            finished_at=None if active else _now())

    try:
        return _insert_operation(_row())
    except IntegrityError:
        if not active:
            raise
    winner = active_operation(app_id)
    if winner is not None and runtime is not None and is_live is not None:
        winner = _resolve_row(winner, runtime=runtime, is_live=is_live)
    if winner is not None and winner["status"] in ACTIVE_STATUSES:
        raise OperationConflict(winner["id"])
    try:
        return _insert_operation(_row())
    except IntegrityError:
        raise OperationConflict((active_operation(app_id) or {}).get("id")) from None


def finish_operation(operation_id: str, status: str, *, error: str | None = None,
                     loaded_version: str | None = None) -> None:
    """Blocking. Idempotent: a finished row is never rewritten."""
    with get_session() as session:
        row = session.get(MarketplaceOperation, operation_id)
        if row is None or row.status not in ACTIVE_STATUSES:
            return
        row.status = status
        row.error = error
        row.finished_at = _now()
        if loaded_version is not None:
            row.plan = {**(row.plan or {}), "loaded_version": loaded_version}
        session.add(row)
        session.commit()


def _row_dict(row: MarketplaceOperation) -> dict[str, Any]:
    return {c: getattr(row, c) for c in (
        "id", "action", "app_id", "status", "from_version", "to_version", "requested_by",
        "caller_run_id", "caller_agent", "caller_session_id", "plan", "hazards", "error",
        "started_at", "finished_at")}


def resolve_status(row: MarketplaceOperation, *, runtime, jobs_active: bool) -> str:
    """A running row with no live job is resolved from the truth on read: the
    app loaded at ``to_version`` is ``succeeded_unobserved``, anything else
    ``interrupted``. It is never left ``running``."""
    if row.status not in ACTIVE_STATUSES or jobs_active:
        return row.status
    loaded = runtime.get(row.app_id)
    if loaded is not None and row.to_version and loaded.manifest.version == row.to_version:
        return SUCCEEDED_UNOBSERVED
    return INTERRUPTED


_LOST_JOB_ERROR = "core restarted or job lost before the result was observed"


def make_live_checker(jobs, loop) -> Callable[[str], bool]:
    """Sync liveness probe for worker threads: asks the SHARED job tracker (any
    worker's job counts), not this process's dict. Must be called from a thread
    other than ``loop``'s, i.e. from inside ``asyncio.to_thread``."""
    def _live(app_id: str) -> bool:
        return asyncio.run_coroutine_threadsafe(jobs.is_installing_shared(app_id), loop).result(10)
    return _live


def _resolve_row(out: dict, *, runtime, is_live: Callable[[str], bool]) -> dict:
    """Resolve an ACTIVE row from the truth and persist a terminal result."""
    if out["status"] not in ACTIVE_STATUSES:
        return out
    row = types.SimpleNamespace(status=out["status"], app_id=out["app_id"],
                                to_version=out["to_version"])
    status = resolve_status(row, runtime=runtime, jobs_active=is_live(out["app_id"]))
    if status != out["status"]:
        finish_operation(out["id"], status, error=None if status == SUCCEEDED_UNOBSERVED
                         else _LOST_JOB_ERROR)
        out = {**out, "status": status}
    return out


def get_operation(operation_id: str, *, runtime, is_live: Callable[[str], bool]) -> dict | None:
    """Blocking (DB). ``is_live`` is the shared-tracker probe."""
    with get_session() as session:
        row = session.get(MarketplaceOperation, operation_id)
        if row is None:
            return None
        out = _row_dict(row)
    return _resolve_row(out, runtime=runtime, is_live=is_live)


def list_operations(app_id: str | None = None, limit: int = 50, *, runtime=None,
                    is_live: Callable[[str], bool] | None = None) -> list[dict]:
    with get_session() as session:
        stmt = select(MarketplaceOperation).order_by(
            MarketplaceOperation.started_at.desc()).limit(max(1, min(limit, 200)))
        if app_id:
            stmt = stmt.where(MarketplaceOperation.app_id == app_id)
        rows = [_row_dict(r) for r in session.exec(stmt).all()]
    if runtime is None or is_live is None:
        return rows
    return [_resolve_row(r, runtime=runtime, is_live=is_live) for r in rows]


def active_operation(app_id: str) -> dict | None:
    with get_session() as session:
        row = session.exec(select(MarketplaceOperation).where(
            MarketplaceOperation.app_id == app_id,
            MarketplaceOperation.status.in_(ACTIVE_STATUSES))
            .order_by(MarketplaceOperation.started_at.desc())).first()
        return _row_dict(row) if row else None


# --- apply: the moved install / update bodies --------------------------------


async def _finalize(operation_id: str | None, app_id: str, jobs, runtime,
                    to_version: str) -> None:
    """Close the audit row from the truth: ``succeeded`` needs the loaded
    version read back from the runtime to equal ``to_version`` (when known)."""
    if not operation_id:
        return
    job = jobs.get(app_id)
    loaded = runtime.get(app_id)
    loaded_version = loaded.manifest.version if loaded is not None else ""
    if job is None or job.status == "failed":
        status, error = FAILED, (job.error if job else "job missing")
    elif (job.summary or {}).get("status") == "no-op":
        status, error = NOOP, None
    elif to_version and loaded_version != to_version:
        status, error = FAILED, (f"job reported installed but the runtime has "
                                 f"{loaded_version or 'nothing'}, expected {to_version}")
    else:
        status, error = SUCCEEDED, None
    try:
        await asyncio.to_thread(finish_operation, operation_id, status, error=error,
                                loaded_version=loaded_version)
    except Exception:  # noqa: BLE001 — audit write must not break the job
        log.exception("marketplace: could not close operation %s", operation_id)


def start_install(spec, *, reconciler, jobs, runtime, write_cloud: bool = True,
                  operation_id: str | None = None, delay_s: float = 0.0):
    """Start the background install job for ``spec`` (body moved verbatim from
    ``POST /api/apps/install``). Returns the :class:`InstallJob`."""
    app_id = spec.app_id
    job = jobs.start(app_id)

    async def _run_install() -> None:
        if delay_s:
            await asyncio.sleep(delay_s)
        try:
            summary = await reconciler.install(spec, write_cloud=write_cloud)
            jobs.mark_installed(app_id, summary)
        except ManifestError as e:
            log.warning("apps: install failed for %s: %s", app_id, e)
            jobs.mark_failed(app_id, f"invalid manifest: {e}")
        except Exception as e:  # noqa: BLE001 — surfaced via the status endpoint
            log.exception("apps: install failed for %s", app_id)
            jobs.mark_failed(app_id, f"install failed: {e}")
        await _finalize(operation_id, app_id, jobs, runtime, spec.version)

    job.task = asyncio.create_task(_run_install())
    return job


def start_update(slug: str, loaded, *, runtime, reconciler, jobs,
                 operation_id: str | None = None, delay_s: float = 0.0,
                 approved_version: str | None = None):
    """Start the background update job (body moved verbatim from
    ``POST /api/apps/{slug}/update``). Returns the :class:`InstallJob`."""
    from src.apps.reconciler import AppSpec

    job = jobs.start(slug)
    expected_version = ""

    async def _run_update() -> None:
        nonlocal expected_version
        if delay_s:
            await asyncio.sleep(delay_s)
        try:
            catalog_data = await anyio.to_thread.run_sync(catalog_mod.get_catalog, True)
            catalog_entry = next(
                (a for a in catalog_data.get("apps", [])
                 if (a.get("id") or a.get("slug")) == slug),
                None,
            )
            if catalog_entry is None:
                jobs.mark_failed(slug, f"{slug} not found in catalog")
                return

            catalog_version = catalog_entry.get("version") or ""
            catalog_repo = catalog_entry.get("repo")
            expected_version = catalog_version
            # The plan the caller approved named ONE target. This job re-reads
            # the catalog (after a possible detach delay), so refuse to move to
            # anything else BEFORE touching desired state.
            if approved_version is not None and catalog_version != approved_version:
                expected_version = approved_version
                jobs.mark_failed(
                    slug, f"plan_stale: catalog moved from {approved_version!r} to "
                          f"{catalog_version!r} after the plan was approved; re-plan")
                return

            # Same version is NOT automatically nothing to do: the install
            # can still be at the wrong TRUST level, and trust decides
            # whether high-risk capabilities (`ui:code` above all) were
            # granted. A side-loaded app carries the version its manifest
            # declares, so side-loading the very version the catalog
            # publishes — the normal end of a dev loop, since CI bumped
            # the manifest — lands exactly here, and short-circuiting left
            # the app unsigned with no way to update out of it.
            trust_is_stale = loaded.signed != catalog_mod.is_marketplace_app(slug, catalog_repo)
            if catalog_version and catalog_version == loaded.manifest.version \
                    and not trust_is_stale:
                # This no-op return skips reconcile()/runtime.load() entirely, the
                # only place that otherwise calls _register_knowledge — so an app
                # whose contributes.knowledge mirror never ran (e.g. it only
                # started existing on the boot activation pass, not here) stays
                # unmirrored forever if it's already at the catalog version.
                # Hash-gated, so re-running it here on an already-synced app is a
                # free no-op.
                runtime._register_knowledge(loaded)
                jobs.mark_installed(
                    slug,
                    {"app_id": slug, "status": "no-op", "version": loaded.manifest.version},
                )
                return

            spec = AppSpec(
                app_id=slug,
                version=catalog_version,
                repo=catalog_repo,
                ref=catalog_entry.get("ref") or "HEAD",
                granted_permissions=loaded.granted_permissions,
                config=loaded.config,
                # DERIVED from the catalog entry we just resolved, exactly
                # like the install route — NOT carried over from the
                # install this one replaces.
                #
                # It used to be `signed=loaded.signed`, which made trust
                # sticky: an app that was ever installed unsigned stayed
                # unsigned through every future update, because this is
                # the only path that rewrites the spec. Side-loading is
                # the normal way to test an app change (`aw-workspace-cli
                # sideload`, unsigned by construction — no repo, so
                # `is_marketplace_app` is false), so the whole dev loop
                # ended in an app permanently missing `ui:code`: no window
                # body, no nav row, no titlebar actions, while the chrome
                # still drew. The only escape was a full uninstall +
                # install, which also wipes the app's config. Hit for real
                # on `tasks`, 2026-08-13.
                #
                # We are updating TO a catalog version here — the app is
                # about to be re-fetched from `catalog_repo` — so catalog
                # membership is the right question to ask, and asking it
                # again is what makes trust self-healing.
                signed=catalog_mod.is_marketplace_app(slug, catalog_repo),
            )
            if reconciler.cloud.configured:
                try:
                    reconciler.cloud.put_desired(
                        slug, version=spec.version, repo=spec.repo, ref=spec.ref,
                        granted_permissions=spec.granted_permissions, config=spec.config,
                        signed=spec.signed)
                except Exception:
                    log.exception("apps: update of %s did not reach the cloud registry", slug)
            await asyncio.to_thread(reconciler.local.upsert, spec, loaded.package_dir)

            summary = await reconciler.reconcile()
            for error in summary.get("errors", []):
                if error.get("app_id") == slug:
                    jobs.mark_failed(slug, f"update failed: {error.get('error')}")
                    return
            jobs.mark_installed(slug, summary)
        except Exception as e:  # noqa: BLE001 — surfaced via the status endpoint
            log.exception("apps: update failed for %s", slug)
            jobs.mark_failed(slug, f"update failed: {e}")
        finally:
            await _finalize(operation_id, slug, jobs, runtime, expected_version)

    job.task = asyncio.create_task(_run_update())
    return job
