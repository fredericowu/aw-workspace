"""User-managed marketplace sources — the private-marketplace surface.

Until now the set of marketplaces the catalog merged came from one env var
(``AW_MARKETPLACE_SOURCES``, see ``src/apps/catalog.py``) and every source
was assumed public. Two things that couldn't do:

* **A user can't change it.** Editing the env var means recreating the
  container — an ops action, not something the owner of a workspace does
  from Settings.
* **Private marketplaces need credentials**, and there was only ever one
  global token (``AW_APP_GIT_TOKEN``) shared by every source.

This module owns the registry (one Postgres row per source — see
``models.MarketplaceSource``) and the REST surface Settings → Marketplace
drives. ``src/apps/catalog.py`` reads it and does the fetching.

Credentials
-----------

The token never touches the ``marketplace_sources`` table. It's written to
the workspace secret store (Fernet-encrypted at rest) under the reserved
namespace ``_marketplace``, keyed by the source id, and is **never** echoed
back by any route — the API reports ``has_credential: true/false`` and
nothing more. A source row carries only ``auth_type`` and ``auth_host``.

``auth_host`` exists because of a concrete attack. With one global token
attached to every configured source, a user who adds
``https://evil.example/apps.json`` as a marketplace has just sent their
GitHub PAT to that host in an ``Authorization`` header. Binding the
credential to a host and refusing to attach it to a request for any other
host is the fix (``credential_for()`` below), and it keeps holding across
redirects because the check is re-run per request URL rather than once at
config time.

Reserved namespace note: ``_marketplace`` is not a valid app slug (app ids
are validated against a slug pattern and can't start with ``_``), so this
can never collide with a real app's secret namespace.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from typing import Any
from urllib.parse import urlsplit

from fastapi import Body, Depends, FastAPI, HTTPException, Request
from sqlmodel import select

from src.api.db import get_session
from src.api.identity import require_identity
from src.api.models import MarketplaceSource
from src.apps import paths
from src.apps.secret_store import SecretStore

log = logging.getLogger(__name__)

# Reserved secret-store namespace for marketplace credentials (see docstring).
SECRETS_NS = "_marketplace"

# Local mirror of the row metadata (never the credential — that's already
# durable via SecretStore, see reconcile_sources_on_boot below), written to
# the same host-mounted home dir every other durable-by-design piece of
# workspace state uses (secret_store.py, catalog.py's on-disk catalog
# cache). marketplace_sources is otherwise pure single-Postgres-row state
# with no cloud mirror (unlike app_installs, see src/apps/reconciler.py) —
# a lost/reset Postgres loses every private-marketplace registration with
# no way back, even though the credential it needs survives right next to
# it. Incident 2026-09-02: exactly this happened to the "tekflox-private"
# source (Crispal's private catalog + GHCR image), and recovering it took
# manually decrypting the surviving secret-store blob and re-POSTing it.
_MIRROR_FILENAME = "marketplace_sources.json"

ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
OWNER_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+(@[^\s]+)?$")

AUTH_TYPES = ("none", "github_pat", "bearer")

_secrets = SecretStore()


class SourceError(ValueError):
    """Invalid marketplace-source input — surfaced as a 400 by the routes."""


# --- helpers -----------------------------------------------------------------


def host_of(url: str) -> str:
    """Host of a source spec. ``owner/repo`` implies github.com."""
    if url.startswith("http://") or url.startswith("https://"):
        return (urlsplit(url).hostname or "").lower()
    return "github.com"


def host_allowed(auth_host: str, request_host: str) -> bool:
    """May a credential bound to ``auth_host`` be sent to ``request_host``?

    Exact match, with one deliberate widening: GitHub splits a single logical
    credential across several hostnames — the catalog comes from
    ``raw.githubusercontent.com``, the tarball from ``api.github.com`` then
    ``codeload.github.com`` — so a token bound to ``github.com`` is usable
    across that whole family. Without this a private GitHub marketplace
    would authenticate nowhere at all.

    The widening is an explicit allowlist, never a suffix test:
    ``github.com.evil.example`` is not a GitHub host, and a credential bound
    to a non-GitHub host stays pinned to exactly that host.
    """
    auth_host = (auth_host or "").lower()
    request_host = (request_host or "").lower()
    if not auth_host or not request_host:
        return False
    if auth_host == request_host:
        return True
    return auth_host in GITHUB_HOSTS and request_host in GITHUB_HOSTS


# GitHub serves the catalog, the manifest and the tarball from different
# hostnames, none of which is a suffix of the others ("raw.githubusercontent.com"
# does NOT end in "github.com"). Membership is the only correct test.
GITHUB_HOSTS = frozenset({
    "github.com",
    "api.github.com",
    "raw.githubusercontent.com",
    "codeload.github.com",
    "objects.githubusercontent.com",
})


def validate(body: dict[str, Any], *, source_id: str | None = None) -> dict[str, Any]:
    """Validate + canonicalise a create/update payload. Raises ``SourceError``."""
    url = str(body.get("url") or "").strip()
    if not url:
        raise SourceError("url is required")
    if not (url.startswith("http://") or url.startswith("https://")):
        if not OWNER_REPO_RE.match(url):
            raise SourceError(
                f"url must be 'owner/repo', 'owner/repo@ref', or a full http(s) "
                f"URL to the catalog JSON (got {url!r})"
            )

    sid = str(source_id or body.get("id") or "").strip().lower()
    if not sid:
        # Derive a stable id from the spec: "fredericowu/aw-marketplace@master"
        # -> "tekflox-aw-marketplace".
        base = url.split("@")[0]
        if base.startswith("http"):
            base = (urlsplit(base).hostname or "source") + urlsplit(base).path
        sid = re.sub(r"[^a-z0-9]+", "-", base.lower()).strip("-") or "source"
    if not ID_RE.match(sid):
        raise SourceError(
            f"invalid id {sid!r} — lowercase letters, digits, '.', '_' or '-' "
            f"(must start with a letter or digit)"
        )

    auth_type = str(body.get("auth_type") or "none").strip()
    if auth_type not in AUTH_TYPES:
        raise SourceError(f"auth_type must be one of {', '.join(AUTH_TYPES)} (got {auth_type!r})")

    # The credential is bound to the source's own host unless the caller
    # names one explicitly (a self-hosted catalog whose tarballs live
    # elsewhere). Never left blank when auth is on — a blank host would
    # disable the binding check and re-open the exfiltration hole.
    auth_host = str(body.get("auth_host") or "").strip().lower()
    if auth_type == "none":
        auth_host = ""
    elif not auth_host:
        auth_host = host_of(url)

    priority = body.get("priority", 100)
    try:
        priority = int(priority)
    except (TypeError, ValueError) as exc:
        raise SourceError(f"priority must be an integer (got {priority!r})") from exc

    return {
        "id": sid,
        "name": str(body.get("name") or "").strip() or sid,
        "url": url,
        "enabled": bool(body.get("enabled", True)),
        "priority": priority,
        "auth_type": auth_type,
        "auth_host": auth_host,
    }


def describe(row: MarketplaceSource) -> dict[str, Any]:
    """Registry row → the API shape. Never includes the credential itself."""
    return {
        "id": row.id,
        "name": row.name,
        "url": row.url,
        "enabled": row.enabled,
        "priority": row.priority,
        "auth_type": row.auth_type,
        "auth_host": row.auth_host,
        "has_credential": _secrets.get(SECRETS_NS, row.id) is not None,
        "created_at": row.created_at,
    }


# --- durable mirror + boot recovery ------------------------------------------


def _mirror_path() -> str:
    return os.path.join(paths.workspace_home(), _MIRROR_FILENAME)


def _write_mirror() -> None:
    """Snapshot every source's non-secret fields to the local mirror file.

    Best-effort: a write failure (e.g. read-only disk) must never break the
    request that triggered it — the mirror is a recovery aid, not the
    primary store. Called after every successful upsert/delete so the file
    is always at most one request stale.
    """
    try:
        rows = [describe(r) for r in list_sources()]
        for row in rows:
            row.pop("has_credential", None)  # derived, not stored
        with open(_mirror_path(), "w", encoding="utf-8") as f:
            json.dump({"sources": rows}, f, indent=2)
    except OSError:
        log.exception("marketplace: failed to write local source mirror")


def reconcile_sources_on_boot() -> None:
    """Restore any source the mirror file remembers but Postgres does not.

    Runs once at startup, synchronously and before the app-install
    reconciler kicks off (a private app's image pull needs its source's
    credential — see registry_credential — so this has to land first).
    Purely local (Postgres + one small file, no network), unlike the
    app-install reconciler's GitHub fetches, so there is no equivalent
    boot-latency risk to bound here.

    A mirrored source is only recreated when it can still work: either it
    never needed a credential (auth_type "none"), or the credential is
    still sitting in the secret store (it's file-backed too, so it usually
    survives a Postgres loss on its own — see the module docstring). A
    mirrored entry whose credential is ALSO gone is logged loudly instead
    of silently skipped or half-recreated with no way to authenticate.

    Idempotent per-row (each entry is only upserted if ``get_source(sid)
    is None``), which is what lets ``src/api/app.py``'s lifespan gate the
    call itself on a one-shot ``flock`` claim (W2) instead of gating here:
    at ``AW_WORKSPACE_WORKERS>1`` every worker calling this at once is
    wasteful (N redundant round-trips) but never corrupting, so the call
    site chooses "first worker through the door wins" rather than this
    function enforcing single-caller itself. (It was a Redis
    ``cooldown_acquire`` claim until 2026-10-03, where an unreachable Redis
    — the normal case — meant every worker ran it anyway.)
    """
    try:
        with open(_mirror_path(), encoding="utf-8") as f:
            mirrored = json.load(f).get("sources", [])
    except FileNotFoundError:
        return
    except (OSError, json.JSONDecodeError):
        log.exception("marketplace: local source mirror unreadable, skipping boot recovery")
        return

    restored, unrecoverable = [], []
    for entry in mirrored:
        sid = entry.get("id")
        if not sid or get_source(sid) is not None:
            continue  # already in Postgres — nothing to recover
        has_credential = entry.get("auth_type") == "none" or _secrets.get(SECRETS_NS, sid) is not None
        if not has_credential:
            unrecoverable.append(sid)
            continue
        fields = {k: v for k, v in entry.items() if k in
                  ("id", "name", "url", "enabled", "priority", "auth_type", "auth_host")}
        upsert_source(fields)  # credential=None: reuses what's already in the secret store
        restored.append(sid)

    if restored:
        log.warning(
            "marketplace: restored %d source(s) from local mirror missing in Postgres: %s",
            len(restored), restored,
        )
    if unrecoverable:
        log.error(
            "marketplace: %d source(s) in the local mirror could NOT be restored — "
            "their credential is also gone, re-add them via Settings > Marketplace: %s",
            len(unrecoverable), unrecoverable,
        )


# --- registry ----------------------------------------------------------------


def list_sources(enabled_only: bool = False) -> list[MarketplaceSource]:
    """Every configured source in merge order (priority asc, then id)."""
    with get_session() as session:
        rows = list(session.exec(select(MarketplaceSource)).all())
    if enabled_only:
        rows = [r for r in rows if r.enabled]
    return sorted(rows, key=lambda r: (r.priority, r.id))


def get_source(source_id: str) -> MarketplaceSource | None:
    with get_session() as session:
        return session.get(MarketplaceSource, source_id)


def upsert_source(entry: dict[str, Any], credential: str | None = None) -> MarketplaceSource:
    """Create or update a source. ``credential`` is written to the secret store.

    Passing ``credential=None`` on an update **keeps** any existing stored
    credential — the UI can't re-send a secret it was never allowed to read,
    so "no new token supplied" must not silently wipe the old one. Clearing
    is explicit, via ``delete_credential``.
    """
    with get_session() as session:
        row = session.get(MarketplaceSource, entry["id"])
        if row is None:
            row = MarketplaceSource(**entry, created_at=time.time())
        else:
            for key, value in entry.items():
                setattr(row, key, value)
        session.add(row)
        session.commit()
        session.refresh(row)

    if credential:
        _secrets.put(SECRETS_NS, row.id, credential)
    if row.auth_type == "none":
        # Auth turned off — don't leave an orphaned token behind.
        _secrets.delete(SECRETS_NS, row.id)

    log.info("marketplace: saved source %s (%s, auth=%s)", row.id, row.url, row.auth_type)
    _write_mirror()
    return row


def delete_source(source_id: str) -> bool:
    with get_session() as session:
        row = session.get(MarketplaceSource, source_id)
        if row is None:
            return False
        session.delete(row)
        session.commit()
    _secrets.delete(SECRETS_NS, source_id)
    log.info("marketplace: removed source %s", source_id)
    _write_mirror()
    return True


def delete_credential(source_id: str) -> bool:
    return _secrets.delete(SECRETS_NS, source_id)


def credential_for(source_id: str, url: str) -> tuple[str, str] | None:
    """The auth header to attach when fetching ``url`` for ``source_id``.

    Returns ``(header_name, header_value)`` or ``None``. Returns ``None``
    whenever ``url``'s host differs from the source's ``auth_host`` — the
    host binding described in the module docstring. The check is evaluated
    against the URL actually being requested rather than once at config
    time, so every distinct host a source causes us to contact (its catalog,
    an app's manifest, that app's tarball) is checked on its own.
    """
    row = get_source(source_id)
    if row is None or row.auth_type == "none":
        return None
    if not host_allowed(row.auth_host, host_of(url)):
        log.warning(
            "marketplace: withholding %s credential from %s — not allowed by binding to %s",
            row.id, host_of(url), row.auth_host,
        )
        return None
    token = _secrets.get(SECRETS_NS, row.id)
    if not token:
        return None
    # A GitHub PAT is sent as `token <pat>`, which raw.githubusercontent.com
    # and api.github.com both accept; a generic catalog gets plain Bearer.
    if row.auth_type == "github_pat":
        return ("Authorization", f"token {token}")
    return ("Authorization", f"Bearer {token}")


def registry_credential(registry_host: str) -> tuple[str, str] | None:
    """Username/password for pulling an app image from ``registry_host``.

    A private app published by a private marketplace also has a **private
    container image**, and ``containers.py`` pulls with no auth at all — so
    without this the app lists, installs, and then fails to start.

    Rather than invent a second credential store, this reuses the
    marketplace's own token: a GitHub PAT that can read a private repo can
    also read that org's GHCR packages (``read:packages``), so the source
    that published the app is exactly the right thing to authenticate its
    image. Only GHCR is mapped this way; any other registry returns ``None``
    until it has a credential type of its own.

    Returns ``(username, token)`` — GHCR ignores the username, but the
    docker SDK requires one.
    """
    if registry_host.lower() not in ("ghcr.io", "docker.pkg.github.com"):
        return None
    for row in list_sources(enabled_only=True):
        if row.auth_type != "github_pat":
            continue
        token = _secrets.get(SECRETS_NS, row.id)
        if token:
            return ("x-access-token", token)
    return None


# --- routes ------------------------------------------------------------------


def register_marketplace_routes(app: FastAPI) -> None:
    """Mount ``/api/marketplace/sources*`` — identity-gated like every route."""

    @app.get("/api/marketplace/sources")
    async def get_sources(identity: dict = Depends(require_identity)):
        # to_thread: list_sources() opens a SYNCHRONOUS get_session (sync
        # psycopg) and this process runs one uvicorn worker, so calling it
        # inline would block the single event loop for the DB round-trip and
        # stall every other in-flight request. Same reason on every handler
        # below. See src/api/db.py's get_session docstring.
        rows = await asyncio.to_thread(list_sources)
        return {"sources": [describe(r) for r in rows]}

    @app.post("/api/marketplace/sources")
    async def post_source(body: dict = Body(...),
                          identity: dict = Depends(require_identity)):
        try:
            entry = validate(body)
        except SourceError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        row = await asyncio.to_thread(
            upsert_source, entry, credential=body.get("credential") or None)
        _invalidate_catalog()
        return {"source": describe(row)}

    @app.put("/api/marketplace/sources/{source_id}")
    async def put_source(source_id: str, body: dict = Body(...),
                         identity: dict = Depends(require_identity)):
        if await asyncio.to_thread(get_source, source_id) is None:
            raise HTTPException(status_code=404, detail=f"no marketplace source {source_id!r}")
        try:
            entry = validate(body, source_id=source_id)
        except SourceError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        row = await asyncio.to_thread(
            upsert_source, entry, credential=body.get("credential") or None)
        _invalidate_catalog()
        return {"source": describe(row)}

    @app.delete("/api/marketplace/sources/{source_id}")
    async def del_source(source_id: str, identity: dict = Depends(require_identity)):
        if not await asyncio.to_thread(delete_source, source_id):
            raise HTTPException(status_code=404, detail=f"no marketplace source {source_id!r}")
        _invalidate_catalog()
        return {"removed": source_id}

    @app.delete("/api/marketplace/sources/{source_id}/credential")
    async def del_credential(source_id: str, identity: dict = Depends(require_identity)):
        if await asyncio.to_thread(get_source, source_id) is None:
            raise HTTPException(status_code=404, detail=f"no marketplace source {source_id!r}")
        await asyncio.to_thread(delete_credential, source_id)
        _invalidate_catalog()
        return {"cleared": source_id}

    @app.post("/api/marketplace/sources/{source_id}/test")
    async def test_source(source_id: str, identity: dict = Depends(require_identity)):
        """Fetch this one source now and report what came back.

        The point of a private marketplace is that failures are invisible
        until someone opens the Marketplace panel and sees nothing — a
        wrong/expired token looks identical to an empty catalog. This gives
        the user a direct answer at the moment they paste the token.
        """
        row = await asyncio.to_thread(get_source, source_id)
        if row is None:
            raise HTTPException(status_code=404, detail=f"no marketplace source {source_id!r}")
        from src.apps import catalog

        try:
            # Threaded for the DB read above AND for the fetch itself: this is
            # a blocking HTTP round-trip to a possibly-unreachable private
            # marketplace, i.e. exactly the kind of multi-second stall that
            # must never sit on the single event-loop thread.
            apps = await asyncio.to_thread(
                catalog.fetch_source, row.url, source_id=row.id)
        except Exception as exc:  # noqa: BLE001 — the whole point is reporting it
            return {"ok": False, "error": str(exc), "app_count": 0}
        return {"ok": True, "app_count": len(apps), "app_ids": [a.get("id") for a in apps][:50]}


def _invalidate_catalog() -> None:
    """Drop the catalog cache so a source change shows up immediately."""
    from src.apps import catalog

    catalog.clear_cache()


# --- operations: plan / apply / audit ----------------------------------------


def caller_from_headers(headers) -> dict[str, str]:
    """The caller identity the MCP gateway forwards (``caller_context.py``)."""
    return {"run_id": headers.get("x-aw-caller-run-id", ""),
            "agent": headers.get("x-aw-caller-agent", ""),
            "session_id": headers.get("x-aw-caller-session-id", "")}


def _refusal(code: str, message: str, status: int = 400, **extra) -> tuple[dict, int]:
    return {"ok": False, "error": {"code": code, "message": message, **extra}}, status


async def apply_operation(app: FastAPI, action: str, app_id: str, plan_token: str | None,
                          caller: dict, channel: str,
                          approved: tuple[str, str] | None = None) -> tuple[dict, int]:
    """Plan, guard and start one install/update. Shared by
    ``POST /api/marketplace/operations`` and the MCP tools so both enforce the
    same plan-token, staleness and one-active-per-app rules. Returns
    ``(payload, http status)``; every outcome, refusals included, leaves an
    audit row. ``started`` in the payload says whether THIS call created a job
    (False for a no-op or when another operation already owns the app).
    ``approved`` is a ``(from_version, to_version)`` pair the caller already
    approved (a batch plan): a re-plan that lands elsewhere is ``plan_stale``."""
    from src.apps import marketplace_ops as ops

    runtime, reconciler, jobs = (
        app.state.app_runtime, app.state.app_reconciler, app.state.app_install_jobs)
    planned = await asyncio.to_thread(ops.plan, action, app_id, runtime=runtime)
    refused = planned["refusals"]
    if refused:
        await asyncio.to_thread(
            ops.create_operation, action, app_id, requested_by=channel, plan_json=planned,
            from_version=planned["from_version"], to_version=planned["to_version"],
            status=ops.FAILED, caller=caller, error=refused[0]["message"])
        return {"ok": False, "error": refused[0], "refusals": refused}, 409

    is_live = ops.make_live_checker(jobs, asyncio.get_running_loop())

    async def _refuse(code: str, message: str, status: int = 400, **extra):
        await asyncio.to_thread(
            ops.create_operation, action, app_id, requested_by=channel, plan_json=planned,
            from_version=planned["from_version"], to_version=planned["to_version"],
            status=ops.FAILED, caller=caller, error=f"{code}: {message}")
        return _refusal(code, message, status, **extra)

    if approved is not None and (planned["from_version"], planned["to_version"]) != approved:
        return await _refuse("plan_stale", f"{app_id} moved from {approved[0]}->{approved[1]} to "
                             f"{planned['from_version']}->{planned['to_version']} after the plan "
                             "was approved; re-plan", 409)

    if planned["effect"] == "noop":
        op_id = await asyncio.to_thread(
            ops.create_operation, action, app_id, requested_by=channel, plan_json=planned,
            from_version=planned["from_version"], to_version=planned["to_version"],
            status=ops.NOOP, caller=caller)
        return {"operation_id": op_id, "status": ops.NOOP, "started": False}, 200

    if planned["token_required"]:
        code = ops.verify_plan_token(plan_token, action, app_id, planned["from_version"],
                                     planned["to_version"])
        if code:
            return await _refuse(code, "this plan carries hazards; run /api/marketplace/plan "
                                 "first and pass its plan_token", hazards=planned["hazards"])

    spec = None
    if action == "install":
        from src.apps.catalog import get_catalog, is_marketplace_app
        from src.apps.reconciler import AppSpec
        from src.apps.routes import _config_for_install

        catalog = await asyncio.to_thread(get_catalog, False)
        entry = ops._catalog_entry(catalog, app_id) or {}
        if (entry.get("version") or "") != planned["to_version"]:
            return await _refuse("plan_stale", "the catalog moved after the plan; re-plan", 409)
        spec = AppSpec(
            app_id=app_id, version=entry.get("version") or "", repo=entry.get("repo"),
            ref=entry.get("ref") or "HEAD", granted_permissions=[],
            # Sync DB read (LocalMirror.list): off the event loop.
            config=await asyncio.to_thread(_config_for_install, app_id, {}, runtime, reconciler),
            signed=await asyncio.to_thread(is_marketplace_app, app_id, entry.get("repo")))

    # The insert is the atomic per-app reservation (partial unique index):
    # reserve BEFORE any job starts, so two racing requests cannot both run.
    detach = planned["detach"]
    try:
        op_id = await asyncio.to_thread(
            ops.create_operation, action, app_id, requested_by=channel, plan_json=planned,
            from_version=planned["from_version"], to_version=planned["to_version"],
            status=ops.SCHEDULED if detach else ops.RUNNING, caller=caller,
            runtime=runtime, is_live=is_live)
    except ops.OperationConflict as c:
        return {"operation_id": c.operation_id, "status": "running", "started": False}, 202
    delay = 3.0 if detach else 0.0
    if action == "update":
        ops.start_update(app_id, runtime.get(app_id), runtime=runtime,
                         reconciler=reconciler, jobs=jobs, operation_id=op_id,
                         delay_s=delay, approved_version=planned["to_version"])
    else:
        ops.start_install(spec, reconciler=reconciler, jobs=jobs, runtime=runtime,
                          operation_id=op_id, delay_s=delay)
    out = {"operation_id": op_id, "status": ops.SCHEDULED if detach else ops.RUNNING,
           "started": True, "hazards": planned["hazards"]}
    if detach:
        out["next"] = ("end the turn; check the operation status from a new turn and "
                       "expect to need a fresh MCP session")
    return out, 202


# --- agent access setting -----------------------------------------------------

AGENT_ACCESS_KEY = "marketplace.agent_access"
AGENT_ACCESS_MODES = ("off", "read", "manage")
AGENT_ACCESS_DEFAULT = "read"


def guard_protected_setting(key: str, identity: dict) -> None:
    """The generic ``PUT /api/settings/{key}`` must not be a side door around
    the JWT-only agent-access route."""
    if key == AGENT_ACCESS_KEY and identity.get("api_key"):
        raise HTTPException(status_code=403, detail=f"{key} can only be changed by a signed-in user")


def read_agent_access() -> str:
    """Blocking (DB). Anything unrecognised reads as the default, never as
    ``manage``."""
    from src.api.models import Setting

    with get_session() as session:
        row = session.get(Setting, AGENT_ACCESS_KEY)
    mode = (row.value or {}).get("mode") if row else None
    return mode if mode in AGENT_ACCESS_MODES else AGENT_ACCESS_DEFAULT


def write_agent_access(mode: str) -> None:
    from src.api.models import Setting

    with get_session() as session:
        row = session.get(Setting, AGENT_ACCESS_KEY)
        if row is None:
            row = Setting(key=AGENT_ACCESS_KEY, value={"mode": mode})
        else:
            row.value = {"mode": mode}
        session.add(row)
        session.commit()


def register_marketplace_ops_routes(app: FastAPI) -> None:
    """Mount ``/api/marketplace/plan`` and ``/api/marketplace/operations*``.

    The apps runtime lives on ``app.state`` and is attached by
    ``register_apps_routes``; it is read at request time so registration order
    does not matter.
    """
    from fastapi.responses import JSONResponse

    from src.apps import marketplace_ops as ops

    def _state():
        return (app.state.app_runtime, app.state.app_reconciler, app.state.app_install_jobs)

    def _bad(code: str, message: str, status: int = 400, **extra):
        return JSONResponse({"ok": False, "error": {"code": code, "message": message, **extra}},
                            status_code=status)

    def _parse(body: dict):
        action = str(body.get("action") or "")
        app_id = str(body.get("app_id") or "").strip()
        if action not in ops.ACTIONS:
            return None, _bad("bad_action", f"action must be one of {list(ops.ACTIONS)}")
        if not app_id:
            return None, _bad("bad_request", "app_id is required")
        return (action, app_id), None

    @app.post("/api/marketplace/plan")
    async def post_plan(body: dict = Body(...), identity: dict = Depends(require_identity)):
        """Dry run: what an install/update would do, with a short-lived plan
        token. Writes nothing."""
        parsed, err = _parse(body)
        if err:
            return err
        runtime, _, _ = _state()
        return await asyncio.to_thread(ops.plan, *parsed, runtime=runtime)

    @app.post("/api/marketplace/operations")
    async def post_operation(request: Request, body: dict = Body(...),
                             identity: dict = Depends(require_identity)):
        parsed, err = _parse(body)
        if err:
            return err
        action, app_id = parsed
        caller = caller_from_headers(request.headers)
        channel = "mcp" if caller["run_id"] else str(body.get("requested_by") or "rest")
        payload, status = await apply_operation(
            app, action, app_id, body.get("plan_token"), caller, channel)
        return JSONResponse(payload, status_code=status)

    @app.get("/api/marketplace/operations/{operation_id}")
    async def get_operation(operation_id: str, identity: dict = Depends(require_identity)):
        runtime, _, jobs = _state()
        is_live = ops.make_live_checker(jobs, asyncio.get_running_loop())
        row = await asyncio.to_thread(ops.get_operation, operation_id, runtime=runtime,
                                      is_live=is_live)
        if row is None:
            raise HTTPException(status_code=404, detail=f"no operation {operation_id!r}")
        return row

    @app.get("/api/marketplace/operations")
    async def get_operations(app_id: str | None = None, limit: int = 50,
                             identity: dict = Depends(require_identity)):
        runtime, _, jobs = _state()
        is_live = ops.make_live_checker(jobs, asyncio.get_running_loop())
        return {"operations": await asyncio.to_thread(
            ops.list_operations, app_id, limit, runtime=runtime, is_live=is_live)}


def register_agent_access_routes(app: FastAPI) -> None:
    """``GET/PUT /api/marketplace/agent-access``. Only a signed-in human (JWT)
    may change the mode: an API key, which is what every agent and the gateway
    hold, is refused, so an agent cannot grant itself ``manage``."""
    from fastapi.responses import JSONResponse

    @app.get("/api/marketplace/agent-access")
    async def get_agent_access(identity: dict = Depends(require_identity)):
        return {"mode": await asyncio.to_thread(read_agent_access),
                "modes": list(AGENT_ACCESS_MODES), "default": AGENT_ACCESS_DEFAULT}

    @app.put("/api/marketplace/agent-access")
    async def put_agent_access(body: dict = Body(...), identity: dict = Depends(require_identity)):
        if identity.get("api_key"):
            return JSONResponse({"ok": False, "error": {
                "code": "jwt_required",
                "message": "marketplace.agent_access can only be changed by a signed-in user"}},
                status_code=403)
        mode = body.get("mode")
        if mode not in AGENT_ACCESS_MODES:
            return JSONResponse({"ok": False, "error": {
                "code": "bad_mode", "message": f"mode must be one of {list(AGENT_ACCESS_MODES)}"}},
                status_code=400)
        await asyncio.to_thread(write_agent_access, mode)
        log.info("marketplace: agent_access set to %s by %s", mode, identity.get("sub"))
        return {"mode": mode}
