"""``aw-app.json`` v1 manifest loader + validator (ADR Decision 2).

Validated at install AND at load. This is a hand-written validator (no
jsonschema dependency on the slim image) that covers the v1 fields F1 needs;
unknown extra keys are tolerated forward-compatibly, malformed known keys are
rejected with a precise message.
"""
from __future__ import annotations

import json
import os
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from src.apps.agents import KINDS as AGENT_KINDS
from src.apps.capabilities import is_valid_capability
from src.apps.app_events import validate_event_hooks
from src.apps.window_chrome import open_in_new_window_enabled, validate_window_chrome

# slug rule (ADR Decision 8): the namespace key for routes/tables/commands/...
SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{1,40}$")
# semver-ish: MAJOR.MINOR.PATCH with optional pre-release/build
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")

TIERS = {"inprocess", "container"}

# Marketplace metadata (F6b): optional, defaulted at validation time so
# existing manifests keep working unchanged.
DEFAULT_PUBLISHER = "TekFlox"
# Only CPU is a traffic-light level (green/amber/red in the UI). Memory and
# disk are FREE-FORM estimates of *server* usage — a size string like "~200 MB"
# / "1 GB", or "-" for something that doesn't stay resident (e.g. the git app
# just installs a CLI; nothing runs in memory). See manifest schema notes.
RESOURCE_LEVELS = {"low", "medium", "high"}
DEFAULT_RESOURCE_ESTIMATE = {"cpu": "low", "memory": "-", "disk": "-"}

log = logging.getLogger(__name__)

#: Task types an app may declare in ``contributes.tasks``. Mirrors the types
#: ``aw-app-tasks``'s manager actually dispatches (``manager.py``'s run_task);
#: anything outside this set would be seeded into its table and then silently
#: skipped at fire time. ``agent_prompt`` is the one that hands the prompt to
#: an Agents Platform agent, which is what an app shipping both an agent
#: (``contributes.agents``) and the schedule that drives it needs.
CONTRIBUTED_TASK_TYPES = ("terminal", "agentic_output", "agent_prompt")

#: Generators a ``config_schema`` field may request via ``x-generate``, for a
#: secret the app owns BOTH ends of — a database password it sets and then
#: connects with, a token it mints and then checks. ``default`` can only hold a
#: literal, so without this an app ships one baked-in credential for every
#: install everywhere (aw-app-crispal's ``db_password: "crispalpass"``).
#:
#: Not for a SHARED secret. aw-app-crispal's ap_inject_secret is validated by
#: Agents Platform against ITS own env, so a locally minted value simply fails
#: auth — that one has to be copied, or rotated on both sides at once.
CONFIG_GENERATORS = ("urlsafe32", "urlsafe64", "hex32", "uuid4")

#: ``x-options`` — a ``config_schema`` string field whose dropdown options come
#: from LIVE, per-account data instead of an author-time ``enum: [...]``
#: literal, and whose option LABEL may differ from the stored value::
#:
#:     "remote_host_id": {
#:       "type": "string",
#:       "default": "c76c606b0a2a5a8b",
#:       "x-options": {
#:         "source": "remote-hosts",
#:         "filter": {"os": "windows"},
#:         "value": "id",
#:         "label": ["{id} ({friendly_name})", "{id}"]
#:       }
#:     }
#:
#: Resolved entirely CLIENT-SIDE (``repos/aw-workspace-ui/src/lib/
#: configOptions.js``, ``AppConfigBody.jsx``) against a small fixed set of
#: core-owned sources — today only ``remote-hosts``. ``label`` is a list of
#: templates; the first whose referenced fields are all non-empty wins.
#:
#: DELIBERATELY UNVALIDATED here, unlike ``x-generate`` above: the renderer
#: falls back to a plain text input for an unrecognised ``source`` or a failed
#: fetch, so a manifest carrying ``x-options`` installs cleanly on a core that
#: predates this convention, or names a source no version of core has yet.
#: Adding validation would turn that graceful degrade into an install-time
#: rejection for no gain — see the ``x-options`` design comment on Kanban card
#: ``feature:windows-pilot-host-id-combobox`` for the full rollout-ordering
#: argument.


def _generate_value(kind: str) -> str:
    import secrets as _secrets
    import uuid as _uuid

    if kind == "urlsafe32":
        return _secrets.token_urlsafe(32)
    if kind == "urlsafe64":
        return _secrets.token_urlsafe(64)
    if kind == "hex32":
        return _secrets.token_hex(32)
    if kind == "uuid4":
        return str(_uuid.uuid4())
    raise ValueError(f"unknown x-generate kind {kind!r}")


class ManifestError(ValueError):
    """Raised when an ``aw-app.json`` fails v1 validation."""


@dataclass
class Manifest:
    """A validated ``aw-app.json`` v1."""

    id: str
    name: str
    version: str
    tier: str
    manifest_version: int = 1
    description: str = ""
    runtime: dict[str, Any] = field(default_factory=dict)
    permissions: list[str] = field(default_factory=list)
    contributes: dict[str, Any] = field(default_factory=dict)
    config_schema: dict[str, Any] = field(default_factory=dict)
    dependencies: dict[str, Any] = field(default_factory=dict)
    migrations: dict[str, Any] = field(default_factory=dict)
    publisher: str = DEFAULT_PUBLISHER
    resource_estimate: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_RESOURCE_ESTIMATE))
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def entrypoint(self) -> str:
        """``module:ClassName`` for the Tier-1 plugin class (inprocess only)."""
        return str(self.runtime.get("entrypoint", ""))

    @property
    def windows(self) -> list[dict[str, Any]]:
        return list(self.contributes.get("windows", []))

    @property
    def nav(self) -> list[dict[str, Any]]:
        return list(self.contributes.get("nav", []))

    @property
    def settings_panels(self) -> list[dict[str, Any]]:
        return list(self.contributes.get("settings_panels", []))

    @property
    def event_hooks(self) -> list[dict[str, Any]]:
        return list(self.contributes.get("event_hooks", []))

    @property
    def open_in_new_window(self) -> bool:
        """App-level opt-out of the generic "Open in new window" titlebar action."""
        return open_in_new_window_enabled(self.contributes)

    @property
    def launchable_windows(self) -> list[dict[str, Any]]:
        """``windows`` minus any that only serve as a settings panel.

        An app like aw-app-git contributes one window purely to host its
        gear-icon settings form (auth method, token, ...) — nothing a user
        would "launch" from the Installed grid. Apps view categorization
        (UI vs Runnables) uses this instead of the raw ``windows`` list so
        settings-only apps land in Runnables alongside other CLI-only apps.
        """
        settings_window_ids = {p.get("window") for p in self.settings_panels}
        return [w for w in self.windows if w.get("id") not in settings_window_ids]

    @property
    def doctor_checks(self) -> list[dict[str, Any]]:
        """``contributes.doctor`` — self-checks this app offers to ``doctor``.

        ``[{"label": "Test dependencies", "route": "/provision/check"}]``. The
        route is mount-relative (the app's own ``/api/apps/<slug>`` surface) and
        must answer ``{"ok": bool, ...}``; anything else it returns is shown as
        detail.

        This exists because ``doctor`` is the one place this workspace looks
        for silent degradation, and its checks were hard-coded in core — so a
        decoupled app had no way to be part of the answer. Core knowing about
        one app's provisioning state by name would invert the whole point of
        the framework; an app declaring "ask me this" does not.

        Optional ``port`` — ``{"label": ..., "route": "/healthz", "port": 13133}``
        — dials the app's OWN container directly at that port instead of going
        through its mounted proxy. A Tier-2 app gets exactly one proxied port
        (``runtime.port``, the single URL ``containers.base_url()`` returns), so
        an app whose health endpoint lives elsewhere was unreachable: measured
        2026-10-06 on aw-app-signoz-connector, whose ``health_check`` extension
        answers on 13133 while ``runtime.port`` must stay 4318 because core's
        OTLP export dials ``base_url()``. Without this the only honest option
        was to declare no check at all. It crosses no boundary the existing
        code doesn't — the in-process ASGI dial already bypasses the host
        router's identity gate.

        ``port`` targets the app's own container, never a ``ui_sidecar``; a
        future ``container`` field can extend that without breaking this one.

        Entries missing a route, or naming an absolute/dotted path, are dropped
        rather than raising: a bad doctor entry must never stop an app loading,
        because the thing it would break is the tool you reach for when things
        are broken. An out-of-range or non-numeric ``port`` is treated as
        ABSENT rather than dropping the entry — the check then dials the
        default proxied path and shows up as a red doctor row, so a manifest
        typo surfaces instead of silently removing the check that was supposed
        to be watching.
        """
        out = []
        for entry in self.contributes.get("doctor", []) or []:
            if not isinstance(entry, dict):
                continue
            route = str(entry.get("route") or "")
            if not route.startswith("/") or ".." in route:
                continue
            check: dict[str, Any] = {
                "label": str(entry.get("label") or route), "route": route}
            raw_port = entry.get("port")
            if raw_port is not None:
                try:
                    port = int(raw_port)
                except (TypeError, ValueError):
                    port = 0
                if 1 <= port <= 65535:
                    check["port"] = port
            out.append(check)
        return out

    @property
    def skills(self) -> list[dict[str, Any]]:
        return list(self.contributes.get("skills", []))

    @property
    def agents_md(self) -> dict[str, Any] | None:
        """``contributes.agents_md`` — one Markdown block the app wants
        injected into AGENTS.md's managed region (``{"path": ..., "title":
        ...}``). ``None`` when the app declares none. See
        ``src/apps/agents_md.py``."""
        return self.contributes.get("agents_md")

    @property
    def knowledge(self) -> dict[str, Any] | None:
        """``contributes.knowledge`` — the app's one docs dir, mirrored into
        ``knowledge_base/apps/<app-id>/docs/``. ``None`` when the app
        declares none."""
        return self.contributes.get("knowledge")

    @property
    def tasks(self) -> list[dict[str, Any]]:
        """``contributes.tasks`` — scheduled tasks the app seeds on install.

        Seeded, not owned: they are created once if a task of that name
        doesn't exist and are never rewritten afterwards, so the user's own
        edits always win. See ``src/apps/tasks.py``.
        """
        return list(self.contributes.get("tasks", []))

    @property
    def repos(self) -> list[dict[str, Any]]:
        """``contributes.repos`` — git checkouts the app clones into ``repos/``.

        Cloned once if ``repos/<name>`` is absent and never touched again
        afterwards — a working tree is the user's, not the app's. See
        ``src/apps/repos.py``.
        """
        return list(self.contributes.get("repos", []))

    @property
    def pip_requires(self) -> list[str]:
        """``runtime.pip_requires`` — Python deps a Tier-1 app needs importable.

        A Tier-1 app runs *in this process*, so anything it imports has to be in
        the workspace's own environment. Nine installed apps declare this key
        and, until 2026-08-14, nothing in core ever read it — the manifests were
        documentation. Apps worked only when their deps happened to already be
        present, which is why aw-app-tasks' cron scheduling (croniter) and
        aw-app-presentations' PNG export (playwright) were both dead on arrival
        in a fresh workspace while looking correctly declared.

        Tier-2 apps ship their deps in their own image; this is ignored for
        them. See ``AppRuntime._install_pip_requires``.
        """
        return [str(r) for r in (self.runtime.get("pip_requires") or []) if str(r).strip()]

    @property
    def sidecars(self) -> list[dict[str, Any]]:
        """``runtime.sidecars`` — extra containers this app's stack needs.

        A Tier-2 app is one image plus, sometimes, the companion services it
        cannot function without: aw-app-crispal is an MCP server *and* the
        WordPress + MySQL pair that serves the store's DEV clone. Declaring
        them here keeps the whole stack in one manifest with one lifecycle,
        instead of the monolith's arrangement where the app and its database
        were two hand-maintained entries in a global config file. Gated
        behind ``containers:manage``. See ``src/apps/containers.py``.
        """
        return list(self.runtime.get("sidecars", []))

    @property
    def host_power(self) -> list[str]:
        """``runtime.host_power`` — elevated host access this app cannot fake.

        A guest VM is the case core could not express before: without
        ``/dev/kvm`` QEMU falls back to software emulation and aw-app-windows
        is unusably slow, and without ``/dev/net/tun`` the guest has no NIC at
        all. Neither is reachable from an unprivileged container, and
        ``containers.py`` used to reject the whole idea outright.

        Declaring it here is only the app's half. It also needs the matching
        ``host:*`` permission AND the BYOD host's own ``--host-power`` opt-in,
        and a missing leg fails the install rather than starting a degraded
        container. See :mod:`src.apps.hostpower`.
        """
        from src.apps.hostpower import expand
        return list(expand(self.runtime.get("host_power") or []))

    @property
    def host_power_optional(self) -> list[str]:
        """``runtime.host_power_optional`` — elevated host access the app can
        run without.

        Same shape and the same two validate-time legs as :attr:`host_power`
        (grant name known, matching ``host:*`` permission held) — the one
        difference is the third leg, the host's own opt-in: a host that
        hasn't granted an optional request DROPS it instead of failing the
        install. GPU render acceleration is the motivating case — a host
        with no ``/dev/dri`` must still run the app exactly as it does
        today. See :func:`src.apps.hostpower.resolve_optional`.
        """
        from src.apps.hostpower import expand
        return list(expand(self.runtime.get("host_power_optional") or []))

    @property
    def ui_sidecar(self) -> str:
        """``runtime.ui_sidecar`` — the sidecar that serves this app's UI.

        A Tier-2 app is reverse-proxied at its own subdomain
        (``<slug>.app.<workspace>…``), which is what a ``managed_app`` window
        and the Apps grid both open. That proxy targets the app's own
        container, which is right when the app IS its UI — and wrong for
        aw-app-crispal, whose container is a headless MCP server while the
        thing a human wants to look at is the WordPress sidecar next to it.

        Naming the sidecar here re-points the proxy, and nothing else moves:
        the MCP is dialled container-to-container by name
        (``http://aw-app-crispal:9410/mcp``), never through this route.
        """
        return str(self.runtime.get("ui_sidecar", "") or "")

    @property
    def agents(self) -> dict[str, Any]:
        """``contributes.agents`` — Agents Platform objects the app seeds.

        An object of nine ordered lists (``targets``, ``models``,
        ``agent_configs``, ``groups``, ``agents``, ``workflows``, ``plans``,
        ``evals``, ``agent_flows``) with the same seeded-not-owned rule
        tasks use: created once if that slug is free, never rewritten,
        never removed on uninstall. See ``src/apps/agents.py``.
        """
        declared = self.contributes.get("agents")
        if not isinstance(declared, dict):
            return {}
        return {kind: list(declared.get(kind, []) or []) for kind in AGENT_KINDS}

    @property
    def reload_mcp_gateway_on_save(self) -> bool:
        """``contributes.mcp.reload_on_save`` — true for an app that ships
        its own root ``mcp.json`` (scanned directly by the MCP Gateway's
        app-scan, ADR "aw-app-mcp-tools contributes mcp.json"), where a
        config change can affect which servers/tools that file declares
        (e.g. a per-tool enable/disable toggle). ``save_app_config`` checks
        this after calling the plugin's ``on_config_saved`` hook (which is
        what actually rewrites the app's mcp.json) and, if true, calls the
        installed mcp-gateway app's ``POST /reload`` so the change takes
        effect without a full gateway restart.

        Distinct from ``contributes.mcp.provides`` (marketplace "what you
        get" tool list, see ``what_you_get``) — same ``contributes.mcp``
        object, different sibling key, unrelated purposes.

        NOTE: this is the narrow, opt-in signal. For deciding whether an
        install/uninstall/update needs a gateway rescan, use
        ``contributes_mcp`` instead — see its docstring for why an opt-in
        flag is the wrong gate there."""
        return bool(self.contributes.get("mcp", {}).get("reload_on_save", False))

    @property
    def gateway_profiles(self) -> dict[str, Any]:
        """``contributes.mcp.profiles`` — scoped ``/mcp/<name>`` profiles this
        app declares, or ``{}``.

        Rendered to ``apps/<id>/gateway-profiles.json`` on every activation
        (``src/apps/gateway_profiles.py``) for the gateway to scan. Validated
        at install by ``_validate_gateway_profiles``; this property does no
        filtering of its own, so what a reviewer reads in the manifest is what
        reaches the gateway.
        """
        declared = self.contributes.get("mcp")
        if not isinstance(declared, dict):
            return {}
        profiles = declared.get("profiles")
        return dict(profiles) if isinstance(profiles, dict) else {}

    @property
    def mcp_indexing(self) -> list[dict[str, Any]]:
        """``contributes.mcp.indexing`` — per-tool exec-indexing opt-outs this
        app declares for the tools it contributes (docs/design/
        exec-index-per-tool-policy.md). Each entry is ``{tool, call, output,
        reason?}``; absence of an entry for a tool means "indexable"
        (blacklist model) — this property returns only what was declared,
        never a default row.

        Validated at install AND load by ``_validate_mcp_indexing``, so by
        the time code reads this property the shape is already trustworthy:
        ``tool`` is a bare terminal segment, ``call``/``output`` are real
        booleans, and a floor tool (``read_secret``/``collect_secret``/
        ``write_secret``/``delete_secret``) can never appear with either axis
        true. The knowledgeable connector's policy engine (slice 2) is the
        consumer; this accessor does no resolution of its own — gateway-name
        matching against the observed, prefixed tool name is that engine's
        job, not this one's.
        """
        declared = self.contributes.get("mcp")
        if not isinstance(declared, dict):
            return []
        indexing = declared.get("indexing")
        return list(indexing) if isinstance(indexing, list) else []

    @property
    def contributes_mcp(self) -> bool:
        """Does this app put anything into the MCP Gateway's app-scan?

        The gateway discovers upstreams by scanning ``apps/<slug>/mcp.json``
        under ``AW_APP_SCAN_ROOTS``, so ANY app that ships or generates that
        file changes the gateway's world when it is installed, uninstalled
        or updated — whether or not it opted into
        ``contributes.mcp.reload_on_save``.

        Gating the install/uninstall reload on ``reload_on_save`` was the
        2026-08-12 bug: whether the gateway must rescan is the GATEWAY's
        concern, not something each app has to remember to declare.
        codegraphcontext and notion both ship an mcp.json with
        ``reload_on_save`` absent and were silently skipped.

        Manifest-only signal — apps whose mcp.json exists on disk without a
        ``contributes.mcp`` block (aw-app-browser, aw-app-code-server) are
        caught by the on-disk check in ``Reconciler._app_touches_mcp``,
        which layers a package-dir probe on top of this."""
        return bool(self.contributes.get("mcp"))

    @property
    def frontend(self) -> dict[str, Any]:
        """First-class frontend code plugin (ADR Decision 3b), or ``{}``."""
        fe = self.contributes.get("frontend")
        return dict(fe) if isinstance(fe, dict) else {}

    @property
    def icon(self) -> str:
        """Icon hint — first nav entry's icon, or the top-level ``icon`` field."""
        for entry in self.nav:
            if entry.get("icon"):
                return str(entry["icon"])
        return str(self.raw.get("icon", ""))

    @property
    def category(self) -> str:
        """UI grouping bucket (App Launcher / Workspace nav sidebar).

        Optional, forward-compatible top-level field — like ``publisher`` —
        so existing manifests keep validating unchanged. Defaults to
        ``"Apps"`` (the existing decoupled-apps grid bucket) when a manifest
        doesn't declare one.
        """
        return str(self.raw.get("category") or "Apps")

    @property
    def public_paths(self) -> list[str]:
        """Every ``contributes.routes[].public_paths`` entry, in order.

        Full request paths, validated by :func:`validate_manifest`. Declared is
        not granted: see ``src.apps.runtime._public_paths_for`` for the
        capability + owner-approval conditions that actually open one.
        """
        out: list[str] = []
        for route in self.contributes.get("routes", []) or []:
            if isinstance(route, dict):
                for path in route.get("public_paths", []) or []:
                    if path not in out:
                        out.append(str(path))
        return out

    @property
    def standalone_app(self) -> bool:
        """Whether this app has a separate process of its own to start/stop/
        restart independently of the aw-workspace process.

        No new manifest field needed — this is fully implied by the existing
        ``tier`` + ``runtime.standalone`` shape (ADR Decision 4):
          * ``tier: container`` — always its own process (a docker/podman
            container) => True.
          * ``tier: inprocess`` with a ``runtime.standalone`` block — can
            ALSO run as its own separate process => True.
          * ``tier: inprocess`` with no ``runtime.standalone`` block — routes
            register directly inside the aw-workspace process; any
            ``ctx.services``-managed subprocess it spawns (see
            ``src.apps.services.ServiceSupervisor``) is an internal
            implementation detail the app itself owns and restarts, not a
            unit of process control the framework/UI exposes => False.
        """
        if self.tier == "container":
            return True
        return bool(self.runtime.get("standalone"))

    @property
    def has_config(self) -> bool:
        """True when the app exposes a settings/config surface the gear opens.

        ``config_visible: false`` (top-level manifest field, default true) is
        an explicit override — an app can declare a real ``config_schema``
        for its own internal use (read via ``ctx.config``/the ``/config``
        route) without surfacing a Settings gear/entry for it. Not every app
        has user-facing settings (e.g. a Runnables-style CLI-only app), so
        this lets a manifest keep the schema without forcing UI on it.
        """
        if self.raw.get("config_visible") is False:
            return False
        return bool(
            self.settings_panels
            or self.config_schema.get("properties")
            or self.is_managed_app
            or self.agents_md is not None
        )

    @property
    def is_managed_app(self) -> bool:
        """True for app surfaces whose lifecycle is owned by the workspace UI.

        `body.type: managed_app` is the canonical app-authored signal. Tier-2
        container apps are treated as managed as well because the workspace
        owns their process controls even if an older manifest forgot the body
        hint.
        """
        if self.tier == "container":
            return True
        for win in self.windows:
            body = win.get("body") if isinstance(win, dict) else {}
            if isinstance(body, dict) and body.get("type") == "managed_app":
                return True
        return False

    @property
    def effective_config_schema(self) -> dict[str, Any]:
        """App schema plus framework-owned managed-app lifecycle settings."""
        schema = dict(self.config_schema or {})
        props = dict(schema.get("properties") or {})
        required = list(schema.get("required") or [])
        if self.is_managed_app:
            framework_props = {
                "auto_start": {
                    "type": "boolean",
                    "default": True,
                    "title": "Auto-start",
                    "description": "Start this app automatically when the workspace starts.",
                    "x-framework": True,
                },
                "auth_required": {
                    "type": "boolean",
                    "default": True,
                    "title": "Authentication required",
                    "description": "Only signed-in workspace users can open this app.",
                    "x-framework": True,
                },
                "public": {
                    "type": "boolean",
                    # Only a standalone app (its own process/subdomain — see
                    # standalone_app) has a public routing layer to toggle.
                    # A non-standalone managed app is always reachable
                    # through the workspace's own routing, so this reads as
                    # permanently "on" and locked instead of just vanishing
                    # (which would read as "not exposed" — misleading).
                    "default": True if not self.standalone_app else False,
                    "title": "Public",
                    "description": (
                        "This app has no standalone process/subdomain of its "
                        "own — it's always reachable through the workspace's "
                        "own routing, not independently toggleable."
                        if not self.standalone_app else
                        "Expose this app through the workspace public routing layer."
                    ),
                    "x-framework": True,
                    **({"x-disabled": True} if not self.standalone_app else {}),
                },
            }
            props = {**framework_props, **props}
        if self.public_paths:
            # Framework-owned and merged LAST: an app's own schema must never
            # be able to supply this key's default (e.g. ``true``) — the
            # owner's approval is the whole point of it.
            props = {
                **props,
                PUBLIC_PATHS_APPROVED_KEY: {
                    "type": "boolean",
                    "default": False,
                    "title": "Allow public webhook paths",
                    "description": (
                        "Let callers with NO workspace login reach exactly "
                        "these paths: " + ", ".join(self.public_paths) +
                        ". The app's own check (e.g. a webhook signature) is "
                        "then the only auth on them. Every other route of "
                        "this app stays login-only."
                    ),
                    "x-framework": True,
                },
            }
        if self.agents_md is not None:
            props = {
                "agents_md_contribution_enabled": {
                    "type": "boolean",
                    "default": True,
                    "title": "AGENTS.md contribution",
                    "description": "Include this app's instruction block in "
                                    "AGENTS.md (and its CLAUDE.md/GEMINI.md/"
                                    "copilot mirrors). Takes effect on save.",
                    "x-framework": True,
                },
                **props,
            }
        if props:
            schema["type"] = "object"
            schema["properties"] = props
            schema["required"] = required
        return schema

    def generated_config(self, config: dict[str, Any] | None = None) -> dict[str, Any]:
        """Values to mint for ``x-generate`` fields that have none yet.

        Returns only the NEW keys, so a caller can tell whether anything was
        minted (and log it) without diffing. Empty when there is nothing to do.

        Generate-when-empty, never regenerate: a fresh value on every install
        would rotate the MySQL password out from under an existing datadir,
        which then refuses to open. The minted value is persisted like any
        other setting (mirror + cloud + the config_store snapshot), so it is
        stable from then on.

        This exists because ``default`` can only be a literal, so an app that
        wants a per-install secret has no way to say so: aw-app-crispal ships
        ``db_password: "crispalpass"`` in its manifest, which means every
        install of it anywhere has the same MySQL password.
        """
        out: dict[str, Any] = {}
        current = dict(config or {})
        for key, spec in (self.effective_config_schema.get("properties") or {}).items():
            kind = spec.get("x-generate") if isinstance(spec, dict) else None
            if not kind or current.get(key):
                continue
            out[key] = _generate_value(kind)
        return out

    def config_with_defaults(self, config: dict[str, Any] | None = None) -> dict[str, Any]:
        """Merge config_schema defaults with persisted config."""
        merged: dict[str, Any] = {}
        properties = self.effective_config_schema.get("properties") or {}
        for key, spec in properties.items():
            if isinstance(spec, dict) and "default" in spec:
                merged[key] = spec["default"]
        merged.update(dict(config or {}))
        # A locked x-disabled field (e.g. "public" on a non-standalone
        # managed app) always reads as its default — any older persisted
        # value predating this lock (or a stray PATCH) can't override it.
        for key, spec in properties.items():
            if isinstance(spec, dict) and spec.get("x-disabled"):
                merged[key] = spec["default"]
        return merged

    @property
    def requires_ui_refresh(self) -> bool:
        """Whether installing/updating/configuring this app changes something
        the SPA only picks up on a fresh page load — new `contributes.nav`
        entries, slot contributions, or a `contributes.frontend` bundle (ADR
        Decision 3b). `GET /api/apps/-/contributions` IS refetched live, but
        nothing currently re-mounts nav/slots from a stale fetch without a
        real reload. Apps that only add backend routes/settings panels (no
        nav/frontend contribution) should leave this false — the default —
        since those show up in the Installed list without a reload already.
        Not schema-validated (optional, forward-compatible like `publisher`);
        read straight off the raw manifest dict."""
        return bool(self.raw.get("requires_ui_refresh", False))

    @property
    def what_you_get(self) -> dict[str, list[str]]:
        """Marketplace detail-view summary — MCP tools / UI screens / runnable
        commands, derived from ``contributes`` (empty where nothing is declared)."""
        mcp_tools: list[str] = []
        for tool in self.contributes.get("mcp", {}).get("provides", []):
            if isinstance(tool, dict) and tool.get("name"):
                mcp_tools.append(str(tool["name"]))
            elif isinstance(tool, str) and tool:
                mcp_tools.append(tool)

        ui_screens: list[str] = []
        for win in self.windows:
            label = win.get("title") or win.get("id")
            if label and label not in ui_screens:
                ui_screens.append(str(label))
        for entry in self.nav:
            label = entry.get("label")
            if label and label not in ui_screens:
                ui_screens.append(str(label))

        commands: list[str] = []
        for cli in self.contributes.get("system_clis", []):
            if isinstance(cli, dict) and cli.get("name"):
                commands.append(str(cli["name"]))
        for cmd in self.contributes.get("commands", []):
            if isinstance(cmd, dict) and cmd.get("name"):
                commands.append(str(cmd["name"]))
            elif isinstance(cmd, str) and cmd:
                commands.append(cmd)

        skills: list[str] = []
        for skill in self.skills:
            if isinstance(skill, dict) and skill.get("id"):
                skills.append(str(skill["id"]))

        return {"mcp_tools": mcp_tools, "ui_screens": ui_screens, "commands": commands,
                "skills": skills}


#: Required fields per ``contributes.agents`` kind, beyond the slug every
#: entry needs. Kept narrow on purpose — Agents Platform validates the rest,
#: and duplicating its schema here would mean a manifest that this workspace
#: rejects for a field the platform has since made optional.
AGENT_REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    "targets": ("name",),
    "models": ("provider", "model_id"),
    "agent_configs": ("name",),
    "groups": ("name",),
    "agents": ("name",),
    "workflows": ("name",),
    "plans": ("name",),
    "evals": ("name",),
    "agent_flows": ("name",),
}


def _validate_contributed_agents(
    contributes: dict[str, Any], permissions: list[str]
) -> None:
    """Validate ``contributes.agents`` — an object of nine ordered lists.

    The slug is the identity of a seeded object (``src/apps/agents.py``), so
    a missing or blank one is rejected here rather than becoming a silent
    duplicate later: every such entry would collide on the same empty key.
    """
    declared = contributes.get("agents")
    if declared is None:
        return
    if "agents:contribute" not in permissions:
        raise ManifestError("contributes.agents requires the 'agents:contribute' permission")
    if not isinstance(declared, dict):
        raise ManifestError(
            "contributes.agents must be an object with "
            f"{', '.join(AGENT_KINDS)} lists"
        )
    unknown = set(declared) - set(AGENT_KINDS)
    if unknown:
        raise ManifestError(
            f"unknown contributes.agents key(s) {sorted(unknown)} "
            f"(expected any of {list(AGENT_KINDS)})"
        )
    for kind in AGENT_KINDS:
        entries = declared.get(kind, [])
        if not isinstance(entries, list):
            raise ManifestError(f"contributes.agents.{kind} must be a list")
        for entry in entries:
            if not isinstance(entry, dict):
                raise ManifestError(f"each contributes.agents.{kind} entry must be an object")
            slug = str(entry.get("slug") or "").strip()
            if not slug:
                raise ManifestError(f"each contributes.agents.{kind} entry needs a 'slug'")
            if not SLUG_RE.match(slug):
                raise ManifestError(
                    f"contributes.agents.{kind}[].slug {slug!r} must be lowercase "
                    "alphanumeric with dashes"
                )
            for required in AGENT_REQUIRED_FIELDS[kind]:
                if not str(entry.get(required) or "").strip():
                    raise ManifestError(
                        f"contributes.agents.{kind}[{slug!r}] needs a {required!r}"
                    )
            _validate_mcp_references(kind, slug, entry.get("mcp_servers"))


#: The only keys a dict-form ``mcp_servers`` entry may carry. Everything a
#: connection actually needs to authenticate — ``url``, ``headers``, a token —
#: is deliberately absent: that is the whole point of the indirection.
MCP_REFERENCE_KEYS = frozenset({"name", "server", "profile"})


def _validate_mcp_references(kind: str, slug: str, refs: Any) -> None:
    """``mcp_servers`` names MCP servers by reference.

    The provider resolves each reference against the workspace's own
    ``.mcp.json`` at seed time, so a manifest never has to carry the
    gateway's bearer token. Two forms are accepted:

    * ``"aw-gateway"`` — a server named in ``.mcp.json``, whole.
    * ``{"name": ..., "server": ..., "profile": ...}`` — the same server
      narrowed to one of the gateway's own scoped profiles, stored locally
      under ``name``. A profile NAME is not a credential (it is already
      visible in the gateway's Settings UI), so this stays inside the rule.

    What is enforced is therefore not "strings only" but the thing that
    rule was protecting: no key that could inline a credential. Anything
    richer is someone starting to paste the secret this indirection exists
    to keep out of a public artefact.
    """
    if refs is None:
        return
    bad = (
        f"contributes.agents.{kind}[{slug!r}].mcp_servers must be a list of "
        "MCP server names, or {'name','server','profile'} objects naming a "
        "scoped profile (the provider resolves each reference locally — "
        "credentials must not appear in a manifest)"
    )
    if not isinstance(refs, list):
        raise ManifestError(bad)
    for ref in refs:
        if isinstance(ref, str):
            if not ref.strip():
                raise ManifestError(bad)
            continue
        if not isinstance(ref, dict):
            raise ManifestError(bad)
        extra = set(ref) - MCP_REFERENCE_KEYS
        if extra:
            raise ManifestError(
                f"contributes.agents.{kind}[{slug!r}].mcp_servers carries "
                f"{sorted(extra)!r}, which a reference may not: only "
                f"{sorted(MCP_REFERENCE_KEYS)!r} are allowed, so a manifest "
                "cannot inline a URL or a credential"
            )
        if not all(isinstance(v, str) and v.strip() for v in ref.values()):
            raise ManifestError(bad)


#: The keys a ``contributes.mcp.profiles`` spec may carry, mirrored EXACTLY
#: from the gateway's own whitelist (``CONFIG_LIST_KEYS`` +
#: ``CONFIG_SCALAR_KEYS``, apps/mcp-gateway/back/gateway/config.py:200-207).
#: Drifting from that list is the whole failure mode below: a key this side
#: accepts and the gateway drops is a policy that reads as enforced and is not.
GATEWAY_PROFILE_LIST_KEYS = frozenset({
    "upstreams", "tools_allow",
    "run_agents_allow", "run_workflows_allow",
    "run_agents_approval", "run_workflows_approval",
    "run_agents_always_allow", "run_workflows_always_allow",
})
GATEWAY_PROFILE_SCALAR_KEYS = frozenset({"kb_index", "presentation_namespace"})
GATEWAY_PROFILE_KEYS = GATEWAY_PROFILE_LIST_KEYS | GATEWAY_PROFILE_SCALAR_KEYS

#: A profile name doubles as a URL path segment (``/mcp/<name>``), so it is
#: held to the same alphabet the gateway's ``valid_config_name`` accepts
#: (config.py:210). A name this side allows and that side rejects would
#: produce a profile that is written, scanned, dropped, and 404s forever.
GATEWAY_PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _validate_gateway_profiles(contributes: dict[str, Any]) -> None:
    """Validate ``contributes.mcp.profiles`` — ``{name: spec}``.

    The other half of ``_validate_mcp_references`` above: a manifest has
    always been able to *reference* a scoped gateway profile
    (``{"name","server","profile"}``) and had no way to *define* one, so a
    reference to a profile nobody created answered HTTP 404 per request and
    the agent started with zero tools, silently. Whoever references, declares.

    **An unknown key inside a spec is a hard error, and that is the point.**
    The gateway's ``normalize_config_spec`` is a normalizer by design: it
    keeps the keys it knows and drops the rest without a word. So
    ``tools_allowed`` (a typo for ``tools_allow``) simply vanishes, and an
    absent ``tools_allow`` is what "unrestricted" means downstream
    (``_tool_allowed`` returns True for everything when the list is empty) —
    the profile silently serves EVERY tool of every upstream it lists. The
    gateway cannot catch that. Install time is the only place it can be
    caught, so it is caught here, loudly.

    No permission gates this: a profile is strictly a *narrowing* of what the
    gateway's root ``/mcp`` already serves to anyone holding the token, so
    there is no escalation to authorize.
    """
    declared = contributes.get("mcp")
    if not isinstance(declared, dict):
        return
    profiles = declared.get("profiles")
    if profiles is None:
        return
    if not isinstance(profiles, dict):
        raise ManifestError(
            "contributes.mcp.profiles must be an object of "
            "{profile name: spec}")
    for name, spec in profiles.items():
        name = str(name)
        if not GATEWAY_PROFILE_NAME_RE.match(name):
            raise ManifestError(
                f"contributes.mcp.profiles name {name!r} must be letters, "
                "digits, '-' and '_' only — it is served at /mcp/<name>")
        if not isinstance(spec, dict):
            raise ManifestError(
                f"contributes.mcp.profiles[{name!r}] must be an object")
        unknown = sorted(set(spec) - GATEWAY_PROFILE_KEYS)
        if unknown:
            raise ManifestError(
                f"contributes.mcp.profiles[{name!r}] carries unknown key(s) "
                f"{unknown!r} — the gateway drops what it does not recognise "
                "WITHOUT an error, and a dropped 'tools_allow' means the "
                "profile serves every tool of every upstream it lists. "
                f"Allowed: {sorted(GATEWAY_PROFILE_KEYS)!r}")
        for key in sorted(set(spec) & GATEWAY_PROFILE_LIST_KEYS):
            value = spec[key]
            if isinstance(value, str):
                value = [value]
            if not isinstance(value, list) or not all(
                isinstance(v, str) and v.strip() for v in value
            ):
                raise ManifestError(
                    f"contributes.mcp.profiles[{name!r}].{key} must be a list "
                    "of non-empty strings")
        for key in sorted(set(spec) & GATEWAY_PROFILE_SCALAR_KEYS):
            value = spec[key]
            if not isinstance(value, str) or not value.strip():
                raise ManifestError(
                    f"contributes.mcp.profiles[{name!r}].{key} must be a "
                    "non-empty string")


#: The four secret-store tools that stay a hard-coded floor no manifest and
#: no UI override can lift (docs/design/exec-index-per-tool-policy.md §2).
#: A THIRD copy of the same frozenset that already lives in
#: ``repos/aw-app-knowledgeable/knowledgeable_app/exec_scrub.py`` and
#: ``repos/aw-knowledgeable/backend/app/core/exec_history.py`` — deliberately:
#: those two refuse to INDEX a call at sync/service time; this one refuses to
#: ACCEPT a manifest that lies about them at install/load time, the earliest
#: point the lie can die. §13.2 measured why scrubbing cannot backstop these
#: four: ``write_secret`` arguments are vault-only values (no exact-match
#: hit) and shapeless (no pattern fires), so a declarative opt-out that could
#: be talked into indexing them would be worse than the hard-coded pair it
#: replaces.
MCP_INDEXING_FLOOR_TOOLS = frozenset(
    {
        "read_secret",
        "collect_secret",
        "write_secret",
        "delete_secret",
    }
)


def _validate_mcp_indexing(contributes: dict[str, Any]) -> None:
    """Validate ``contributes.mcp.indexing`` — per-tool exec-indexing
    opt-outs (docs/design/exec-index-per-tool-policy.md §4).

    Slice 1 of that design: this function and its marketplace-schema
    sibling (``repos/aw-marketplace/scripts/validate_manifest.py``) are the
    first code to exist for this field, by the standing rule that a core
    validator change precedes any app shipping the field it validates — so
    this runs with zero manifests using it yet. Absence of the key, or of
    any one entry's tool, is therefore valid FOREVER, not a deprecation: the
    ~36 apps installed today, and any app that never touches secrets, have
    nothing to declare.

    Four things are enforced, each tied to a measured failure:

    1. **``tool`` is a bare terminal segment.** A manifest cannot enshrine a
       gateway-prefixed spelling (``mcp__aw-gateway__aw__x__y``) — the
       resolution grammar the policy engine (slice 2) applies is defined
       entirely in terms of the terminal segment, and a prefixed value here
       would never match anything it resolves.
    2. **``call`` and ``output`` are both required real booleans.** An entry
       whose meaning depends on a default is the exact ambiguity this
       design exists to remove — a string ``"false"`` or a missing key must
       fail loudly, not coerce.
    3. **``reason`` is required whenever either axis is false.** An opt-out
       nobody can review is the §13.10 rot this design is built to avoid in
       miniature.
    4. **A floor tool can never be declared indexable on either axis.** This
       is the one Frederico called non-negotiable: the four secret-store
       tools stay a hard floor no manifest can lift, checked here so the
       lie dies at install/load — the earliest point — rather than only at
       marketplace release. Both false is allowed (redundant under the
       floor, but it is how an app like aw-app-secrets dogfoods the field).

    Duplicate ``tool`` values are rejected too: two entries for the same
    tool is nobody's intent and silently picks a winner by iteration order.
    """
    declared = contributes.get("mcp")
    if not isinstance(declared, dict):
        return
    indexing = declared.get("indexing")
    if indexing is None:
        return
    if not isinstance(indexing, list):
        raise ManifestError("contributes.mcp.indexing must be a list")
    seen: set[str] = set()
    for entry in indexing:
        if not isinstance(entry, dict):
            raise ManifestError(
                "each contributes.mcp.indexing entry must be an object"
            )
        tool = entry.get("tool")
        if not isinstance(tool, str) or not tool.strip():
            raise ManifestError(
                "each contributes.mcp.indexing entry needs a non-empty 'tool'"
            )
        if "__" in tool or "." in tool:
            raise ManifestError(
                f"contributes.mcp.indexing tool {tool!r} must be a bare "
                "terminal segment — no '__' or '.'. A gateway-prefixed "
                "spelling here would never match the resolution grammar "
                "that consults this field."
            )
        if tool in seen:
            raise ManifestError(
                f"contributes.mcp.indexing declares {tool!r} more than once"
            )
        seen.add(tool)
        call = entry.get("call")
        output = entry.get("output")
        if not isinstance(call, bool) or not isinstance(output, bool):
            raise ManifestError(
                f"contributes.mcp.indexing[{tool!r}] needs 'call' and "
                "'output' as real booleans, both required — a default "
                "here is the ambiguity this field exists to remove"
            )
        if tool in MCP_INDEXING_FLOOR_TOOLS and (call or output):
            raise ManifestError(
                f"contributes.mcp.indexing[{tool!r}] sets an axis true for "
                "a secret-store tool that is a hard floor — read_secret, "
                "collect_secret, write_secret and delete_secret can never "
                "be declared indexable on either axis, by any manifest"
            )
        reason = entry.get("reason")
        if (not call or not output) and not (
            isinstance(reason, str) and reason.strip()
        ):
            raise ManifestError(
                f"contributes.mcp.indexing[{tool!r}] restricts an axis but "
                "has no non-empty 'reason' — an opt-out nobody can review "
                "is the stale-registry rot this field exists to avoid"
            )


def _validate_contributed_repos(
    contributes: dict[str, Any], permissions: list[str]
) -> None:
    """Validate ``contributes.repos`` — a list of ``{name, url}`` checkouts.

    ``name`` is both the identity and the directory under ``repos/``, so it
    is constrained to a plain directory name here: an app must not be able to
    pick where in the filesystem core writes (``src/apps/repos.py`` refuses
    the same shapes again at clone time, since a manifest is not the only way
    a spec can reach it).
    """
    declared = contributes.get("repos")
    if declared is None:
        return
    if "repos:contribute" not in permissions:
        raise ManifestError("contributes.repos requires the 'repos:contribute' permission")
    if not isinstance(declared, list):
        raise ManifestError("contributes.repos must be a list")
    for entry in declared:
        if not isinstance(entry, dict):
            raise ManifestError("each contributes.repos entry must be an object")
        name = str(entry.get("name") or "").strip()
        url = str(entry.get("url") or "").strip()
        if not name or not url:
            raise ManifestError("each contributes.repos entry needs a 'name' and a 'url'")
        if "/" in name or "\\" in name or name in (".", ".."):
            raise ManifestError(
                f"contributes.repos[].name {name!r} must be a plain directory name"
            )
        depth = entry.get("depth")
        if depth is not None and (
            not isinstance(depth, int) or isinstance(depth, bool) or depth <= 0
        ):
            raise ManifestError("contributes.repos[].depth must be a positive integer")



def _validate_requires_workspace(runtime: dict) -> None:
    """``runtime.requires_workspace`` — the minimum aw-workspace this app needs.

    Until this existed, an app had no way to say it depended on a core feature.
    ``dependencies`` only expresses other apps, so an app built against a
    capability added last week installed cleanly on a workspace from last month
    and then failed somewhere deep in a request — reading as a bug in the app
    rather than a version mismatch. aw-app-architecture hit exactly that with
    ``ctx.db.session`` and had to hand-roll a check in its own ``bind()``.

    Compared against ``AW_WORKSPACE_VERSION`` (what ``/api/health`` reports).
    When that is unset — a dev checkout, a test — the requirement is recorded
    and NOT enforced: refusing every install on a machine that simply doesn't
    stamp a version would be worse than the problem. Only a version that is
    present AND older fails.
    """
    raw = runtime.get("requires_workspace")
    if raw is None:
        return
    if not isinstance(raw, str) or not raw.strip():
        raise ManifestError("runtime.requires_workspace must be a non-empty version string")
    required = _parse_version(raw)
    if required is None:
        raise ManifestError(
            f"runtime.requires_workspace {raw!r} is not a version like '0.1.63' or 'v0.1.63'")

    current_raw = os.environ.get("AW_WORKSPACE_VERSION", "").strip()
    current = _parse_version(current_raw)
    if current is None:
        log.info(
            "apps: requires_workspace %s not checked — AW_WORKSPACE_VERSION is %r",
            raw, current_raw)
        return
    if current < required:
        raise ManifestError(
            f"this app needs aw-workspace >= {raw}, but this workspace is "
            f"{current_raw} — update the workspace, or install an older version "
            f"of the app")


def _parse_version(value: str) -> tuple[int, ...] | None:
    """``v0.1.63`` / ``0.1.63`` -> ``(0, 1, 63)``. None if it isn't one.

    Deliberately not semver-complete: these are plain dotted integers with an
    optional leading ``v``, which is every version this project has ever
    stamped. A pre-release suffix would need a real parser, and inventing a
    half-correct one is how comparisons start quietly going the wrong way.
    """
    if not value:
        return None
    cleaned = value.lstrip("vV").strip()
    parts = cleaned.split(".")
    if not all(p.isdigit() for p in parts) or not parts:
        return None
    return tuple(int(p) for p in parts)

def _validate_host_power(runtime: dict[str, Any], tier: str,
                         permissions: list[str]) -> None:
    """``runtime.host_power`` / ``runtime.host_power_optional`` — shape + the
    two legs checkable at validate time.

    Both keys share identical rules here — shape, unknown-grant, tier,
    capability — because the only thing that tells them apart is the third
    leg, the host's own opt-in, which is deliberately not checked at
    validate time for either: a manifest is validated when it is authored
    and released, not only where it installs, and failing validation on a
    laptop with no ``/dev/kvm`` would make the app unreleasable rather than
    uninstallable-here. The host check happens at load, in
    :func:`src.apps.hostpower.resolve` (``host_power``, raises) and
    :func:`src.apps.hostpower.resolve_optional` (``host_power_optional``,
    drops).
    """
    from src.apps.hostpower import HostPowerError, expand, required_capabilities

    # Not wired for sidecars yet. Accepting the key and ignoring it would put
    # a companion container up without the device it asked for while the
    # manifest read as correct — the exact failure this whole feature exists
    # to make impossible. Refuse it instead, and say so.
    for spec in runtime.get("sidecars") or []:
        if isinstance(spec, dict) and (spec.get("host_power") or spec.get("host_power_optional")):
            raise ManifestError(
                f"runtime.sidecars[{spec.get('name')!r}].host_power is not "
                f"supported — only an app's own container can be elevated today"
            )

    for key in ("host_power", "host_power_optional"):
        declared = runtime.get(key)
        if declared is None:
            continue
        if not isinstance(declared, list) or not all(isinstance(g, str) for g in declared):
            raise ManifestError(f"runtime.{key} must be a list of grant-name strings")
        try:
            grants = expand(declared)
        except HostPowerError as exc:
            raise ManifestError(f"runtime.{key}: {exc}") from exc
        if not grants:
            continue
        # Only a Tier-2 app HAS a container to elevate. A Tier-1 app runs
        # inside the workspace process and already has exactly the
        # workspace's own access — granting it "kvm" would be a manifest key
        # that reads as a privilege and changes nothing, which is worse than
        # an error.
        if tier != "container":
            raise ManifestError(
                f"runtime.{key} only applies to tier=container apps — a "
                f"Tier-1 app runs in the workspace process and cannot be "
                f"elevated separately"
            )
        missing = [c for c in required_capabilities(grants) if c not in permissions]
        if missing:
            raise ManifestError(
                f"runtime.{key} {list(grants)} requires the "
                f"{sorted(missing)} permission(s)"
            )


def _validate_sidecars(runtime: dict[str, Any], permissions: list[str]) -> None:
    """Validate ``runtime.sidecars`` — companion containers of a Tier-2 app.

    Each needs a ``name`` (namespaced into ``aw-app-<app>-<name>``, so the
    same plain-directory-name constraint applies for a predictable DNS name)
    and an ``image``. ``port`` is optional: a database sidecar has nothing to
    expose to the workspace, only to its siblings on the podman network.
    """
    declared = runtime.get("sidecars")
    if declared is None:
        return
    if "containers:manage" not in permissions:
        raise ManifestError("runtime.sidecars requires the 'containers:manage' permission")
    if not isinstance(declared, list):
        raise ManifestError("runtime.sidecars must be a list")
    seen: set[str] = set()
    for entry in declared:
        if not isinstance(entry, dict):
            raise ManifestError("each runtime.sidecars entry must be an object")
        name = str(entry.get("name") or "").strip()
        if not name or not SLUG_RE.match(name):
            raise ManifestError(
                "each runtime.sidecars entry needs a lowercase alphanumeric-with-dashes 'name'"
            )
        if name in seen:
            raise ManifestError(f"duplicate runtime.sidecars name {name!r}")
        seen.add(name)
        if not str(entry.get("image") or "").strip():
            raise ManifestError(f"runtime.sidecars[{name!r}] needs an 'image'")
        port = entry.get("port")
        if port is not None and (
            not isinstance(port, int) or isinstance(port, bool) or port <= 0
        ):
            raise ManifestError(
                f"runtime.sidecars[{name!r}].port must be a positive integer"
            )

    ui_sidecar = runtime.get("ui_sidecar")
    if ui_sidecar is None:
        return
    if not isinstance(ui_sidecar, str) or not ui_sidecar.strip():
        raise ManifestError("runtime.ui_sidecar must be a non-empty string")
    ui_sidecar = ui_sidecar.strip()
    if ui_sidecar not in seen:
        raise ManifestError(
            f"runtime.ui_sidecar {ui_sidecar!r} names no declared sidecar "
            f"(have {sorted(seen)})"
        )
    # The proxy has to have somewhere to connect TO. A sidecar with no port
    # is one nothing outside its own network reaches (a database), and
    # pointing the app's public subdomain at it would mount a proxy to
    # port 0 — a 502 on every request, with a manifest that read as correct.
    for entry in declared:
        if str(entry.get("name") or "").strip() == ui_sidecar and not entry.get("port"):
            raise ManifestError(
                f"runtime.ui_sidecar {ui_sidecar!r} must declare a 'port' — "
                f"it is what the app's reverse proxy connects to"
            )


def _validate_publish(runtime: dict[str, Any], tier: str,
                      permissions: list[str]) -> None:
    declared = runtime.get("publish")
    if declared is None:
        return
    if tier != "container" or "containers:manage" not in permissions:
        raise ManifestError("runtime.publish requires tier=container and containers:manage")
    if not isinstance(declared, list):
        raise ManifestError("runtime.publish must be a list")
    # The container supervisor is the canonical range parser; invoke it here
    # so malformed or colliding bindings fail at install, before image pull.
    try:
        from src.apps.containers import _publish_ports
        _publish_ports(declared)
    except Exception as exc:
        raise ManifestError(f"invalid runtime.publish: {exc}") from exc


# Framework config key that is the owner's explicit, per-install approval of an
# app's declared ``public_paths``. Declaring the paths and holding
# ``routes:public`` is the app ASKING; this flag is the owner SAYING YES. Both
# aw-workspace's IdentityGuard and aw-backend's tunnel edge read it, the edge
# from the cloud registry row the config modal already writes to.
PUBLIC_PATHS_APPROVED_KEY = "public_paths_approved"

# One safe path segment: no dots-only segment, no wildcard/query/fragment
# characters. Paths are matched EXACTLY (no prefix semantics), so a declared
# path can never cover more than the one URL it names.
_PUBLIC_PATH_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_\-.~]+$")


def _validate_public_path(path: Any, slug: str) -> None:
    """Refuse a ``public_paths`` entry that is not one exact path under the app.

    The entry is the FULL request path (``/api/apps/<slug>/webhooks``), which
    is what both enforcement points compare against: IdentityGuard on the
    workspace and the tunnel edge in aw-backend. It must sit strictly below
    the app's own mount — the mount root itself would be the whole app, which
    is what ``config.public`` already is and exactly what this exists to avoid.
    """
    prefix = f"/api/apps/{slug}/"
    if not isinstance(path, str) or not path.startswith(prefix):
        raise ManifestError(
            f"public_paths entry {path!r} must be a full path under {prefix!r}"
        )
    rest = path[len(prefix):]
    segments = rest.split("/")
    if not rest or any(not seg for seg in segments) or any(
        seg in (".", "..") or not _PUBLIC_PATH_SEGMENT_RE.match(seg)
        for seg in segments
    ):
        raise ManifestError(
            f"public_paths entry {path!r} must be one exact path (no wildcards, "
            f"empty segments, '.'/'..', trailing slash or query) below {prefix!r}"
        )


def validate_manifest(data: dict[str, Any]) -> Manifest:
    """Validate a parsed manifest dict against the v1 schema; return a Manifest.

    Raises :class:`ManifestError` with a precise message on the first problem.
    """
    if not isinstance(data, dict):
        raise ManifestError("manifest must be a JSON object")

    mv = data.get("manifest_version")
    if mv != 1:
        raise ManifestError(f"manifest_version must be 1, got {mv!r}")

    slug = data.get("id")
    if not isinstance(slug, str) or not SLUG_RE.match(slug):
        raise ManifestError(
            f"id must match {SLUG_RE.pattern} (got {slug!r})"
        )

    name = data.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ManifestError("name is required and must be a non-empty string")

    version = data.get("version")
    if not isinstance(version, str) or not SEMVER_RE.match(version):
        raise ManifestError(f"version must be semver MAJOR.MINOR.PATCH (got {version!r})")

    tier = data.get("tier")
    if tier not in TIERS:
        raise ManifestError(f"tier must be one of {sorted(TIERS)} (got {tier!r})")

    runtime = data.get("runtime", {})
    if not isinstance(runtime, dict):
        raise ManifestError("runtime must be an object")
    if tier == "inprocess" and not str(runtime.get("entrypoint", "")).strip():
        raise ManifestError("inprocess apps require runtime.entrypoint (\"module:Class\")")
    if tier == "inprocess" and ":" not in str(runtime.get("entrypoint", "")):
        raise ManifestError("runtime.entrypoint must be \"module:ClassName\"")
    if tier == "container":
        if not str(runtime.get("image", "")).strip():
            raise ManifestError("container apps require runtime.image")
        if not isinstance(runtime.get("port"), int) or runtime.get("port") <= 0:
            raise ManifestError("container apps require a positive integer runtime.port")

    # Dual-mode standalone block (ADR "Apps Own Their Front + Back Routes"
    # Decision 4) — optional, but if present must have the right shape.
    standalone = runtime.get("standalone")
    if standalone is not None:
        if not isinstance(standalone, dict):
            raise ManifestError("runtime.standalone must be an object")
        module = standalone.get("module")
        if not isinstance(module, str) or not module.strip():
            raise ManifestError("runtime.standalone.module must be a non-empty string")
        port = standalone.get("default_port")
        if not isinstance(port, int) or isinstance(port, bool) or port <= 0:
            raise ManifestError("runtime.standalone.default_port must be a positive integer")

    permissions = data.get("permissions", [])
    if not isinstance(permissions, list) or not all(isinstance(p, str) for p in permissions):
        raise ManifestError("permissions must be a list of strings")
    for perm in permissions:
        if not is_valid_capability(perm):
            raise ManifestError(
                f"unknown permission {perm!r} — this permission may be newer "
                f"than your workspace's core; try updating your workspace "
                f"first. Still failing after an update? The manifest likely "
                f"has a typo in the permission name."
            )
    if tier == "container" and "containers:manage" not in permissions:
        raise ManifestError("container apps require the 'containers:manage' permission")

    contributes = data.get("contributes", {})
    if not isinstance(contributes, dict):
        raise ManifestError("contributes must be an object")

    # Any app that mounts routes must declare the capability (ADR Decision 4).
    if contributes.get("routes") and "routes:register" not in permissions:
        raise ManifestError("contributes.routes requires the 'routes:register' permission")

    # local_paths (agent-driven localhost bypass) requires 'routes:local'
    # (ADR "Apps Own Their Front + Back Routes" Decision 2).
    routes = contributes.get("routes", [])
    if not isinstance(routes, list):
        raise ManifestError("contributes.routes must be a list")
    has_local_paths = any(
        isinstance(r, dict) and r.get("local_paths") for r in routes
    )
    if has_local_paths and "routes:local" not in permissions:
        raise ManifestError(
            "contributes.routes[].local_paths requires the 'routes:local' permission"
        )
    for route in routes:
        if isinstance(route, dict) and "public_paths" in route:
            if not isinstance(route["public_paths"], list):
                raise ManifestError(
                    "contributes.routes[].public_paths must be a list of paths"
                )
            for path in route["public_paths"]:
                _validate_public_path(path, slug)
            if route.get("public_paths") and "routes:public" not in permissions:
                raise ManifestError(
                    "contributes.routes[].public_paths requires the "
                    "'routes:public' permission"
                )

    for win in contributes.get("windows", []):
        if not isinstance(win, dict) or not win.get("id"):
            raise ManifestError("each contributes.windows entry needs an 'id'")
        if not str(win.get("id", "")).startswith(f"{slug}."):
            raise ManifestError(
                f"window id {win.get('id')!r} must be namespaced under '{slug}.'"
            )

    try:
        validate_event_hooks(contributes, slug, permissions)
    except ValueError as exc:
        raise ManifestError(str(exc)) from exc
    try:
        validate_window_chrome(contributes)
    except ValueError as exc:
        raise ManifestError(str(exc)) from exc
    declared_window_ids = {
        win.get("id") for win in contributes.get("windows", []) if isinstance(win, dict)
    }
    for hook in contributes.get("event_hooks", []):
        window_id = hook["action"]["window"]
        if window_id not in declared_window_ids:
            raise ManifestError(
                f"contributes.event_hooks action references undeclared window {window_id!r}")

    for skill in contributes.get("skills", []):
        if not isinstance(skill, dict) or not skill.get("id") or not skill.get("path"):
            raise ManifestError("each contributes.skills entry needs an 'id' and a 'path'")

    knowledge = contributes.get("knowledge")
    if knowledge is not None:
        if not isinstance(knowledge, dict) or not str(knowledge.get("path") or "").strip():
            raise ManifestError("contributes.knowledge must be an object with a non-empty 'path'")

    agents_md = contributes.get("agents_md")
    if agents_md is not None:
        if not isinstance(agents_md, dict) or not str(agents_md.get("path") or "").strip():
            raise ManifestError("contributes.agents_md must be an object with a non-empty 'path'")

    tasks = contributes.get("tasks", [])
    if tasks and "tasks:contribute" not in permissions:
        raise ManifestError("contributes.tasks requires the 'tasks:contribute' permission")
    if not isinstance(tasks, list):
        raise ManifestError("contributes.tasks must be a list")
    for task in tasks:
        if not isinstance(task, dict) or not task.get("name"):
            raise ManifestError("each contributes.tasks entry needs a 'name'")
        # The name IS the identity of a contributed task (see
        # ``src/apps/tasks.py``) — a blank or whitespace-only one would make
        # every such task collide on the same empty key.
        if not str(task["name"]).strip():
            raise ManifestError("contributes.tasks[].name must not be blank")
        task_type = task.get("type", "terminal")
        if task_type not in CONTRIBUTED_TASK_TYPES:
            raise ManifestError(
                f"contributes.tasks[].type must be one of "
                f"{', '.join(repr(t) for t in CONTRIBUTED_TASK_TYPES)} "
                f"(got {task_type!r})"
            )
        if task_type == "agentic_output" and not task.get("command"):
            raise ManifestError("an 'agentic_output' task needs a 'command'")
        if task_type == "terminal" and not task.get("prompt"):
            raise ManifestError("a 'terminal' task needs a 'prompt'")
        # An 'agent_prompt' task dispatches to an Agents Platform agent, so it
        # needs both the prompt to send and the slug to send it to. Validating
        # the slug's presence here (rather than letting the tasks app create a
        # task that can never fire) keeps the failure at install time, where
        # there is someone to read it — an unroutable schedule that only fails
        # at 03:00 is exactly the silent degradation this workspace is prone to.
        if task_type == "agent_prompt":
            if not task.get("prompt"):
                raise ManifestError("an 'agent_prompt' task needs a 'prompt'")
        # 'agentic_output' dispatches to an agent too — only on a notable exit
        # code, but through the identical path (manager.py::_run_agentic_output
        # bails with "no agent_slug configured" *before* running the command).
        # This check used to cover 'agent_prompt' alone, so aw-app-crispal's
        # "Arvin History Cleanup" seeded a row with agent_slug NULL and every
        # fire died on that guard, never running the cleanup (2026-08-15).
        # aw-app-tasks rejects the same shape over its REST API — a task the
        # user cannot create by hand must not be reachable by seeding either.
        if task_type in ("agent_prompt", "agentic_output"):
            if not str(task.get("agent_slug") or "").strip():
                raise ManifestError(f"an '{task_type}' task needs an 'agent_slug'")
        if not isinstance(task.get("schedules", []), list):
            raise ManifestError("contributes.tasks[].schedules must be a list")

    _validate_contributed_agents(contributes, permissions)
    _validate_gateway_profiles(contributes)
    _validate_mcp_indexing(contributes)
    _validate_contributed_repos(contributes, permissions)
    _validate_sidecars(runtime, permissions)
    _validate_publish(runtime, tier, permissions)
    _validate_host_power(runtime, tier, permissions)
    _validate_requires_workspace(runtime)

    config_schema = data.get("config_schema", {})
    if not isinstance(config_schema, dict):
        raise ManifestError("config_schema must be an object")
    for key, spec in (config_schema.get("properties") or {}).items():
        if not isinstance(spec, dict) or "x-generate" not in spec:
            continue
        kind = spec.get("x-generate")
        if kind not in CONFIG_GENERATORS:
            raise ManifestError(
                f"config_schema.{key}.x-generate must be one of "
                f"{', '.join(repr(g) for g in CONFIG_GENERATORS)} (got {kind!r})")
        # A literal default would win on first install and the generator would
        # then never fire (it only mints when the value is empty) — so the app
        # would silently keep shipping the same baked-in credential it was
        # trying to stop shipping.
        if "default" in spec:
            raise ManifestError(
                f"config_schema.{key} cannot set both 'default' and "
                f"'x-generate' — the default would always win")

    publisher = data.get("publisher", DEFAULT_PUBLISHER)
    if not isinstance(publisher, str) or not publisher.strip():
        raise ManifestError("publisher must be a non-empty string")

    resource_estimate_in = data.get("resource_estimate", {})
    if not isinstance(resource_estimate_in, dict):
        raise ManifestError("resource_estimate must be an object")
    resource_estimate = {**DEFAULT_RESOURCE_ESTIMATE, **resource_estimate_in}
    # CPU is a traffic-light level; memory/disk are free-form size estimates
    # (or "-"). Normalize memory/disk to a string so the UI can render them raw.
    if resource_estimate.get("cpu") not in RESOURCE_LEVELS:
        raise ManifestError(
            f"resource_estimate.cpu must be one of {sorted(RESOURCE_LEVELS)} "
            f"(got {resource_estimate.get('cpu')!r})"
        )
    for key in ("memory", "disk"):
        val = resource_estimate.get(key)
        if not isinstance(val, str) or not val.strip():
            raise ManifestError(
                f"resource_estimate.{key} must be a non-empty string "
                f'(a size estimate like "~200 MB" or "-"; got {val!r})'
            )

    return Manifest(
        id=slug,
        name=name,
        version=version,
        tier=tier,
        manifest_version=mv,
        description=str(data.get("description", "")),
        runtime=runtime,
        permissions=permissions,
        contributes=contributes,
        config_schema=config_schema,
        dependencies=data.get("dependencies", {}) or {},
        migrations=data.get("migrations", {}) or {},
        publisher=publisher,
        resource_estimate=resource_estimate,
        raw=data,
    )


def load_manifest(package_dir: str) -> Manifest:
    """Read + validate ``<package_dir>/aw-app.json``."""
    path = os.path.join(package_dir, "aw-app.json")
    if not os.path.isfile(path):
        raise ManifestError(f"no aw-app.json at {package_dir}")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except json.JSONDecodeError as e:
        raise ManifestError(f"aw-app.json is not valid JSON: {e}") from e
    return validate_manifest(data)
