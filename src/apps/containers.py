"""Tier-2 container supervisor (ADR contribution point ``containers``, gated by
the ``containers:manage`` capability) — Phase 6.

Mirrors :class:`src.apps.services.ServiceSupervisor`, but instead of a local
subprocess it drives a **container engine** over its Docker-API socket. In BYOD
deployments that engine is the host's *rootless* podman (socket at
``/run/user/<uid>/podman/podman.sock``), which speaks the Docker API — so the
Python ``docker`` SDK talks to it unchanged. The socket path is injected via
``AW_CONTAINER_SOCKET``; without it Tier-2 is simply unavailable (``available``
is False) and the runtime refuses to load a ``tier: container`` app.

One container per app (the Tier-2 unit): deterministic name ``aw-app-<slug>``,
keyed by ``app_id``. The supervisor pulls the image if missing, applies the
manifest's ``run_flags`` (e.g. ``--shm-size=1g``) and ``resources`` (mem/cpu),
and — so the workspace can reach it — attaches it to the shared podman network
(``AW_CONTAINER_NETWORK``) and addresses it by name, mirroring how the workspace
already reaches its postgres/redis siblings.

Elevated device access (``/dev/kvm`` for a guest VM, ``/dev/net/tun`` for its
NIC) is NOT expressible as a run flag and never has been — ``--privileged`` is
rejected here whatever asks for it. It goes through ``runtime.host_power``
instead, which additionally requires a matching high-risk capability and the
BYOD host's own opt-in; see :mod:`src.apps.hostpower`. A container with no
resolved grant is created exactly as before: ``privileged=False``, no devices,
no added capabilities.

Registration is JOURNALED by the runtime so uninstall stops + removes the
container (reverse replay) — no orphan containers survive an uninstall.
"""
from __future__ import annotations

import grp
import logging
import os
import re
import shlex
import socket
import subprocess
from typing import Any

from src.apps import hostpower

log = logging.getLogger(__name__)


class ContainerError(RuntimeError):
    pass


_ENV_PLACEHOLDER = re.compile(r"^\$\{(config|env|app|data)\.([A-Za-z_][A-Za-z0-9_.]*)\}$")
#: ``${a.b|c.d}`` — try each source left to right, first non-empty wins.
_ENV_PLACEHOLDER_CHAIN = re.compile(
    r"^\$\{((?:config|env|app|data)\.[A-Za-z_][A-Za-z0-9_.]*"
    r"(?:\|(?:config|env|app|data)\.[A-Za-z_][A-Za-z0-9_.]*)+)\}$")


def app_public_url(app_id: str) -> str:
    """This app's own external URL, e.g. ``https://crispal.app.aw.workspace...``.

    Composed, not stored. A standalone app served through the tunnel edge sits
    at ``<app_id>.app.<slug>.<base_domain>``, mirroring the API's
    ``api.<slug>.<base_domain>`` (see src/api/workspace_url.py).

    This exists because the alternative — a config value someone types in —
    cannot have a sensible manifest default: the URL contains the workspace
    slug, so any literal is right for exactly one workspace and wrong
    everywhere else. aw-app-crispal shipped
    ``site_url: "http://aw-app-crispal-wordpress:10002"`` as its default,
    which is the CONTAINER hostname; when the app's config was reset to
    schema defaults (2026-08-14) WordPress began emitting every asset URL
    against a host no browser can reach, and the storefront rendered with no
    CSS and no jQuery. Derived beats stored: nothing to lose on a reinstall.
    """
    from src.api import workspace_url

    slug = os.environ.get(workspace_url.SLUG_ENV_VAR, "").strip()
    if not slug or not app_id:
        return ""
    return f"https://{app_id}.app.{slug}.{workspace_url.base_domain()}"


def workspace_public_url() -> str:
    """The workspace UI's own external origin, ``https://<slug>.<base_domain>``.

    Empty when the slug is unknown. Exists so an embedded app can name
    exactly this workspace (e.g. as a CSP ``frame-ancestors`` entry) rather
    than a wildcard that would also admit sibling workspaces.
    """
    from src.api import workspace_url

    slug = os.environ.get(workspace_url.SLUG_ENV_VAR, "").strip()
    if not slug:
        return ""
    return f"https://{slug}.{workspace_url.base_domain()}"


def app_data_owner(app_id: str) -> tuple[int, int]:
    """``(uid, gid)`` currently owning this app's ``$AW_APP_DATA`` directory.

    Exists so an image that runs its payload as a fixed non-root user
    (linuxserver.io's ``abc``, driven by ``PUID``/``PGID``) can be told which
    uid its bind-mounted ``/config`` actually belongs to, instead of the
    manifest hardcoding a number that is only right on the host it was
    written on.

    It has to be derived because that number is not stable. ``$AW_APP_DATA``
    lives at ``<AW_WORKSPACE_HOME>/data/<app_id>``, i.e. INSIDE the
    ``/opt/aw-workspace`` bind mount, and the layer that creates the
    workspace container recursively chowns that whole mount to the
    workspace's own uid on every boot/redeploy (2026-09-10 08:04 did exactly
    that; the chown itself is outside this repo, tracked on
    ``core:workspace-redeploy-chowns-app-data-dirs``). A manifest saying
    ``PUID=1000`` therefore describes ownership that the next redeploy
    silently invalidates — which is how aw-app-blender ended up with 367
    files under ``/config`` its own desktop user could not read. Deriving the
    value makes that outer chown a no-op: it chowns the tree to the uid
    ``abc`` is already going to be.

    Reads the CONTENTS, not the directory itself, and that distinction is the
    whole correctness of this function. A linuxserver.io image chowns its
    ``/config`` mount point to ``PUID:PGID`` on every boot, so the top-level
    directory always reports back the uid the container was last started
    with — statting it yields a self-fulfilling loop that re-derives the
    stale value forever and never converges on what the files underneath
    actually are. Measured live on 2026-09-10: after the sweep left all 418
    entries under aw-app-blender's data dir at 1001, its mount point had
    already been chowned back to 1000 by the image's own init, so statting it
    re-derived ``PUID=1000`` while every file the desktop needed stayed
    unreadable. The files are what ``abc`` must be able to read, so the files
    are what the answer has to come from.

    Modal rather than first-found: a boot chowns a handful of paths it
    manages (``/config/.config``, ``/config/.XDG``) to ``abc`` while the rest
    of the tree keeps whatever the sweep left, so any single entry can be
    unrepresentative. The majority owner is the one the app has to match.
    Direct children only — bounded work on every container start, and a
    recursive walk of a desktop's whole home directory would not change the
    verdict.

    Falls back through the empty-directory case (a first install has no
    contents yet, so the directory's own owner is the best signal), then the
    app data root's ancestors (``expand_env`` runs at ``runtime.py:1217``,
    before ``_container_volumes`` ``makedirs``'s the per-app dir at
    ``runtime.py:1597``, so on a first install it does not exist at all;
    ancestors sit in the same swept mount and carry the same ownership), and
    finally the calling process's own uid. That last fallback is not
    decoration: ``expand_env`` drops an unresolved placeholder entirely, and
    a linuxserver image with no ``PUID`` defaults to **911** — a third uid
    that owns nothing, strictly worse than the bug this fixes. The workspace
    process's uid is also the value the outer chown applies, so it is the
    right answer whenever nothing could be stat'ed.
    """
    from collections import Counter

    from src.apps import paths

    # workspace_home_path(), not workspace_home(): expansion must not have the
    # side effect of creating directories.
    home = paths.workspace_home_path()
    data_dir = os.path.join(home, "data", app_id)

    owners: Counter = Counter()
    try:
        with os.scandir(data_dir) as entries:
            for entry in entries:
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                owners[(st.st_uid, st.st_gid)] += 1
    except OSError:
        pass
    if owners:
        # Ties broken by lowest uid so the answer is stable across boots — an
        # arbitrary winner would flip PUID between restarts.
        return min(owners.items(), key=lambda kv: (-kv[1], kv[0]))[0]

    for probe in (data_dir, os.path.join(home, "data"), home):
        try:
            st = os.stat(probe)
        except OSError:
            continue
        return st.st_uid, st.st_gid
    return os.getuid(), os.getgid()


def expand_env(env: dict[str, Any] | None, config: dict[str, Any] | None,
               app_id: str = "") -> dict[str, str]:
    """Resolve ``runtime.env`` placeholders against an app's config.

    A container app's ``config_schema`` was previously write-only in
    practice: the user could fill in a field and nothing carried it into the
    container, because ``runtime.env`` was passed through verbatim. Every
    such app had to be started by hand with the right ``-e`` flags — which
    is exactly what a manifest is supposed to remove.

    Two placeholder forms, both whole-value (never interpolated into a larger
    string, so a literal ``$`` in a value is never mangled):

    * ``${config.<key>}`` — the app's own saved config value. This is the
      one that makes a ``config_schema`` field actually do something.
    * ``${env.<VAR>}``    — a variable from the workspace process, for
      values the workspace owns and the user shouldn't retype (its backend
      URL, its host token).
    * ``${app.url}``      — this app's own external URL, composed from the
      workspace slug and base domain (see :func:`app_public_url`).
    * ``${app.workspace_url}`` — the workspace UI's own origin
      (``https://<slug>.<base_domain>``), e.g. for a ``frame-ancestors`` entry.
    * ``${app.event_token}`` / ``${app.event_url}`` — this app's scoped
      credential and endpoint for manifest-declared shell events. These are
      primarily useful in ``mcp.template.json`` for a stdio MCP process that
      runs under the gateway rather than inside the app container.
    * ``${data.uid}`` / ``${data.gid}`` — who owns this app's
      ``$AW_APP_DATA`` directory right now, for images that take a ``PUID``/
      ``PGID`` (see :func:`app_data_owner`). Derived rather than declared,
      because the host uid owning that directory is rewritten on every
      workspace redeploy.

    Sources can be chained with ``|`` and the first non-empty one wins:
    ``${config.site_url|app.url}`` lets a user override the derived URL
    without forcing every install to store one.

    **An unresolved placeholder drops the variable entirely** rather than
    passing an empty string. That matters: images legitimately set their own
    ``ENV`` defaults, and injecting ``FOO=""`` would silently override a
    working default with nothing. Absent means "not configured", which is
    what the image's own fallback is for.
    """
    out: dict[str, str] = {}
    for key, raw in (env or {}).items():
        if not isinstance(raw, str):
            out[key] = str(raw)
            continue
        value = expand_value(raw, config, app_id)
        if value is None:
            log.debug("apps: env %s unresolved (%s) — leaving it unset", key, raw)
            continue
        out[key] = value
    return out


def expand_value(raw: str, config: dict[str, Any] | None,
                 app_id: str = "") -> str | None:
    """Resolve ONE placeholder-shaped string. ``None`` means unresolved.

    Split out of :func:`expand_env` so the same placeholder grammar can be
    applied outside ``runtime.env`` — see ``src/apps/mcp_template.py``, which
    walks an app's ``mcp.template.json`` with it. Keeping one implementation
    matters more than the indirection costs: an app author who learns
    ``${config.x|env.Y}`` in a manifest should not find a second, subtly
    different dialect one file over.

    A string with no placeholder is returned unchanged (never ``None``) —
    only a placeholder whose every source is empty resolves to ``None``.
    """
    config = config or {}

    def resolve(kind: str, name: str) -> Any:
        if kind == "config":
            return config.get(name)
        if kind == "env":
            return os.environ.get(name)
        if kind == "app":
            if name == "url":
                return app_public_url(app_id)
            if name == "workspace_url":
                return workspace_public_url()
            if name in ("event_token", "event_url"):
                # Lazy import: app_events imports workspace_host from this
                # module when it builds the URL.
                from src.apps.app_events import app_event_token, app_event_url

                return (app_event_token(app_id) if name == "event_token"
                        else app_event_url(app_id))
            return None
        if kind == "data":
            if name not in ("uid", "gid"):
                return None
            uid, gid = app_data_owner(app_id)
            return uid if name == "uid" else gid
        return None

    stripped = raw.strip()
    chain = _ENV_PLACEHOLDER_CHAIN.match(stripped)
    if chain:
        sources = [s.split(".", 1) for s in chain.group(1).split("|")]
    else:
        match = _ENV_PLACEHOLDER.match(stripped)
        if not match:
            return raw
        sources = [list(match.groups())]

    for kind, name in sources:
        value = resolve(kind, name)
        if value is not None and value != "":
            return str(value)
    return None


def _registry_host(image: str) -> str:
    """Registry an image reference points at, ``docker.io`` when implicit.

    An image ref's first path segment is the registry only if it looks like
    a host (contains a dot or a port, or is ``localhost``) — ``tekflox/foo``
    is a Docker Hub namespace, ``ghcr.io/tekflox/foo`` is not.
    """
    head = image.split("/", 1)[0]
    if "." in head or ":" in head or head == "localhost":
        return head
    return "docker.io"


def _normalize_arch(raw: str | None) -> str:
    """GOARCH-style spelling (``amd64``/``arm64``) for an engine or image
    architecture string.

    ``docker version``/``docker inspect`` report the kernel's own uname
    spelling (``x86_64``, ``aarch64``); the OCI platform string — what
    ``images.pull(platform=...)`` and a manifest list itself use — is
    GOARCH. Normalizing once here means every caller compares the same
    spelling instead of each re-deriving its own mapping.
    """
    raw = (raw or "").strip().lower()
    return {"x86_64": "amd64", "aarch64": "arm64"}.get(raw, raw)


#: Manifest-list "no build for this platform" wording, from the two engines
#: BYOD hosts actually run (containers-image/podman, and the Docker Engine).
#: A maintenance point across podman upgrades — see the structural backstop
#: in ``ContainerSupervisor.start()``, which does not depend on this staying
#: accurate: a drifted string degrades to one extra failed pull, not a
#: broken first start.
_ARCH_MISMATCH_MARKERS = (
    "no image found in manifest list",
    "no matching manifest",
)


def _is_arch_mismatch(err: Exception) -> bool:
    text = str(err).lower()
    return any(marker in text for marker in _ARCH_MISMATCH_MARKERS)


#: Kill switch for versioned app images. Default on; "0"/"false"/"off" restores
#: the old behaviour of running exactly the image the manifest names.
VERSIONED_IMAGES_ENV = "AW_APP_VERSIONED_IMAGES"

_NOT_FOUND_MARKERS = ("manifest unknown", "name unknown", "not found", "no such image", "404")


def _versioned_images_enabled() -> bool:
    return os.environ.get(VERSIONED_IMAGES_ENV, "1").strip().lower() not in ("0", "false", "off", "no")


def versioned_image(image: str, version: str | None) -> str | None:
    """``repo:v<version>`` when ``image`` names a mutable ``latest`` (or no tag) and the
    installed manifest version is known; None when the declared image is already pinned.

    The installed version selects the artifact: a mutable tag is never resolved at runtime,
    so an app container cannot run a build newer than the manifest that describes it.
    """
    if not version or not image or "@" in image:
        return None
    last = image.rsplit("/", 1)[-1]
    repo, sep, tag = image.rpartition(":") if ":" in last else (image, "", "")
    if sep and tag != "latest":
        return None
    return f"{repo}:{version if version.startswith('v') else 'v' + version}"


def _is_tag_not_found(err: Exception) -> bool:
    """A registry that answered 'no such tag' — distinct from a registry that did not answer.

    docker-py discards streamed pull errors and then inspects the local image, so an outage plus a
    cache miss surfaces as ImageNotFound: that proves nothing about the registry and is NOT a 404.
    """
    from docker.errors import ImageNotFound, NotFound
    if isinstance(err, ImageNotFound):
        return False
    if isinstance(err, NotFound) or getattr(err, "status_code", None) == 404:
        return True
    return any(m in str(err).lower() for m in _NOT_FOUND_MARKERS)


def _pull_ref(pull_client, ref: str, auth, engine_arch: str) -> None:
    """Pull ``ref``; on a non-amd64 engine retry once under amd64 emulation after any failure that
    is not a confirmed missing tag (error wording for an arch mismatch varies across engines)."""
    try:
        pull_client.images.pull(ref, auth_config=auth)
    except Exception as exc:  # noqa: BLE001
        if engine_arch and engine_arch != "amd64" and (_is_arch_mismatch(exc) or not _is_tag_not_found(exc)):
            try:
                pull_client.images.pull(ref, platform="linux/amd64", auth_config=auth)
                return
            except Exception:  # noqa: BLE001
                pass
        raise


def _pull_image(pull_client, ref: str, auth, platform: str | None = None) -> None:
    """Pull ``ref`` in ONE attempt, raising the engine's own error on failure.

    docker-py's ``images.pull`` discards the streamed ``error`` entries, then looks the image up
    locally: a failed pull surfaces as a 404 about the *lookup* (auth/DNS/network/disk lost), or
    even returns a stale cached image after a streamed error. Consuming the low-level stream
    ourselves keeps the real message, never replays the pull, and never swallows an error.
    A client without the low-level API (test fakes) falls back to ``images.pull``.
    """
    api = getattr(pull_client, "api", None)
    if api is None or not hasattr(api, "pull"):
        kwargs = {"platform": platform} if platform else {}
        pull_client.images.pull(ref, auth_config=auth, **kwargs)
        return
    kwargs = {"stream": True, "decode": True, "auth_config": auth}
    if platform:
        kwargs["platform"] = platform
    for entry in api.pull(ref, **kwargs):
        if isinstance(entry, dict) and (entry.get("error") or entry.get("errorDetail")):
            detail = entry.get("errorDetail") or {}
            raise RuntimeError(str(entry.get("error") or detail.get("message") or detail))


def _registry_auth(image: str) -> dict | None:
    """Credentials for pulling ``image``, or None to pull anonymously.

    A private app image (published alongside a private marketplace) can't be
    pulled anonymously, and an unauthenticated pull fails in a way that looks
    like "registry unreachable" — the app then silently starts from a stale
    cached image, or not at all. See ``marketplace.registry_credential``.
    """
    try:
        from src.api.marketplace import registry_credential

        cred = registry_credential(_registry_host(image))
    except Exception as e:  # noqa: BLE001 — never block a public pull on this
        log.debug("apps: registry credential lookup failed for %s (%s)", image, e)
        return None
    if not cred:
        return None
    log.info("apps: using a marketplace credential to pull %s", image)
    return {"username": cred[0], "password": cred[1]}


def _parse_run_flags(run_flags: list[str] | None, app_id: str = "",
                     expand: bool = False) -> dict:
    """Map a manifest's ``run_flags_needed`` CLI flags to ``docker`` SDK kwargs.

    Only the small, safe subset apps actually need is understood; ``--privileged``
    is rejected outright (Tier-2 trust rule). An unknown flag raises rather than
    being silently dropped, so a manifest can't quietly ask for something the
    supervisor won't honor.

    ``--privileged`` stays rejected here even now that ``runtime.host_power``
    exists, because this channel carries none of that one's checks: a run flag
    is not matched against a capability and not matched against the host's
    opt-in, so honouring it would be a way around both.

    ``--user`` is NOT in that class and is allowed. Container-root is already
    what every ``USER``-less image gets today (core runs several), so this flag
    only selects among identities an image author could have baked in with a
    ``USER`` line anyway, and it bypasses no capability and no host opt-in —
    which is the actual admission rule the paragraph above states.

    It exists for the inverse of ``$AW_APP_DATA``'s ownership problem. An image
    that runs as a fixed non-root uid (``otel/opentelemetry-collector-contrib``
    is ``USER 10001:10001``) cannot write the bind-mounted data directory core
    creates for it, because that directory belongs to the workspace's own uid
    at mode 0755 — measured on 2026-10-06, where it crash-looped
    aw-app-signoz-connector's ``file_storage`` queue on "permission denied".
    Moving the PROCESS to the directory's uid is the only fix that survives:
    chowning the directory to a manifest-declared uid gets re-broken by the
    sweep that recursively chowns the whole mount to the workspace uid on every
    redeploy (see :func:`app_data_owner`, ``core:workspace-redeploy-chowns-app-
    data-dirs``). So the manifest declares the derived value, not a literal::

        "run_flags_needed": ["--user=${data.uid}:${data.gid}"]

    ``expand`` is the register/start split, and it is load-bearing.
    :meth:`ContainerSupervisor.register` validates run flags up front so a bad
    manifest fails at register rather than at run — but ``${data.uid}`` must
    not be *resolved* there, because ``expand_env`` runs before
    ``_container_volumes`` creates the per-app directory on a first install, so
    the number would be derived from a directory that does not exist yet.
    Register therefore shape-checks only (``expand=False``, the default) and
    :meth:`start` resolves (``expand=True``), by which point the directory is
    real.
    """
    kwargs: dict = {}
    for flag in run_flags or []:
        name, _, value = flag.partition("=")
        if name in ("--privileged",):
            raise ContainerError(
                "run flag --privileged is not allowed for Tier-2 apps — declare "
                "runtime.host_power: [\"privileged\"] plus the 'host:privileged' "
                "permission instead, which also requires the host's own opt-in")
        if name == "--shm-size":
            if not value:
                raise ContainerError("--shm-size requires a value (e.g. --shm-size=1g)")
            kwargs["shm_size"] = value
        elif name == "--user":
            if not value:
                raise ContainerError(
                    "--user requires a value (e.g. --user=${data.uid}:${data.gid})")
            if not expand:
                continue
            # Expanded per half, not as one string: the placeholder grammar is
            # deliberately WHOLE-VALUE (see expand_value), so
            # "${data.uid}:${data.gid}" matches nothing and would pass straight
            # through to docker as that literal text. uid and gid are two
            # values that happen to share a flag.
            resolved: list[str] = []
            for part in value.split(":", 1):
                one = expand_value(part, None, app_id)
                if one is None or not one.strip():
                    resolved = []
                    break
                resolved.append(one.strip())
            if not resolved:
                # Unresolvable means "run as the image's own user", matching
                # expand_env's convention that an unresolved placeholder drops
                # the variable instead of forcing an empty one. Passing "" to
                # docker would be read as uid 0 — silently promoting the app to
                # container root is the one outcome worse than not honouring
                # the flag at all.
                log.warning("apps: %s --user=%s unresolved — leaving the image's "
                            "own user in place", app_id or "?", value)
                continue
            kwargs["user"] = ":".join(resolved)
        else:
            raise ContainerError(f"unsupported run flag {name!r}")
    return kwargs


def _resource_kwargs(resources: dict | None) -> dict:
    """Map ``runtime.resources`` (``{"cpus": 0.5, "mem_mb": 512}``) to hard limits."""
    kwargs: dict = {}
    if not resources:
        return kwargs
    mem_mb = resources.get("mem_mb")
    if mem_mb:
        kwargs["mem_limit"] = f"{int(mem_mb)}m"
    cpus = resources.get("cpus")
    if cpus:
        kwargs["nano_cpus"] = int(float(cpus) * 1_000_000_000)
    return kwargs


#: Docker-API ``/info`` flags -> the limit kinds they gate. Podman's compat
#: endpoint reports the same keys; a key the engine does not report at all is
#: treated as "enforced" (we only drop on an explicit ``False``).
_LIMIT_INFO_KEYS = {"memory": "MemoryLimit", "cpu": "CpuCfsQuota", "pids": "PidsLimit"}

#: ``pids_limit`` meaning "no limit" through the Docker API. podman applies its
#: own default of 2048 to a container that sends none, and that default needs
#: the ``pids`` controller — absent on an engine without cgroup delegation, so
#: even a container with NO limits fails to start there. -1 is the documented
#: "unlimited" on docker (0 is "unset" there, also unlimited, but -1 is explicit).
UNLIMITED_PIDS = -1

#: Podman without the ``pids`` controller REFUSES -1 ("controller `pids` is not
#: available"); only 0 starts (measured on Podman 6.0.2, card 4295bf3b). Podman
#: reads 0 as "do not set a pids limit", which is the unlimited we want.
class _SentZero(int):
    """``0`` that docker-py still serializes.

    docker-py 7.1 guards ``PidsLimit`` with ``if pids_limit:``, so a plain 0 is
    dropped from the create request and Podman falls back to its 2048 default
    (which needs the missing controller). A truthy int subclass passes the guard
    and JSON-encodes as ``0``.
    """

    def __bool__(self) -> bool:
        return True


UNLIMITED_PIDS_PODMAN = _SentZero(0)

#: Container label naming the limit kinds a start had to drop (comma-separated).
LIMITS_DROPPED_LABEL = "aw.limits-dropped"

#: Engine start errors that mean "a cgroup controller is missing", i.e. a
#: retry without limits can succeed. Matches crun's wording.
_CGROUP_ERROR_RE = re.compile(
    r"(open [`'\"]?(memory|cpu|pids)[.\w]*[`'\"]? for writing"
    r"|controller [`'\"]?\S+?[`'\"]? is not available"
    r"|cgroup.*(controller|delegat))", re.IGNORECASE)


def unenforceable_limits(info: dict | None) -> set[str]:
    """Limit kinds (``memory``/``cpu``/``pids``) the engine says it cannot enforce."""
    info = info or {}
    return {kind for kind, key in _LIMIT_INFO_KEYS.items() if info.get(key) is False}


def unlimited_pids_for(client) -> int:
    """The "no pids limit" value this engine accepts: 0 on Podman, -1 otherwise.

    Fails to the Docker value when the engine cannot be identified.
    """
    try:
        comps = (client.version() or {}).get("Components") or []
        if any("podman" in str(c.get("Name", "")).lower() for c in comps):
            return UNLIMITED_PIDS_PODMAN
    except Exception:  # noqa: BLE001 — best-effort probe
        pass
    return UNLIMITED_PIDS


def _drop_limits(kwargs: dict, kinds: set[str],
                 unlimited_pids: int = UNLIMITED_PIDS,
                 engine_default_pids: bool = False) -> set[str]:
    """Remove limits of ``kinds`` from ``kwargs`` in place.

    Returns the kinds that were actually present (what the operator lost).
    ``pids`` is replaced by an explicit unlimited value rather than removed,
    because omitting it makes the engine apply its own default limit.
    ``engine_default_pids`` also reports ``pids`` when none was set: the caller
    has evidence the engine's default cap (Podman 2048) applied and is now lost.
    """
    dropped: set[str] = set()
    if "memory" in kinds and kwargs.pop("mem_limit", None) is not None:
        dropped.add("memory")
    if "cpu" in kinds and kwargs.pop("nano_cpus", None) is not None:
        dropped.add("cpu")
    if "pids" in kinds:
        if kwargs.get("pids_limit") not in (None, UNLIMITED_PIDS, UNLIMITED_PIDS_PODMAN):
            dropped.add("pids")
        elif engine_default_pids and "pids_limit" not in kwargs:
            dropped.add("pids")
        kwargs["pids_limit"] = unlimited_pids
    return dropped


def _engine_message(exc: Exception) -> str:
    """The engine's own explanation, without docker-py's HTTP wrapper."""
    explanation = getattr(exc, "explanation", None)
    if explanation:
        return str(explanation).strip()
    text = str(exc)
    m = re.search(r'"message":\s*"([^"]+)"', text)
    return (m.group(1) if m else text).strip()


def _port_range(value: int | str, label: str) -> list[int]:
    """Expand one port or an inclusive ``start-end`` range."""
    raw = str(value).strip()
    if "-" in raw:
        left, right = raw.split("-", 1)
    else:
        left = right = raw
    try:
        start, end = int(left), int(right)
    except ValueError as exc:
        raise ContainerError(f"{label} must be a port or port range") from exc
    if not (1 <= start <= end <= 65535):
        raise ContainerError(f"{label} must be within 1..65535")
    if end - start > 1000:
        raise ContainerError(f"{label} range may contain at most 1001 ports")
    return list(range(start, end + 1))


def _publish_ports(publish: list[dict] | None) -> dict[str, int]:
    """Translate manifest ``runtime.publish`` into docker SDK port bindings."""
    ports: dict[str, int] = {}
    occupied: set[tuple[int, str]] = set()
    for entry in publish or []:
        protocol = str(entry.get("protocol") or "tcp").lower()
        if protocol not in {"tcp", "udp"}:
            raise ContainerError("published port protocol must be tcp or udp")
        inside = _port_range(entry.get("container"), "container port")
        outside = _port_range(entry.get("host", entry.get("container")), "host port")
        if len(inside) != len(outside):
            raise ContainerError("container and host port ranges must have equal length")
        for container_port, host_port in zip(inside, outside):
            binding = (host_port, protocol)
            if binding in occupied:
                raise ContainerError(f"duplicate host port {host_port}/{protocol}")
            occupied.add(binding)
            ports[f"{container_port}/{protocol}"] = host_port
    return ports


class _Container:
    def __init__(self, app_id: str, image: str, port: int,
                 run_flags: list[str] | None, resources: dict | None,
                 env: dict | None, network: str | None,
                 volumes: dict[str, dict] | None = None,
                 container_name: str | None = None,
                 host_power: tuple[str, ...] | None = None,
                 publish: list[dict] | None = None,
                 emit_app_events: bool = False,
                 version: str | None = None) -> None:
        self.app_id = app_id
        self.image = image
        #: Installed manifest version; selects ``repo:v<version>`` when ``image`` is ``latest``.
        self.version = version
        #: Image actually run by the last start(), and why it is not the versioned one (else None).
        self.running_image: str | None = None
        self.image_fallback: str | None = None
        # 0 for a sidecar with nothing to expose — a database is dialled by
        # its siblings on the podman network, never reverse-proxied.
        self.port = int(port or 0)
        self.run_flags = list(run_flags or [])
        self.resources = dict(resources or {})
        self.env = dict(env or {})
        self.network = network
        self.volumes = dict(volumes or {})
        # Already resolved against the app's permissions AND this host's
        # opt-in by the caller (src.apps.runtime) — this is the granted set,
        # not the requested one, so nothing here re-decides policy.
        self.host_power = tuple(host_power or ())
        self.publish = list(publish or [])
        self.emit_app_events = emit_app_events
        self._name = container_name
        self.container_id: str | None = None

    @property
    def name(self) -> str:
        # A sidecar passes its own name (``aw-app-crispal-db``); the app's
        # own container derives it, and its registry key has no ":" in it.
        return self._name or f"aw-app-{self.app_id}"


#: Env var carrying the workspace's own network identity into a network-joined
#: app container — see ``start()`` and ``refresh_workspace_host``.
WORKSPACE_HOST_ENV = "AW_WORKSPACE_HOST"


def workspace_host() -> str:
    """How a sibling container on the shared network reaches THIS process.

    One function so the value a container is created with and the value it is
    later audited against can never drift apart — the whole bug
    ``refresh_workspace_host`` exists for is those two answers disagreeing.
    """
    return socket.gethostname()


def _discard(container, name: str) -> None:
    """Remove ``container`` so its name is free, even when podman still
    believes it is running something that is already dead.

    ``remove(force=True)`` alone is not enough, which is not obvious and cost
    a real outage to learn. podman keeps container metadata in the graphroot
    (which survives its host container being recreated) but runtime state in
    the runroot (which does not), and it detects "new boot" from the HOST
    kernel's boot_id — unchanged by a container restart. So after the
    aw-remote-host container is recreated or restarted, every nested container
    is recorded as running with a pid that no longer exists, and a forced
    remove fails trying to stop it:

        cannot remove container ... as it could not be stopped:
        conmon exited prematurely, exit code could not be retrieved

    A stop FIRST reconciles that record to "exited" (it errors too, loudly,
    and that is fine — the process is already gone, the call only corrects
    podman's bookkeeping), after which the remove succeeds. On 2026-09-11 this
    is what 19 app containers needed, by hand, one batch at a time, because
    this path raised instead.

    Same fix as bootstrap/lib/container.sh's start_or_discard on the host
    side, for the same reason and the same failure.
    """
    try:
        container.remove(force=True)
        return
    except Exception:  # noqa: BLE001 — any removal failure gets the same repair
        log.info("apps: %s would not remove — reconciling its state first", name)
    try:
        container.stop(timeout=2)
    except Exception:  # noqa: BLE001 — expected: the process is already gone
        pass
    container.remove(force=True)


class ContainerSupervisor:
    """Runtime-owned registry + lifecycle for apps' Tier-2 containers."""

    def __init__(self, socket: str | None = None, network: str | None = None,
                 client: object | None = None) -> None:
        # AW_CONTAINER_SOCKET is set by the workspace bootstrap when the host
        # podman socket is mounted in; absent → Tier-2 unavailable.
        self._socket = socket if socket is not None else os.environ.get("AW_CONTAINER_SOCKET")
        # Attach app containers to the workspace's own podman network so they're
        # reachable by name (aardvark-dns) — same as postgres/redis. When unset,
        # fall back to publishing the port on the proxy host (127.0.0.1 default).
        self._network = network if network is not None else (os.environ.get("AW_CONTAINER_NETWORK") or None)
        self._proxy_host = os.environ.get("AW_CONTAINER_PROXY_HOST", "127.0.0.1")
        self._client = client  # injectable for tests; else built lazily
        self._injected_client = client is not None
        self._pull_client = None  # built lazily, own timeout — see _docker_for_pull
        self._create_client = None  # ditto — see _docker_for_create
        self._containers: dict[str, _Container] = {}
        self._engine_arch_cache: str | None = None  # memoized — see _engine_arch

    @property
    def available(self) -> bool:
        """True when a container engine socket is configured (or a client injected)."""
        return bool(self._socket) or self._client is not None

    def _new_client(self, timeout: int):
        if not self._socket:
            raise ContainerError(
                "no container engine socket configured (set AW_CONTAINER_SOCKET)")
        import docker  # lazy — slim image only imports it for Tier-2 apps
        return docker.DockerClient(base_url="unix://" + self._socket, timeout=timeout)

    def _reheal_socket(self) -> None:
        """Re-check socket accessibility before every USE of a client, cached or not.

        A cached ``docker.DockerClient`` holds only config (base_url, timeout) —
        it does not keep a connection open — so whether the socket is currently
        reachable has nothing to do with whether a client object already exists
        for it. Calling the heal only from ``_new_client`` (the original cut of
        this fix) meant it ran once per client slot for the life of the
        process: whichever accessor built the client first healed it, and
        every later call through that same cached slot skipped the check
        entirely — even after the host reset the socket's ownership again,
        which is routine, not one-shot (see ``_ensure_socket_accessible``'s
        own docstring). Live-reproduced on host 824decc7e0610089, 2026-09-14:
        a client cached while the socket was healthy kept raising a bare
        ``PermissionError`` forever after the socket flipped back to
        ``root:root``, because nothing on that path ever asked again. Each of
        the three accessors below calls this before touching its (possibly
        cached) client.

        Skipped when a client was injected (tests/fixtures): there is no real
        socket to check in that case, and the fake client isn't going stale.
        """
        if self._socket and not self._injected_client:
            self._ensure_socket_accessible()

    def _ensure_socket_accessible(self) -> None:
        """Self-heal a container-engine socket this process can't reach.

        Since the 2026-08-01 switch to running this image as ``ubuntu``
        (uid 1001) instead of root, the BYOD podman socket — bind-mounted
        from the host VM, owned by whatever uid rootless podman runs under
        there — is routinely unreadable by our own process: connecting
        raises docker-py's ``PermissionError(13)`` with no hint of why.
        ``ubuntu`` carries NOPASSWD ``sudo`` in this image for exactly this
        class of problem, so best-effort ``chgrp`` the socket to our own
        group before giving up.

        The ownership reset is a live property of the mount (it happens
        again every time ``podman.socket``/the VM restarts on the host
        side), not a one-shot boot condition — so ``_reheal_socket`` calls
        this on every USE of a client (cached or freshly built), not just
        when one is first constructed.
        """
        if os.access(self._socket, os.R_OK | os.W_OK):
            return
        try:
            group = grp.getgrgid(os.getgid()).gr_name
            subprocess.run(
                ["sudo", "-n", "chgrp", group, self._socket],
                capture_output=True, timeout=5, check=False)
        except Exception:  # noqa: BLE001 — best-effort; the re-check below decides
            pass
        if os.access(self._socket, os.R_OK | os.W_OK):
            return
        try:
            st = os.stat(self._socket)
            detail = f"mode={oct(st.st_mode & 0o777)} owner uid={st.st_uid} gid={st.st_gid}"
        except OSError as exc:
            detail = f"stat failed: {exc}"
        raise ContainerError(
            f"container engine socket {self._socket} is not accessible to this "
            f"process (uid={os.getuid()} gid={os.getgid()}) even after a "
            f"best-effort chgrp — {detail}")

    def _docker(self):
        """The shared client, capped for the short calls — status, get, stop.

        docker-py defaults to 60s PER request and never times out at all if the
        socket accepts but never answers; a status read is two of those
        (``containers.get()`` + ``reload()``) per registered container, so one
        unresponsive podman socket scaled straight to minutes of stall for
        whoever was waiting on a snapshot. That is what made a ``/ws/status``
        handshake hang with no close and no error (2026-09-04). The cap turns
        it into a failure the caller can report; keeping it off the event loop
        is still the caller's job.
        """
        self._reheal_socket()
        if self._client is None:
            self._client = self._new_client(
                int(os.environ.get("AW_CONTAINER_CLIENT_TIMEOUT", "10")))
        return self._client

    def _docker_for_pull(self):
        """A second client, for ``images.pull`` only.

        A pull legitimately runs for minutes, so the short cap above does not
        apply to it — and it must not, because ``start`` deliberately swallows
        a failed pull and falls back to the cached image: a timeout there would
        not surface as an error, it would silently start the app from the stale
        image the pull exists to replace. Its own client rather than widening
        the shared one's timeout, so a status read concurrent with a pull keeps
        the short cap.
        """
        if self._injected_client:
            return self._client
        self._reheal_socket()
        if self._pull_client is None:
            self._pull_client = self._new_client(
                int(os.environ.get("AW_CONTAINER_PULL_TIMEOUT", "900")))
        return self._pull_client

    def _docker_for_create(self):
        """A third client, for the ``start`` lifecycle path only.

        ``_docker`` caps at 10s because a *status read* that hangs freezes the
        worker's event loop (2026-09-04). Creating a container is the opposite
        kind of call: it legitimately takes longer than a read, and it is not
        on the ``/ws/status`` path at all, so the cap that protects that path
        only ever fires here as a false failure.

        Nested podman is where that stopped being theoretical. In a hosted
        workspace the engine is podman inside podman, and container *create*
        there routinely runs past 10s — so when the reconciler converges two
        Tier-2 apps in one pass, whichever one creates SECOND reliably lost the
        race and failed, while the first succeeded. Measured deterministically
        on 2026-09-10 provisioning ``kb`` + ``browser`` into a hosted
        workspace: alternating success/failure, always the second app in the
        pass. That is the whole reason a hosted workspace could not converge
        more than one Tier-2 app unattended.

        Its own client rather than widening the shared one, for the same reason
        ``_docker_for_pull`` has one: a status read concurrent with an install
        must keep the short cap.
        """
        if self._injected_client:
            return self._client
        self._reheal_socket()
        if self._create_client is None:
            self._create_client = self._new_client(
                int(os.environ.get("AW_CONTAINER_CREATE_TIMEOUT", "120")))
        return self._create_client

    def docker(self):
        """Return the underlying Docker-compatible client for read-only helpers."""
        return self._docker()

    def registered(self) -> list[tuple[str, _Container]]:
        """Registered Tier-2 app containers, in stable app-id order."""
        return sorted(self._containers.items(), key=lambda item: item[0])

    # ---- registry -------------------------------------------------------

    def register(self, app_id: str, image: str, port: int,
                 run_flags: list[str] | None = None, resources: dict | None = None,
                 env: dict | None = None, autostart: bool = False,
                 volumes: dict[str, dict] | None = None,
                 container_name: str | None = None,
                 host_power: tuple[str, ...] | None = None,
                 publish: list[dict] | None = None,
                 emit_app_events: bool = False,
                 version: str | None = None) -> None:
        if app_id in self._containers:
            raise ContainerError(f"container already registered for {app_id!r}")
        if not image:
            raise ContainerError(f"app {app_id!r} tier=container requires runtime.image")
        # A sidecar (registered as "<app>:<name>", see register_sidecar) may
        # legitimately expose nothing; the app's own container may not.
        if not port and ":" not in app_id:
            raise ContainerError(f"app {app_id!r} tier=container requires runtime.port")
        # Validate run flags up front so a bad manifest fails at register, not run.
        _parse_run_flags(run_flags)
        # Same for the grant names. The caller has already decided WHETHER this
        # app may have them; this only rejects a name that maps to no grant, so
        # a typo fails here instead of at start() — or worse, silently, if some
        # later refactor stops passing them to docker at all.
        host_power = hostpower.expand(host_power)
        _publish_ports(publish)
        c = _Container(app_id, image, port, run_flags, resources, env, self._network,
                       volumes, container_name, host_power, publish, emit_app_events, version)
        self._containers[app_id] = c
        log.info("apps: registered container %s (image=%s port=%s network=%s)",
                 c.name, image, port, self._network)
        if c.host_power:
            # Loud on purpose: this is the one line in the log that says a
            # container on this machine is no longer fully contained.
            log.warning("apps: %s granted elevated host power: %s",
                        c.name, hostpower.describe(c.host_power))
        if autostart:
            self.start(app_id)

    @staticmethod
    def sidecar_key(app_id: str, name: str) -> str:
        """Registry key for a sidecar — ``"<app_id>:<name>"``.

        Namespaced so a sidecar can never collide with (or be mistaken for) an
        app's own registration, and so ``stop_all_for`` can find every
        companion of an app by prefix on uninstall.
        """
        return f"{app_id}:{name}"

    def register_sidecar(self, app_id: str, name: str, image: str,
                         port: int | None = None, run_flags: list[str] | None = None,
                         resources: dict | None = None, env: dict | None = None,
                         volumes: dict[str, dict] | None = None) -> str:
        """Register a companion container of ``app_id``. Returns its key.

        The container is named ``aw-app-<app_id>-<name>``, which is also the
        hostname siblings resolve it by on the shared podman network — so a
        WordPress sidecar reaches its database at ``aw-app-crispal-db``
        without anything having to discover an IP.
        """
        key = self.sidecar_key(app_id, name)
        self.register(key, image, port or 0, run_flags=run_flags, resources=resources,
                      env=env, volumes=volumes,
                      container_name=f"aw-app-{app_id}-{name}")
        return key

    def sidecar_keys(self, app_id: str) -> list[str]:
        """Registered sidecar keys of ``app_id``, in declaration-stable order."""
        prefix = f"{app_id}:"
        return sorted(k for k in self._containers if k.startswith(prefix))

    def set_volumes(self, app_id: str, volumes: dict[str, dict]) -> None:
        """Replace the bind set the NEXT ``start()`` will create the container with.

        Binds are fixed at container creation, so changing what an app can see
        (today: the user's mapped folders — see ``AppRuntime.remap_folders``)
        means recreating it. ``register()`` deliberately refuses to overwrite an
        existing registration, and re-registering would be the wrong verb
        anyway: nothing about the app's identity, image or ports is changing —
        only this one field.
        """
        self._require(app_id).volumes = volumes

    def update_env(self, app_id: str, env: dict[str, str]) -> bool:
        """Point a registered container at a new environment. True if changed.

        A container's environment is fixed at creation, so this only updates
        the registered spec — the caller restarts to make it take effect.
        Split that way because the caller already knows whether the app
        should be running at all (``auto_start``), and a config save must not
        silently start a container the user had stopped.
        """
        c = self._require(app_id)
        if c.env == env:
            return False
        c.env = dict(env)
        return True

    def _engine_arch(self, client) -> str:
        """The container engine's own architecture, normalized to GOARCH
        spelling. A successful detection is memoized for the life of this
        supervisor — ``client.version()`` is a network round trip and the
        engine underneath a live process cannot change architecture, so
        there is no reason to ask twice once it has answered.

        Only a SUCCESSFUL detection is memoized. A failure (e.g. the podman
        socket still coming up during host boot, a brief timeout) returns
        an empty string for THIS call without caching it, so the next call
        tries again — caching the failure would permanently disable this
        card's whole arch-mismatch gate for the rest of the process's life
        after one transient hiccup on the very first call. Every caller
        already treats a falsy arch as "skip the emulation gate", which is
        also the right behavior for a single failed attempt.
        """
        if self._engine_arch_cache:
            return self._engine_arch_cache
        try:
            info = client.version() or {}
        except Exception:  # noqa: BLE001 — not cached, see docstring
            return ""
        arch = _normalize_arch(info.get("Arch"))
        if arch:
            self._engine_arch_cache = arch
        return arch

    def _resolve_image(self, c: "_Container", client, pull_client, auth, engine_arch: str) -> tuple[str, bool]:
        """(image to run for ``c``, already pulled?): ``repo:v<installed version>`` when the manifest names ``latest``.

        Tag absent on the registry -> the declared image, recorded in ``c.image_fallback`` (doctor
        reports it). Registry unreachable -> a cached versioned image if present, else today's
        behaviour (the declared image and its own cache fallback).
        """
        c.image_fallback = None
        want = versioned_image(c.image, c.version) if _versioned_images_enabled() else None
        if want is None or ":" in c.app_id:  # sidecars are third-party images
            return c.image, False
        try:
            log.info("apps: pulling versioned image %s for %s", want, c.name)
            _pull_ref(pull_client, want, auth, engine_arch)
            return want, True
        except Exception as exc:  # noqa: BLE001 — classified below
            if _is_tag_not_found(exc):
                c.image_fallback = f"{want} not published; running declared image {c.image}"
                log.warning("apps: %s: %s", c.name, c.image_fallback)
                return c.image, False
            try:
                client.images.get(want)
                log.warning("apps: registry unreachable for %s, using cached %s", c.name, want)
                return want, False
            except Exception:  # noqa: BLE001
                return c.image, False

    def start(self, app_id: str) -> dict:
        c = self._require(app_id)
        # Not _docker(): every call below is a mutating lifecycle op whose
        # honest duration is far past the 10s status cap under nested podman.
        client = self._docker_for_create()
        from docker.errors import ImageNotFound, NotFound

        # Remove any stale container from a previous run so the name is free.
        try:
            stale = client.containers.get(c.name)
            _discard(stale, c.name)
        except NotFound:
            pass

        # Always try to pull first — app images are tagged mutably (``:latest``
        # or a moving release tag), so a locally-cached image under that tag
        # can be stale even though it's "present" (observed: a fresh release
        # silently kept serving the previous build's assets because the old
        # tag already resolved locally and was never re-fetched). Only fall
        # back to whatever's cached when the registry itself is unreachable
        # (offline/BYOD-friendly), matching the catalog's own stale-is-better-
        # than-broken fallback (see ``src.apps.catalog.get_catalog``).
        pull_client = self._docker_for_pull()
        auth = _registry_auth(c.image)
        engine_arch = self._engine_arch(pull_client)
        ref, pre_pulled = self._resolve_image(c, client, pull_client, auth, engine_arch)
        native_err: Exception | None = None
        amd64_err: Exception | None = None
        try:
            if not pre_pulled:  # the versioned ref was already pulled by _resolve_image
                log.info("apps: pulling image %s for %s", ref, c.name)
                _pull_image(pull_client, ref, auth)
        except Exception as exc:  # noqa: BLE001 — classified below
            native_err = exc
            # A manifest-list arch mismatch on a non-amd64 engine means this
            # image simply has no build for this host — retry under
            # emulation BEFORE falling back to cache (not after): the native
            # pull never succeeds on these images, so if the cache fallback
            # ran first the very first emulated pull would freeze on
            # whatever got cached that one time, instead of refreshing on
            # every later restart the way a normal pull does.
            if engine_arch and engine_arch != "amd64" and _is_arch_mismatch(native_err):
                try:
                    log.warning(
                        "apps: %s has no %s build — pulling linux/amd64 under "
                        "emulation for %s", ref, engine_arch, c.name)
                    _pull_image(pull_client, ref, auth, "linux/amd64")
                    native_err = None
                except Exception as exc2:  # noqa: BLE001
                    amd64_err = exc2

        if native_err is not None:
            try:
                client.images.get(ref)
            except ImageNotFound:
                # Structural backstop: a cache miss on a non-amd64 engine
                # always gets one platform=linux/amd64 attempt, even if the
                # error-string classification above never fired — podman's
                # manifest-list wording is a maintenance point across
                # versions, and this guarantees first-start correctness
                # regardless of whether it drifts.
                if amd64_err is None and engine_arch and engine_arch != "amd64":
                    try:
                        _pull_image(pull_client, ref, auth, "linux/amd64")
                        native_err = None
                    except Exception as exc3:  # noqa: BLE001
                        amd64_err = exc3
                if native_err is not None:
                    engine = (f"engine: unix://{self._socket}" if self._socket
                              else "engine: default docker client")
                    where = f" [{engine}; host architecture: {engine_arch or 'unknown'}]"
                    if amd64_err is not None and _is_arch_mismatch(native_err):
                        # The engine itself said the manifest list lacks this
                        # platform, and the amd64 fallback failed too.
                        raise ContainerError(
                            f"image {ref} has no build for this host "
                            f"(host architecture {engine_arch}) and the "
                            f"linux/amd64 fallback could not be pulled — "
                            f"native pull: {native_err}; amd64 pull: {amd64_err}"
                            f"{where}"
                        ) from native_err
                    # Anything else (auth, DNS, network, disk, engine down,
                    # bad tag): name the engine's real pull error, not an
                    # architecture diagnosis the registry never made.
                    extra = (f"; amd64 fallback also failed: {amd64_err}"
                             if amd64_err is not None else "")
                    raise ContainerError(
                        f"image {ref} could not be pulled and is not "
                        f"cached locally — {native_err}{extra}{where}"
                    ) from native_err
            else:
                log.warning(
                    "apps: pull failed for %s, starting %s from cached image", ref, c.name
                )

        kwargs: dict = {
            "name": c.name,
            "detach": True,
            "environment": dict(c.env),
            "volumes": c.volumes,
            # Default stays exactly as it was: no privilege, no devices, no
            # OTHER added capabilities. Only an app that cleared all three
            # host_power legs adds anything beyond CAP_CHOWN below.
            "privileged": False,
            # CAP_CHOWN, unconditionally, for every Tier-2 app — not behind
            # host_power's opt-in gate, because it isn't an escalation in the
            # same sense those are: it lets a process change ownership of
            # files it can already read/write, nothing it couldn't otherwise
            # touch, and nothing that reaches outside this container's own
            # mount namespace. Added 2026-09-18 (incident: aw-app-browser
            # crash-looping — Chromium SIGTRAP'd on every start because its
            # bind-mounted chrome-profile dir, freshly `os.makedirs`'d by
            # THIS process, was owned by aw-workspace's own uid, not the
            # image's `seluser`). The image's own entrypoint already tried to
            # fix this itself via `sudo chown` — that is the RIGHT instinct
            # for an app author, and the wrong tool for a container this
            # deeply nested: measured live, sudo's own startup self-check
            # refused even though /usr/bin/sudo's on-disk mode/owner were
            # genuinely correct (-rwsr-xr-x root root) — the kernel declining
            # to honor a setuid bit across this many layers of user
            # namespace, not a permissions mistake an app can fix from
            # inside. CAP_CHOWN sidesteps the whole class: a capability
            # check, not a setuid-root transition, so it isn't subject to
            # whatever is blocking sudo here. Every app that bind-mounts a
            # host-created directory and runs as a non-default container uid
            # hits this same failure mode, not just this one image — hence
            # unconditional, not per-app opt-in.
            "cap_add": ["CHOWN"],
            # Root cause of "it should come back up on its own but doesn't":
            # without a restart policy, podman/docker never restarts this
            # container on its own — only the NEXT aw-workspace process boot
            # (reconcile_on_boot -> this same start()) would bring it back.
            # A crash, OOM-kill, or the container engine itself restarting
            # independently of the aw-workspace process left it dead
            # indefinitely. "unless-stopped" survives all of those while still
            # respecting an explicit stop() (the app framework's own
            # auto_start=false / uninstall path calls stop(), which force-
            # removes the container outright — no conflict with the policy).
            "restart_policy": {"Name": "unless-stopped"},
        }
        kwargs.update(_parse_run_flags(c.run_flags, app_id=c.app_id, expand=True))
        kwargs.update(_resource_kwargs(c.resources))
        # Merge, not overwrite: hostpower.docker_kwargs() returns its own
        # "cap_add" for an app with host_power grants (e.g. gpu), and a bare
        # dict.update() would silently drop the baseline CHOWN grant above
        # for exactly the apps most likely to also need OTHER capabilities.
        power_kwargs = hostpower.docker_kwargs(c.host_power)
        power_caps = power_kwargs.pop("cap_add", None)
        kwargs.update(power_kwargs)
        if power_caps:
            existing_caps = kwargs.get("cap_add") or []
            kwargs["cap_add"] = existing_caps + [
                cap for cap in power_caps if cap not in existing_caps]
        published = _publish_ports(c.publish)
        if published:
            kwargs["ports"] = published
        # This workspace's own slug (AW_WORKSPACE, set by whatever launched
        # this process) — apps that need to namespace something by workspace
        # identity (e.g. aw-mcp-gateway prefixing its published tool names)
        # read it from here instead of each needing its own plumbing.
        # Unconditional (unlike AW_WORKSPACE_HOST below) since it's identity
        # metadata, not a network detail.
        workspace_slug = os.environ.get("AW_WORKSPACE", "")
        if workspace_slug:
            kwargs["environment"]["AW_WORKSPACE_SLUG"] = workspace_slug
        if c.network:
            kwargs["network"] = c.network
            # The container needs to call BACK into the workspace process itself
            # (e.g. aw-app-browser's Chrome tunneling through the in-process
            # aw-app-proxy CONNECT proxy on :9124) — 127.0.0.1 inside the app
            # container is its OWN loopback, never the workspace's. On the
            # shared podman network the workspace is reachable by its container
            # name via aardvark-dns (same way it already reaches postgres/redis
            # — see the rootless-podman-tier2 ADR), and podman sets a
            # container's hostname to its name by default, so gethostname()
            # gives that same resolvable name from inside the workspace.
            kwargs["environment"][WORKSPACE_HOST_ENV] = workspace_host()
            # A Tier-2 app emits shell events through a credential scoped to
            # its own id. Sidecars never receive it: they are implementation
            # details of the app, not independent manifest identities.
            if c.emit_app_events and ":" not in c.app_id:
                from src.apps.app_events import (
                    APP_EVENT_TOKEN_ENV, APP_EVENT_URL_ENV,
                    app_event_token, app_event_url,
                )
                kwargs["environment"][APP_EVENT_TOKEN_ENV] = app_event_token(c.app_id)
                kwargs["environment"][APP_EVENT_URL_ENV] = app_event_url(c.app_id)
            # The reverse direction: an app that needs to publish its OWN
            # address for something else to dial back in (e.g. aw-mcp-gateway
            # writing its own entry into the host's .mcp.json, ADR "container
            # apps can register themselves") can't use 127.0.0.1 either — that
            # resolves inside its own netns, not from whatever process reads
            # the file. c.name (`aw-app-{app_id}`) is exactly what siblings on
            # this shared network already resolve it by (aardvark-dns), same
            # mechanism as AW_WORKSPACE_HOST above, just the other direction.
            kwargs["environment"]["AW_APP_SELF_HOST"] = c.name
        elif c.port and not published:
            # No shared network → publish the port so the proxy host can reach it.
            kwargs["ports"] = {f"{c.port}/tcp": c.port}

        c.running_image = ref
        container = self._run_container(client, c, ref, kwargs)
        c.container_id = getattr(container, "id", None)
        log.info("apps: started container %s id=%s", c.name, c.container_id)
        return self.status(app_id)

    @staticmethod
    def _engine_missing_limits(client) -> set[str]:
        """Limit kinds the engine reports it cannot enforce, probed on EVERY start.

        Not cached: an engine fixed after the first probe (a Windows distro that
        gained cgroup delegation) must get its limits back on the next start.
        Fails open to "none missing": an ``info()`` that errors or omits the
        flags is trusted, and the error-text retry in :meth:`_run_container` is
        the backstop for an engine that lies.
        """
        try:
            return unenforceable_limits(client.info())
        except Exception as exc:  # noqa: BLE001 — best-effort probe
            log.warning("apps: engine info() failed (%s) — assuming limits "
                        "are enforceable", exc)
            return set()

    def _run_container(self, client, c, ref: str, kwargs: dict):
        """``containers.run`` with the cgroup safety net and a readable error.

        1. Limits the engine says it cannot enforce are dropped up front.
        2. If the engine still refuses with a missing-controller error, retry
           once with every limit dropped (covers an engine whose ``info()``
           lies, or reports nothing).
        3. Any remaining engine failure becomes a ``ContainerError`` whose first
           line names the app and carries the engine's own message, not the
           ``500 Server Error ... for url`` wrapper.

        What was dropped is recorded as a container LABEL (``LIMITS_DROPPED_LABEL``)
        so every worker's doctor sees it, not just the one that started the app.
        """
        missing = self._engine_missing_limits(client)
        unlimited = unlimited_pids_for(client) if missing else UNLIMITED_PIDS
        dropped = _drop_limits(kwargs, missing, unlimited)
        if dropped:
            kwargs.setdefault("labels", {})[LIMITS_DROPPED_LABEL] = ",".join(sorted(dropped))
        try:
            try:
                container = client.containers.run(ref, **kwargs)
            except Exception as exc:  # noqa: BLE001
                if not _CGROUP_ERROR_RE.search(_engine_message(exc)):
                    raise
                log.warning("apps: %s refused to start for a missing cgroup "
                            "controller (%s) — retrying without resource limits",
                            c.name, _engine_message(exc))
                retry_pids = unlimited_pids_for(client)
                # The engine's default PIDs cap is only known to exist when its own
                # refusal names the pids controller (containers.conf may set 0).
                dropped |= _drop_limits(
                    kwargs, {"memory", "cpu", "pids"}, retry_pids,
                    engine_default_pids=(retry_pids is UNLIMITED_PIDS_PODMAN
                                         and "pids" in _engine_message(exc).lower()))
                if dropped:
                    kwargs.setdefault("labels", {})[LIMITS_DROPPED_LABEL] = ",".join(sorted(dropped))
                try:  # a failed create can leave the name taken
                    _discard(client.containers.get(c.name), c.name)
                except Exception:  # noqa: BLE001 — NotFound is the normal case
                    pass
                container = client.containers.run(ref, **kwargs)
        except ContainerError:
            raise
        except Exception as exc:  # noqa: BLE001
            from docker.errors import DockerException
            if not isinstance(exc, DockerException):
                raise
            raise ContainerError(
                f"The container engine refused to start {c.app_id}: "
                f"{_engine_message(exc)}") from exc
        if dropped:
            log.warning("apps: %s started WITHOUT %s limit(s) — this engine cannot "
                        "enforce them", c.name, "/".join(sorted(dropped)))
        return container

    def limits_dropped(self) -> dict[str, list[str]]:
        """``app_id -> limit kinds`` for RUNNING containers started without limits.

        Read off the live container's label, so it is correct on any worker and
        clears by itself when the container is recreated with its limits intact
        or removed.
        """
        if not self.available:
            return {}
        out: dict[str, list[str]] = {}
        client = self._docker()
        for key, c in self.registered():
            try:
                obj = client.containers.get(c.name)
                labels = (getattr(obj, "attrs", None) or {}).get("Config", {}).get("Labels") \
                    or getattr(obj, "labels", None) or {}
                value = labels.get(LIMITS_DROPPED_LABEL)
                if value and getattr(obj, "status", "running") == "running":
                    out[key] = value.split(",")
            except Exception:  # noqa: BLE001 — one unreadable container must not hide the rest
                continue
        return out

    def stop(self, app_id: str) -> dict:
        c = self._require(app_id)
        client = self._docker()
        from docker.errors import NotFound
        try:
            obj = client.containers.get(c.name)
            obj.remove(force=True)
            log.info("apps: stopped+removed container %s", c.name)
        except NotFound:
            pass
        c.container_id = None
        return {"container": c.name, "running": False}

    # ---- workspace-identity drift ----------------------------------------

    @staticmethod
    def _baked_workspace_host(obj) -> str | None:
        """The ``AW_WORKSPACE_HOST`` a live container was actually created with.

        Read off the container itself rather than from anything this process
        persisted: the container is the only place the answer can't be stale,
        and it stays right for containers this process never started (an
        ``auto_start: false`` app the engine's restart policy brought back, a
        previous boot's leftovers).
        """
        env = ((getattr(obj, "attrs", None) or {}).get("Config") or {}).get("Env") or []
        for entry in env:
            name, sep, value = str(entry).partition("=")
            if sep and name == WORKSPACE_HOST_ENV:
                return value
        return None

    def workspace_host_drift(self) -> list[dict]:
        """Running containers still addressing a PREVIOUS workspace container.

        ``start()`` bakes ``AW_WORKSPACE_HOST`` in at creation time, and a
        container's environment is fixed for its whole life — so every
        network-joined app that survives this workspace's own container being
        recreated (redeploy, host migration) keeps dialling a hostname that
        stopped resolving the moment the old container went away. Nothing else
        notices: the app is up, healthy and reachable; only its calls BACK
        into the workspace fail. Measured live 2026-09-20 — aw-app-browser's
        Chromium was still launched with ``--proxy-server=a9ec92ec4328:9124``
        12h after that container ceased to exist, so every page it opened
        failed with ERR_PROXY_CONNECTION_FAILED.

        Only containers that are actually RUNNING and actually carry the var
        are reported: a stopped app is the user's choice (``auto_start:
        false``) and starting it here would override that, and a container
        created without the var never had an address to go stale.
        """
        if not self.available:
            return []
        from docker.errors import NotFound
        client = self._docker()
        current = workspace_host()
        drifted: list[dict] = []
        for key, c in self.registered():
            if not c.network:
                continue
            try:
                obj = client.containers.get(c.name)
                reload_fn = getattr(obj, "reload", None)
                if callable(reload_fn):
                    reload_fn()
            except NotFound:
                continue
            except Exception:  # noqa: BLE001 — one unreadable container must not hide the rest
                log.exception("apps: could not read %s while auditing %s",
                              c.name, WORKSPACE_HOST_ENV)
                continue
            if getattr(obj, "status", None) != "running":
                continue
            baked = self._baked_workspace_host(obj)
            if baked and baked != current:
                drifted.append({"app": key, "container": c.name,
                                "was": baked, "now": current})
        return drifted

    def refresh_workspace_host(self) -> dict:
        """Recreate every container found drifted by ``workspace_host_drift``.

        A recreate, not a restart: the engine's own ``unless-stopped`` policy
        restarts the SAME container object, which is exactly how the stale
        value survives indefinitely — only going back through ``start()``
        re-reads ``workspace_host()``.

        Sidecars before the app that dials them, matching
        ``AppRuntime._load_container``'s ordering: an app container recreated
        first would come up against a database that is about to be replaced
        underneath it.
        """
        drifted = self.workspace_host_drift()
        refreshed: list[str] = []
        errors: list[dict] = []
        for row in sorted(drifted,
                          key=lambda r: (r["app"].split(":", 1)[0], ":" not in r["app"])):
            log.warning("apps: %s still points at workspace %r, which no longer "
                        "exists (this workspace is %r now) — recreating it",
                        row["container"], row["was"], row["now"])
            try:
                self.start(row["app"])
            except Exception as exc:  # noqa: BLE001 — one bad app must not block the rest
                log.exception("apps: could not refresh %s after a workspace "
                              "identity change", row["container"])
                errors.append({"app": row["app"], "error": str(exc)})
                continue
            refreshed.append(row["app"])
        return {"host": workspace_host(), "drifted": [r["app"] for r in drifted],
                "refreshed": refreshed, "errors": errors}

    def status(self, app_id: str) -> dict:
        c = self._require(app_id)
        client = self._docker()
        from docker.errors import NotFound
        running = False
        state: str | None = None
        try:
            obj = client.containers.get(c.name)
            reload_fn = getattr(obj, "reload", None)
            if callable(reload_fn):
                reload_fn()
            state = getattr(obj, "status", None)
            running = state == "running"
        except NotFound:
            pass
        image_arch, emulated, emulated_detail = self._emulation_status(client, c, running)
        return {
            "container": c.name,
            "running": running,
            "status": state,
            "image": c.image,
            "port": c.port,
            "url": self.base_url(app_id),
            "image_arch": image_arch,
            "emulated": emulated,
            "emulated_detail": emulated_detail,
        }

    def _emulation_status(
        self, client, c: _Container, running: bool,
    ) -> tuple[str, bool, str | None]:
        """Whether ``c``'s image architecture differs from the engine's own.

        Derived live on every call, never persisted — this workspace's own
        SET+CLEAR+GATE convention for a degradation signal: a stored
        "emulated" marker would need its own CLEAR path, and a prior card on
        this exact convention went permanently red for lacking one. The live
        comparison below cannot go stale.

        Only checked for a RUNNING container: a stopped/uninstalled app
        isn't costing anyone emulated CPU right now, and inspecting an image
        that may not even be pulled yet buys nothing. Any inspect failure
        (image half-removed, engine unreachable) degrades to "unknown",
        never a crash — this feeds ``status()``, which must not break just
        because the arch check couldn't run.
        """
        if not running:
            return "", False, None
        try:
            image_obj = client.images.get(c.image)
            image_arch = _normalize_arch(
                (getattr(image_obj, "attrs", None) or {}).get("Architecture"))
            engine_arch = self._engine_arch(client)
        except Exception:  # noqa: BLE001 — a half-removed image degrades to unknown, not a crash
            return "", False, None
        if not image_arch or not engine_arch or image_arch == engine_arch:
            return image_arch, False, None
        detail = (f"running emulated: image is {image_arch}, host is {engine_arch} — "
                  f"restart the app after a native {engine_arch} image publishes")
        return image_arch, True, detail

    def base_url(self, app_id: str) -> str:
        """The URL the reverse-proxy targets to reach this app's container."""
        c = self._require(app_id)
        host = c.name if c.network else self._proxy_host
        return f"http://{host}:{c.port}"

    def stop_all_for(self, app_id: str) -> None:
        """Stop + remove + drop the app's container AND every sidecar of it.

        Sidecars go first: the app is the thing that talks to them, and
        leaving an orphaned database running after its app is gone is exactly
        the residue the uninstall replay exists to prevent.
        """
        for key in self.sidecar_keys(app_id):
            try:
                self.stop(key)
            except Exception:
                log.exception("apps: failed to stop sidecar %s on uninstall", key)
            self._containers.pop(key, None)
        if app_id not in self._containers:
            return
        try:
            self.stop(app_id)
        except Exception:
            log.exception("apps: failed to stop container for %s on uninstall", app_id)
        self._containers.pop(app_id, None)

    def forget_all_for(self, app_id: str) -> None:
        """Drop the app's + its sidecars' registrations WITHOUT stopping (W3).

        A Tier-2 container is external to every worker — podman owns it — so
        it must be stopped exactly once, by the worker doing the provisioning
        half. What every OTHER worker holds is this purely in-process registry
        (plus a lazily-built docker client), and letting go of it is the whole
        of its detach. Issuing N ``podman stop`` calls at one container would
        turn a clean uninstall into a race whose losers log "no such
        container". See src/apps/lifecycle.py.
        """
        for key in [*self.sidecar_keys(app_id), app_id]:
            self._containers.pop(key, None)

    def _require(self, app_id: str) -> _Container:
        c = self._containers.get(app_id)
        if c is None:
            raise ContainerError(f"no container registered for {app_id!r}")
        return c
