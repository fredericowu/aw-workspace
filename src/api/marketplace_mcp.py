"""MCP face of the marketplace operations layer (JSON-RPC 2.0 over POST).

Served by core at ``POST /api/marketplace/mcp`` and registered with the gateway
through ``<apps root>/_core/mcp.json`` (:func:`register_core_mcp`), the same
file contract an app uses. Core has no MCP library and does not need one; the
wire shape is the one a Tier-1 app's handler speaks.

* The tool list is STATIC. The gateway caches the list per upstream, so a list
  that changed with the access mode would be wrong until the next re-dial.
* Refusals are a normal tool result ``{"ok": false, "error": {code, message,
  next}}``, not an HTTP error: a gateway-proxied 403 reaches the agent as
  opaque content anyway.
* No credential is ever an argument, and none is ever returned.
* Every blocking read (sync DB, catalog fetch) runs in ``asyncio.to_thread``.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
from typing import Any

from fastapi import Body, Depends, FastAPI, Request
from fastapi.responses import JSONResponse, Response

from src.api.identity import require_identity

log = logging.getLogger(__name__)

SERVER_NAME = "marketplace"
CORE_DIR_NAME = "_core"

READ_TOOLS: list[dict] = [
    {
        "name": "list_marketplace_apps",
        "description": (
            "List marketplace apps with installed vs catalog version. state is one of "
            "not_installed, current, outdated, sideloaded, installing, failed. "
            "refresh=true re-fetches the catalog sources first."),
        "inputSchema": {"type": "object", "properties": {
            "query": {"type": "string", "description": "Substring match on id or name."},
            "state": {"type": "string", "enum": ["installed", "not_installed", "outdated"]},
            "refresh": {"type": "boolean", "default": False},
        }},
    },
    {
        "name": "get_marketplace_app",
        "description": (
            "One app in full: catalog entry, installed details, requested permissions "
            "(high-risk flagged), required dependencies, dependents (installed apps that "
            "require it) and the hazards an update would carry."),
        "inputSchema": {"type": "object", "required": ["app_id"], "properties": {
            "app_id": {"type": "string"},
            "include_versions": {"type": "boolean", "default": False,
                                 "description": "Also list tagged releases (one network call)."},
        }},
    },
    {
        "name": "get_app_operation",
        "description": (
            "Status of an install/update: running, scheduled, succeeded, failed, noop, "
            "interrupted, succeeded_unobserved. Pass operation_id, or app_id for its "
            "most recent operations."),
        "inputSchema": {"type": "object", "properties": {
            "operation_id": {"type": "string"}, "app_id": {"type": "string"}}},
    },
    {
        "name": "list_marketplace_sources",
        "description": "Configured marketplace sources. Reports has_credential only, never a token.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "test_marketplace_source",
        "description": "Fetch one source now and report ok / app_count / error.",
        "inputSchema": {"type": "object", "required": ["source_id"],
                        "properties": {"source_id": {"type": "string"}}},
    },
]

#: Gated on ``marketplace.agent_access = manage``. Uninstall and source
#: add/update/delete deliberately have NO tool: they stay human-only.
MUTATING_TOOLS: list[dict] = [
    {
        "name": "install_app",
        "description": (
            "Install a marketplace app. Needs marketplace.agent_access=manage. Starts a "
            "background operation and returns its operation_id; poll get_app_operation. "
            "A plan with hazards (see get_marketplace_app) is refused without plan_token: "
            "call with dry_run=true to get the plan and its token."),
        "inputSchema": {"type": "object", "required": ["app_id"], "properties": {
            "app_id": {"type": "string"},
            "dry_run": {"type": "boolean", "default": False,
                        "description": "Return the plan and a 10 minute plan_token; change nothing."},
            "plan_token": {"type": "string"}}},
    },
    {
        "name": "update_app",
        "description": (
            "Update one installed marketplace app to the catalog version. Needs "
            "marketplace.agent_access=manage. Same plan_token / dry_run rules as install_app. "
            "Updating mcp-gateway or agents-platform-runners is detached: it returns "
            "immediately and the session must be renewed. Never restarts core."),
        "inputSchema": {"type": "object", "required": ["app_id"], "properties": {
            "app_id": {"type": "string"},
            "dry_run": {"type": "boolean", "default": False},
            "plan_token": {"type": "string"}}},
    },
    {
        "name": "update_all_apps",
        "description": (
            "Update every outdated, non-sideloaded installed app. Always two steps: call with "
            "dry_run=true (or no plan_token) for the list and a plan_token, then call again "
            "with that token. Apps that restart the gateway or the run host are skipped and "
            "must be updated one by one with update_app."),
        "inputSchema": {"type": "object", "properties": {
            "dry_run": {"type": "boolean", "default": False},
            "plan_token": {"type": "string"}}},
    },
]
MUTATING_NAMES = frozenset(t["name"] for t in MUTATING_TOOLS)

TOOLS_SCHEMA: list[dict] = READ_TOOLS + MUTATING_TOOLS


def _ok(req_id, payload: Any) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "result": {
        "content": [{"type": "text", "text": json.dumps(payload, default=str, indent=2)}]}}


def refusal(code: str, message: str, next_step: str = "") -> dict:
    return {"ok": False, "error": {"code": code, "message": message, "next": next_step}}


# --- tool bodies (blocking; run via to_thread) -------------------------------


def _app_state(slug: str, entry: dict | None, loaded, jobs) -> str:
    from src.apps import marketplace_ops as ops

    job = jobs.get(slug)
    if job is not None and job.status == "installing":
        return "installing"
    if job is not None and job.status == "failed" and loaded is None:
        return "failed"
    if loaded is None:
        return "not_installed"
    if ops._is_sideloaded(loaded):
        return "sideloaded"
    cat_v = (entry or {}).get("version") or ""
    return "outdated" if cat_v and cat_v != loaded.manifest.version else "current"


def list_apps(runtime, jobs, args: dict) -> dict:
    from src.apps import catalog as catalog_mod

    catalog = catalog_mod.get_catalog(bool(args.get("refresh")))
    entries = {(a.get("id") or a.get("slug")): a for a in catalog.get("apps", [])}
    for slug in runtime.loaded_slugs():
        entries.setdefault(slug, None)
    query = str(args.get("query") or "").lower()
    want = args.get("state")
    rows = []
    for slug, entry in sorted(entries.items()):
        loaded = runtime.get(slug)
        name = (entry or {}).get("name") or (loaded.manifest.name if loaded else slug)
        if query and query not in slug.lower() and query not in str(name).lower():
            continue
        state = _app_state(slug, entry, loaded, jobs)
        if want == "installed" and loaded is None:
            continue
        if want == "not_installed" and state != "not_installed":
            continue
        if want == "outdated" and state != "outdated":
            continue
        rows.append({
            "id": slug, "name": name,
            "tier": loaded.manifest.tier if loaded else (entry or {}).get("tier"),
            "source_id": (entry or {}).get("_source_id"),
            "catalog_version": (entry or {}).get("version"),
            "installed_version": loaded.manifest.version if loaded else None,
            "state": state, "signed": loaded.signed if loaded else None,
        })
    out = {"count": len(rows), "apps": rows}
    if catalog.get("error") or catalog.get("stale"):
        out["catalog_warning"] = catalog.get("error") or "catalog served from a stale cache"
    if catalog.get("failed_sources"):
        out["failed_sources"] = catalog["failed_sources"]
    return out


def app_info(runtime, jobs, args: dict) -> dict:
    from src.apps import capabilities
    from src.apps import catalog as catalog_mod
    from src.apps import marketplace_ops as ops

    app_id = str(args.get("app_id") or "").strip()
    if not app_id:
        return refusal("bad_request", "app_id is required")
    catalog = catalog_mod.get_catalog(False)
    entry = ops._catalog_entry(catalog, app_id)
    loaded = runtime.get(app_id)
    # A cold catalog failure returns no apps plus an error: absence and version
    # currency cannot be asserted from it.
    catalog_down = bool(catalog.get("error")) and entry is None
    if entry is None and loaded is None:
        if catalog_down:
            return refusal("catalog_unavailable",
                           f"the catalog could not be read ({catalog['error']}); cannot tell "
                           f"whether {app_id} exists", "retry later or check list_marketplace_sources")
        return refusal("not_found", f"{app_id} is neither installed nor in the catalog")
    state = _app_state(app_id, entry, loaded, jobs)
    if catalog_down and state in ("current", "outdated"):
        state = "installed_unchecked"
    out: dict[str, Any] = {
        "ok": True, "id": app_id, "state": state,
        "catalog": {k: v for k, v in (entry or {}).items() if not k.startswith("_")} or None,
        "required_dependencies": ops._required_dep_ids(entry or {}),
        "dependents": ops._dependents(runtime, app_id),
    }
    if loaded is not None:
        perms = list(getattr(loaded.manifest, "permissions", []) or [])
        out["installed"] = {
            "version": loaded.manifest.version, "tier": loaded.manifest.tier,
            "signed": loaded.signed, "sideloaded": ops._is_sideloaded(loaded),
            "granted_permissions": list(loaded.granted_permissions or []),
        }
        out["requested_permissions"] = [
            {"permission": p, "high_risk": capabilities.is_high_risk(p)} for p in perms]
    if catalog.get("error") or catalog.get("stale"):
        out["catalog_warning"] = catalog.get("error") or "catalog served from a stale cache"
    if entry is not None:
        # check_manifest=False: no per-app manifest fetch on an info read.
        planned = ops.plan("update" if loaded else "install", app_id, runtime=runtime,
                           catalog=catalog, check_manifest=False, with_token=False)
        out["hazards"] = planned["hazards"]
        out["effect_of_applying"] = planned["effect"]
        if args.get("include_versions") and entry.get("repo"):
            out["versions"] = catalog_mod.list_tags(entry["repo"])
    return out


def operation(runtime, is_live, args: dict) -> dict:
    from src.apps import marketplace_ops as ops

    op_id = str(args.get("operation_id") or "").strip()
    if op_id:
        row = ops.get_operation(op_id, runtime=runtime, is_live=is_live)
        return {"ok": True, "operation": row} if row else refusal(
            "not_found", f"no operation {op_id!r}")
    app_id = str(args.get("app_id") or "").strip()
    if not app_id:
        return refusal("bad_request", "operation_id or app_id is required")
    return {"ok": True, "operations": ops.list_operations(app_id, 5, runtime=runtime, is_live=is_live)}


def sources(args: dict) -> dict:
    from src.api import marketplace as mp

    return {"ok": True, "sources": [mp.describe(r) for r in mp.list_sources()]}


def source_test(args: dict) -> dict:
    from src.api import marketplace as mp
    from src.apps import catalog

    source_id = str(args.get("source_id") or "").strip()
    row = mp.get_source(source_id) if source_id else None
    if row is None:
        return refusal("not_found", f"no marketplace source {source_id!r}")
    try:
        apps = catalog.fetch_source(row.url, source_id=row.id)
    except Exception as exc:  # noqa: BLE001 — reporting it is the point
        return {"ok": False, "app_count": 0, "error": str(exc)}
    return {"ok": True, "app_count": len(apps)}


# --- JSON-RPC ----------------------------------------------------------------


def _plan_set_token(rows: list[dict]) -> tuple[str, str]:
    """Version pair that binds an update-all plan token to the exact set and
    target versions the caller was shown."""
    import hashlib

    def _h(items):
        return hashlib.sha256("|".join(sorted(items)).encode()).hexdigest()[:24]
    return (_h(f"{r['app_id']}:{r['from_version']}" for r in rows),
            _h(f"{r['app_id']}:{r['to_version']}" for r in rows))


def plan_update_all(runtime, *, with_token: bool = True) -> dict:
    """Blocking. Which installed apps an update-all would touch, and why not the rest."""
    from src.apps import catalog as catalog_mod
    from src.apps import marketplace_ops as ops

    catalog = catalog_mod.get_catalog(True)
    if catalog.get("error") and not catalog.get("apps"):
        return refusal("catalog_unavailable",
                       f"the catalog could not be read ({catalog['error']})", "retry later")
    todo, skipped = [], []
    for slug in sorted(runtime.loaded_slugs()):
        loaded = runtime.get(slug)
        entry = ops._catalog_entry(catalog, slug)
        if loaded is None or entry is None:
            continue
        if ops._is_sideloaded(loaded):
            skipped.append({"app_id": slug, "reason": "sideloaded"})
            continue
        p = ops.plan("update", slug, runtime=runtime, catalog=catalog, with_token=False)
        if p["refusals"]:
            skipped.append({"app_id": slug, "reason": p["refusals"][0]["code"]})
        elif p["effect"] == "noop":
            continue
        elif p["detach"]:
            skipped.append({"app_id": slug, "reason": "detached_hazard",
                            "hazards": p["hazards"], "next": f"update_app {slug} on its own"})
        else:
            todo.append(p)
    out: dict[str, Any] = {
        "ok": True, "updates": [{k: p[k] for k in ("app_id", "from_version", "to_version", "hazards")}
                                for p in todo], "skipped": skipped}
    if todo and with_token:
        a, b = _plan_set_token(todo)
        out["plan_token"], out["expires_at"] = ops.sign_plan("update_all", "*", a, b)
    return out


def _record_refusal(action: str, app_id: str, caller: dict, code: str, message: str) -> None:
    from src.apps import marketplace_ops as ops

    try:
        ops.create_operation(action, app_id, requested_by="mcp", status=ops.FAILED,
                             caller=caller, error=f"{code}: {message}")
    except Exception:  # noqa: BLE001 — the refusal itself must still be returned
        log.exception("marketplace mcp: could not audit refusal")


def _notify(app: FastAPI, level: str, title: str, message: str) -> None:
    """Best-effort: a mutation made by an agent is never silent."""
    mgr = getattr(app.state, "notification_mgr", None)
    if mgr is None:
        return
    try:
        mgr.add_notification(message, level=level, title=title, source="marketplace")
    except Exception:  # noqa: BLE001
        log.exception("marketplace mcp: notification failed")


def _who(caller: dict) -> str:
    return caller.get("agent") or caller.get("run_id") or "an agent"


async def _mutate(app: FastAPI, name: str, args: dict, headers) -> dict:
    from src.api import marketplace as mp
    from src.apps import marketplace_ops as ops

    caller = mp.caller_from_headers(headers)
    action = "update" if name == "update_all_apps" else name.removesuffix("_app")
    mode = await asyncio.to_thread(mp.read_agent_access)
    if mode != "manage":
        msg = f"marketplace.agent_access is {mode!r}; {name} needs 'manage'"
        await asyncio.to_thread(_record_refusal, action, args.get("app_id") or "*", caller,
                                "access_denied", msg)
        return refusal("access_denied", msg,
                       "a signed-in user sets marketplace.agent_access in Settings; "
                       "an agent cannot change it")
    runtime = app.state.app_runtime
    token = args.get("plan_token") or None
    if name == "update_all_apps":
        return await _update_all(app, runtime, caller, token, bool(args.get("dry_run")))
    app_id = str(args.get("app_id") or "").strip()
    if not app_id:
        return refusal("bad_request", "app_id is required")
    if args.get("dry_run"):
        planned = await asyncio.to_thread(ops.plan, action, app_id, runtime=runtime)
        return {"ok": not planned["refusals"], "plan": planned}
    payload, status = await mp.apply_operation(app, action, app_id, token, caller, "mcp")
    if status in (200, 202) and payload.get("started"):
        await asyncio.to_thread(
            _notify, app, "info", f"Marketplace: {action} {app_id}",
            f"{_who(caller)} started {action} of {app_id} (operation {payload.get('operation_id')})")
    if status >= 400:
        err = payload.get("error") or {}
        return refusal(err.get("code", "refused"), err.get("message", "refused"),
                       "call with dry_run=true for the plan and a plan_token"
                       if str(err.get("code", "")).startswith("plan_token") else "")
    return {"ok": True, **payload}


async def _update_all(app: FastAPI, runtime, caller: dict, token: str | None, dry_run: bool) -> dict:
    from src.api import marketplace as mp
    from src.apps import marketplace_ops as ops

    planned = await asyncio.to_thread(plan_update_all, runtime)
    if not planned.get("ok") or dry_run or not token or not planned["updates"]:
        return planned
    a, b = _plan_set_token(planned["updates"])
    code = ops.verify_plan_token(token, "update_all", "*", a, b)
    if code:
        msg = "the plan token does not match the current set of outdated apps, or expired; "
        await asyncio.to_thread(_record_refusal, "update", "*", caller, code, msg)
        return {**refusal(code, msg + "use the one in this plan", "retry with plan_token"),
                "plan": {k: planned[k] for k in ("updates", "skipped", "plan_token", "expires_at")
                         if k in planned}}
    started, failed, not_started = [], [], []
    for row in planned["updates"]:
        # Each app is re-planned and guarded by apply_operation. The batch token
        # approved this exact version pair, so pass it as ``approved``: a catalog
        # that moved since is plan_stale, never silently a different target.
        per_app = ops.sign_plan("update", row["app_id"], row["from_version"], row["to_version"])[0]
        payload, status = await mp.apply_operation(
            app, "update", row["app_id"], per_app, caller, "mcp",
            approved=(row["from_version"], row["to_version"]))
        if status in (200, 202) and payload.get("started"):
            started.append({"app_id": row["app_id"], **{k: payload.get(k) for k in ("operation_id", "status")}})
        elif status in (200, 202):
            not_started.append({"app_id": row["app_id"], "operation_id": payload.get("operation_id"),
                                "status": payload.get("status"),
                                "reason": "already_running" if payload.get("status") == "running" else "noop"})
        else:
            failed.append({"app_id": row["app_id"], "error": payload.get("error")})
    if started:
        await asyncio.to_thread(
            _notify, app, "info", "Marketplace: update all",
            f"{_who(caller)} started {len(started)} app update(s)"
            + (f", {len(failed)} refused" if failed else ""))
    return {"ok": not failed, "started": started, "not_started": not_started,
            "failed": failed, "skipped": planned["skipped"]}


async def dispatch_tool(app: FastAPI, name: str, args: dict, headers) -> dict:
    runtime = app.state.app_runtime
    jobs = app.state.app_install_jobs
    if name in MUTATING_NAMES:
        return await _mutate(app, name, args, headers)
    from src.api import marketplace as mp

    if name in {t["name"] for t in READ_TOOLS} and await asyncio.to_thread(mp.read_agent_access) == "off":
        return refusal("access_denied", "marketplace.agent_access is 'off'",
                       "a signed-in user can turn it on in Settings")
    if name == "list_marketplace_apps":
        return await asyncio.to_thread(list_apps, runtime, jobs, args)
    if name == "get_marketplace_app":
        return await asyncio.to_thread(app_info, runtime, jobs, args)
    if name == "get_app_operation":
        # Liveness comes from the shared job tracker; the probe must run off the loop.
        from src.apps import marketplace_ops as ops

        is_live = ops.make_live_checker(jobs, asyncio.get_running_loop())
        return await asyncio.to_thread(operation, runtime, is_live, args)
    if name == "list_marketplace_sources":
        return await asyncio.to_thread(sources, args)
    if name == "test_marketplace_source":
        return await asyncio.to_thread(source_test, args)
    return refusal("unknown_tool", f"unknown tool {name!r}",
                   "this workspace's marketplace tools: " + ", ".join(t["name"] for t in TOOLS_SCHEMA))


async def handle_request(app: FastAPI, request: dict, headers) -> dict | None:
    method = request.get("method", "")
    req_id = request.get("id")
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": req_id, "result": {
            "protocolVersion": "2024-11-05", "capabilities": {"tools": {}},
            "serverInfo": {"name": "aw-workspace-marketplace",
                           "version": os.environ.get("AW_WORKSPACE_VERSION", "") or "0"}}}
    if method == "notifications/initialized":
        return None
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS_SCHEMA}}
    if method != "tools/call":
        return {"jsonrpc": "2.0", "id": req_id,
                "error": {"code": -32601, "message": f"Unknown method: {method}"}}
    params = request.get("params") or {}
    try:
        payload = await dispatch_tool(app, params.get("name", ""),
                                      params.get("arguments") or {}, headers)
    except Exception as e:  # noqa: BLE001 — a tool failure is a result, not a crash
        log.exception("marketplace mcp: %s failed", params.get("name"))
        payload = refusal("internal_error", str(e))
    return _ok(req_id, payload)


def register_marketplace_mcp_routes(app: FastAPI) -> None:
    @app.post("/api/marketplace/mcp")
    async def marketplace_mcp(request: Request, body: dict = Body(...),
                              identity: dict = Depends(require_identity)):
        resp = await handle_request(app, body, request.headers)
        if resp is None:
            return Response(status_code=202)
        return JSONResponse(resp)


# --- gateway registration ----------------------------------------------------


def core_mcp_entry(port: int, version: str) -> dict:
    """The gateway entry. ``?v=<core version>`` is load-bearing: the gateway only
    re-dials an upstream whose spec changed and takes an app's version from its
    ``aw-app.json``, which ``_core`` does not have. Without it a core release
    that adds a tool keeps serving the old list."""
    host = socket.gethostname()
    entry: dict = {"type": "http", "enabled": True,
                   "url": f"http://{host}:{port}/api/marketplace/mcp?v={version or '0'}"}
    api_key = os.environ.get("AW_WORKSPACE_API_KEY")
    if api_key:
        entry["headers"] = {"X-Api-Key": api_key}
    return entry


def register_core_mcp(*, port: int | None = None, version: str | None = None,
                      root: str | None = None) -> bool:
    """Write ``<apps root>/_core/mcp.json``. Returns True when it changed.

    Skips an unchanged write: the gateway reloads on mtime, and an
    unconditional write on every boot is a reload loop. Best-effort.
    """
    from src.apps.fetch import apps_root

    port = port if port is not None else int(os.environ.get("AW_PORT", "9030"))
    version = version if version is not None else os.environ.get("AW_WORKSPACE_VERSION", "")
    core_dir = os.path.join(root or apps_root(), CORE_DIR_NAME)
    path = os.path.join(core_dir, "mcp.json")
    data = {"mcpServers": {SERVER_NAME: core_mcp_entry(port, version)}}
    try:
        with open(path) as f:
            if json.load(f) == data:
                return False
    except (FileNotFoundError, ValueError):
        pass  # absent or unparseable/undecodable (JSONDecodeError, UnicodeDecodeError): rewrite
    except OSError as e:  # unreadable (EACCES, a directory at the path, ...): best-effort
        log.warning("marketplace mcp: could not read %s: %s", path, e)
        return False
    try:
        os.makedirs(core_dir, exist_ok=True)
        tmp = f"{path}.tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)
    except OSError as e:
        log.warning("marketplace mcp: could not write %s: %s", path, e)
        return False
    log.info("marketplace mcp: registered %s in %s", SERVER_NAME, path)
    return True
