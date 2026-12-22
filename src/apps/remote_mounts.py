"""Remote-folder publishing (design-aw-app-filesystem-v1, card 43d5bf3b).

One mounter app publishes read-only FUSE mounts under a *shared mount root*
that ``aw-remote-host`` prepares at every boot. Core's part, all here:

* the two volume placeholders (``$AW_REMOTE_MOUNTS_ROOT`` for the mounter,
  ``$AW_REMOTE_FOLDERS`` for subscribers) -- resolved by
  :func:`mounter_bind` / :func:`subscriber_bind`;
* a vault key for the mounter that can reach only the secrets app's read and
  request-status routes (:func:`ensure_vault_key`) -- never the master key;
* the audience disclosure (:func:`audience`) the Settings panel shows before
  the first mount;
* the doctor view (:func:`status`) -- what is missing, what is stale.

Everything degrades to "unsupported": no root, no grant, no DB means the
placeholder expands to nothing and the app shows Unsupported. There is no
fallback to mapped folders or any other path.
"""
from __future__ import annotations

import errno
import logging
import os
import secrets
import threading
from typing import Any

from src.apps import hostpower, paths

log = logging.getLogger(__name__)

#: Host path of the shared root, exported by aw-remote-host only after it
#: proved the mount propagates (aw-remote-host PR #10). Unset = unsupported.
ROOT_ENV = "AW_REMOTE_MOUNTS_ROOT"
MOUNTER_SOURCE = "$AW_REMOTE_MOUNTS_ROOT"
SUBSCRIBER_SOURCE = "$AW_REMOTE_FOLDERS"

MOUNTER_CAPABILITY = "host:device-fuse"
VOLUME_CAPABILITY = "fs:workspace-data"
MOUNTER_BIND_MODE = "rw,rshared"
SUBSCRIBER_BIND_MODE = "ro,rslave"

#: Env var carrying the per-app proxy token into the mounter's main container.
PROXY_TOKEN_ENV = "AW_APP_PROXY_TOKEN"
PROXY_TOKEN_HEADER = "x-aw-proxy-token"
IDENTITY_KIND_HEADER = "x-aw-identity-kind"

VAULT_KEY_ENV = "AW_VAULT_KEY"
VAULT_URL_ENV = "AW_VAULT_URL"
VAULT_SCOPE_NAME = "remote-mounts-vault"
#: Secrets-app routes (mount-relative). Read a value, poll an approval --
#: nothing that lists, writes, deletes or edits policy.
VAULT_RULES: list[dict[str, Any]] = [
    {"app": "secrets", "paths": ["/secrets/*"], "methods": ["POST"]},
    {"app": "secrets", "paths": ["/requests/*"], "methods": ["GET"]},
]


def local_root() -> str:
    """Where the root appears inside THIS (workspace) container."""
    return os.path.join(paths.workspace_home(), "mounts")


def host_root(env: dict[str, str] | None = None) -> str:
    """The host-side path of the shared root, or ``""`` when unsupported."""
    value = (env if env is not None else os.environ).get(ROOT_ENV, "").strip()
    if not value or not os.path.isabs(value):
        return ""
    return os.path.normpath(value)


def unsupported_reason(env: dict[str, str] | None = None) -> str:
    """Why no shared root can be handed out, or ``""`` when one can."""
    offers = hostpower.available_grants(hostpower.host_grants(env))
    if "fuse" not in offers:
        return "host has not granted fuse (aw-remote-host --host-power=fuse)"
    if not host_root(env):
        return f"{ROOT_ENV} is not exported: the host did not prove a shared mount root"
    if not os.path.isdir(local_root()):
        return f"{local_root()} is not visible inside the workspace container"
    return ""


def mounter_bind(app_id: str, mode: str, granted: list[str] | None,
                 permissions: list[str]) -> tuple[str, str] | None:
    """``(host_path, bind_mode)`` for ``$AW_REMOTE_MOUNTS_ROOT``, or ``None`` (unsupported host).

    Raises ``ValueError`` for an unauthorized or malformed declaration -- that
    is a manifest/trust problem, not host availability, and must fail loudly.
    Authorization needs the *granted* set (high-risk caps are stripped from
    unsigned apps there); the declared set is never enough.
    """
    if mode != "rw":
        raise ValueError(f"app {app_id!r} {MOUNTER_SOURCE} volume must be read-write")
    if VOLUME_CAPABILITY not in permissions:
        raise ValueError(f"app {app_id!r} {MOUNTER_SOURCE} volume requires the "
                         f"{VOLUME_CAPABILITY!r} permission declared in its manifest")
    if granted is None or MOUNTER_CAPABILITY not in granted:
        raise ValueError(f"app {app_id!r} {MOUNTER_SOURCE} volume requires the "
                         f"{MOUNTER_CAPABILITY!r} capability to be granted (signed apps only)")
    reason = unsupported_reason()
    if reason:
        log.warning("apps: %s: no remote mount root (%s) -- app stays Unsupported",
                    app_id, reason)
        return None
    return host_root(), MOUNTER_BIND_MODE


def subscriber_bind(app_id: str, mode: str,
                    permissions: list[str]) -> tuple[str, str] | None:
    """Bind for ``$AW_REMOTE_FOLDERS``: always read-only, ``rslave``."""
    if mode != "ro":
        raise ValueError(f"app {app_id!r} {SUBSCRIBER_SOURCE} volume must be read-only")
    if VOLUME_CAPABILITY not in permissions:
        raise ValueError(f"app {app_id!r} {SUBSCRIBER_SOURCE} volume requires the "
                         f"{VOLUME_CAPABILITY!r} permission declared in its manifest")
    if unsupported_reason():
        return None
    return host_root(), SUBSCRIBER_BIND_MODE


def _declares(manifest, source: str) -> bool:
    return any(isinstance(v, dict) and str(v.get("source") or "").strip() == source
               for v in (manifest.runtime.get("volumes") or []))


def declares_mounter(manifest) -> bool:
    return _declares(manifest, MOUNTER_SOURCE)


def declares_subscriber(manifest) -> bool:
    return _declares(manifest, SUBSCRIBER_SOURCE)


# ---- vault key ---------------------------------------------------------


def _key_path(app_id: str) -> str:
    return os.path.join(paths.secrets_dir(), f"{app_id}.vault-key")


def _key_valid(token: str) -> bool:
    from src.api.scoped_api_keys import resolve_scoped_key
    try:
        claims = resolve_scoped_key(token)
    except Exception:  # noqa: BLE001 -- DB trouble must not read as "valid"
        return False
    return bool(claims)


def _scope_id() -> str:
    from src.api import scoped_api_keys as sk
    for row in sk.list_scopes():
        if row["name"] == VAULT_SCOPE_NAME:
            if row["rules"] != VAULT_RULES:  # never widen silently: reassert
                sk.update_scope(row["id"], rules=VAULT_RULES)
            return row["id"]
    return sk.create_scope(VAULT_SCOPE_NAME, VAULT_RULES)["id"]


def ensure_vault_key(app_id: str) -> str | None:
    """A scoped key for ``app_id`` limited to :data:`VAULT_RULES`, or ``None``.

    The token cannot be re-derived (only its hash is stored), so it is kept in
    the 0600 secrets dir and re-used while it still resolves; a revoked or
    expired one is replaced. ``None`` on any failure: the app then starts
    without vault access and cannot mount, which is the safe direction.
    """
    path = _key_path(app_id)
    try:
        try:
            with open(path, encoding="utf-8") as f:
                existing = f.read().strip()
        except FileNotFoundError:
            existing = ""
        if existing and _key_valid(existing):
            return existing
        from src.api import scoped_api_keys as sk
        name = f"app:{app_id}:vault"
        for row in sk.list_keys():  # retire stale keys of this app
            if row["name"] == name and row["revoked_at"] is None:
                sk.revoke_key(row["id"])
        token = sk.create_key(name, _scope_id(), None)["token"]
        tmp = f"{path}.{os.getpid()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(token)
        os.replace(tmp, path)
        return token
    except Exception:  # noqa: BLE001
        log.exception("apps: could not provision a vault key for %s", app_id)
        return None


def revoke_vault_key(app_id: str) -> None:
    """Uninstall: revoke the app's key and forget the token. Idempotent."""
    try:
        from src.api import scoped_api_keys as sk
        name = f"app:{app_id}:vault"
        for row in sk.list_keys():
            if row["name"] == name and row["revoked_at"] is None:
                sk.revoke_key(row["id"])
    except Exception:  # noqa: BLE001
        log.exception("apps: could not revoke the vault key of %s", app_id)
    try:
        os.remove(_key_path(app_id))
    except FileNotFoundError:
        pass


def vault_env(app_id: str, workspace_host: str, port: int) -> dict[str, str]:
    token = ensure_vault_key(app_id)
    if not token:
        return {}
    return {VAULT_KEY_ENV: token,
            VAULT_URL_ENV: f"http://{workspace_host}:{port}/api/apps/secrets"}


# ---- proxy token -------------------------------------------------------
#
# Proof that a request reached the mounter THROUGH core's IdentityGuard +
# reverse proxy rather than by dialling the container on the shared app
# network. Random, independent of every workspace credential (never derived
# from the workspace API key), held only in the 0600 secrets dir and in the
# mounter's own container env.


def _proxy_token_path(app_id: str) -> str:
    return os.path.join(paths.secrets_dir(), f"{app_id}.proxy-token")


def read_proxy_token(app_id: str) -> str:
    """The app's current proxy token, or ``""`` (none issued / unreadable)."""
    try:
        with open(_proxy_token_path(app_id), encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def ensure_proxy_token(app_id: str) -> str:
    """Mint (once) and return the app's proxy token; ``""`` on failure.

    Stable across restarts and safe under concurrent workers: creation is
    ``O_EXCL`` on a temp file published with ``link`` (fails if it already
    exists), so exactly one token wins and every worker reads that one.
    """
    existing = read_proxy_token(app_id)
    if existing:
        return existing
    path = _proxy_token_path(app_id)
    tmp = f"{path}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(secrets.token_urlsafe(48))
        try:
            os.link(tmp, path)  # atomic; loses cleanly to a concurrent winner
        except FileExistsError:
            pass
        finally:
            os.remove(tmp)
        return read_proxy_token(app_id)
    except Exception:  # noqa: BLE001
        log.exception("apps: could not provision a proxy token for %s", app_id)
        return ""


def revoke_proxy_token(app_id: str) -> None:
    """Uninstall: forget the token. Idempotent."""
    try:
        os.remove(_proxy_token_path(app_id))
    except FileNotFoundError:
        pass
    except OSError:
        log.exception("apps: could not remove the proxy token of %s", app_id)


def proxy_env(app_id: str) -> dict[str, str]:
    token = ensure_proxy_token(app_id)
    return {PROXY_TOKEN_ENV: token} if token else {}


#: Roles that may act as a human operator of this workspace.
OPERATOR_ROLES = frozenset({"owner", "admin", "member"})
#: aw-backend's login-session lifetime (identity_auth.JWT_EXPIRY_HOURS, 365d)
#: plus a day of slack. A longer-lived token is not a login session.
MAX_SESSION_S = (365 + 1) * 24 * 3600
#: Claims that mark a token as something other than an interactive login.
_NON_LOGIN_CLAIMS = ("cred_kind", "token_use", "aud", "agent_slugs")


def _membership_role(claims: dict, workspace: str) -> str:
    """Lower-cased role of the caller in ``workspace`` ('' if none).

    Both claim spellings are honoured (``workspace`` as login emits it,
    ``workspace_slug`` as older tokens/tests do); malformed entries are
    ignored. ``workspace`` is the workspace slug, as emitted by aw-backend's
    login (``memberships_for`` in identity_claims.py: ``{"workspace":
    r.workspace_slug, "role": r.role}``) and compared to ``AW_WORKSPACE``.
    If several entries name this workspace, the *least* privileged
    role wins, so a stray extra entry can never upgrade a caller.
    """
    roles = []
    for m in claims.get("memberships") or []:
        if not isinstance(m, dict):
            continue
        if str(m.get("workspace") or m.get("workspace_slug") or "") == workspace:
            roles.append(str(m.get("role") or "").strip().lower())
    if not roles or any(r not in OPERATOR_ROLES for r in roles):
        return ""
    return roles[0]


def _login_lifetime_ok(claims: dict) -> bool:
    iat, exp = claims.get("iat"), claims.get("exp")
    if isinstance(iat, bool) or isinstance(exp, bool):
        return False
    if not isinstance(iat, (int, float)) or not isinstance(exp, (int, float)):
        return False
    return 0 < exp - iat <= MAX_SESSION_S


def _is_guest(claims: dict) -> bool:
    return bool(claims.get("guest")) or any(
        str(claims.get(k) or "").lower() == "guest" for k in ("role", "kind", "user_type"))


_warned_workspace_unset = False


def _warn_workspace_unset() -> None:
    """Once per process: with AW_WORKSPACE unset no human can be ``user``."""
    global _warned_workspace_unset
    if not _warned_workspace_unset:
        _warned_workspace_unset = True
        log.error("apps: AW_WORKSPACE is unset, so no caller can be classified "
                  "as a 'user' operator; mounter apps will refuse every human")


def identity_kind(claims: dict | None) -> str:
    """Credential class of the verified caller.

    ``none`` (no verified identity), ``scoped``, ``api_key``, ``guest``,
    ``connector`` (a minted workspace-connector / purpose-built token),
    ``other`` (anything that is not positively a human operator), or
    ``user``.

    ``user`` is a positive allowlist: a signed-in human whose token proves
    membership of THIS workspace (``AW_WORKSPACE``) as owner/admin/member,
    carries no connector/delegation marker, and has a login-session
    lifetime. Everything unrecognised falls to ``other``, never ``user``.

    Known limits (this is a claim-only classifier, no DB lookup):

    * A connector token minted BEFORE aw-backend #45 (no ``cred_kind``
      claim) is indistinguishable from a login; only the membership and
      lifetime rules apply, and a 24h owner connector token passes both.
      Unmarked legacy connector credentials therefore still classify
      ``user`` until they expire or backend #45 is live.
    * Membership revoked after minting keeps working until ``exp``.
    * An agent that shares the operator's files or drives the operator's
      signed-in browser is inside the operator boundary; this does not
      (and cannot) separate it. Vault approval is the remaining barrier.
    * A future guest/visitor shape that still carries an owner/admin/member
      membership for this workspace would classify ``user``.
    """
    if not claims:
        return "none"
    if claims.get("scoped"):
        return "scoped"
    if claims.get("api_key"):
        return "api_key"
    if _is_guest(claims):
        return "guest"
    if not (claims.get("sub") or claims.get("user_id")):
        return "none"
    if claims.get("cred_kind"):
        return "connector" if claims.get("cred_kind") == "workspace_connector" else "other"
    if any(claims.get(k) for k in _NON_LOGIN_CLAIMS):
        return "other"
    workspace = os.environ.get("AW_WORKSPACE", "").strip()
    if not workspace:
        _warn_workspace_unset()
        return "other"
    if not claims.get("sub"):
        return "other"
    # Guest in THIS workspace only; a guest role elsewhere is irrelevant here.
    if any(str(m.get("role") or "").lower() == "guest"
           and str(m.get("workspace") or m.get("workspace_slug") or "") == workspace
           for m in claims.get("memberships") or [] if isinstance(m, dict)):
        return "guest"
    if not _membership_role(claims, workspace) or not _login_lifetime_ok(claims):
        return "other"
    return "user"


# ---- audience + doctor -------------------------------------------------


def audience(runtime) -> dict[str, Any]:
    """Who would see every published folder (shown before first mount).

    ``active`` is what actually receives the bind right now; ``declared`` but
    not active (no root, no permission) is listed so the panel never
    understates -- or overstates -- the audience.
    """
    reason = unsupported_reason()
    apps = []
    for slug in sorted(runtime.loaded_slugs()):
        loaded = runtime.get(slug)
        if loaded is None or not declares_subscriber(loaded.manifest):
            continue
        permitted = VOLUME_CAPABILITY in loaded.manifest.permissions
        apps.append({"app": slug, "active": permitted and not reason,
                     "reason": "" if permitted else f"missing {VOLUME_CAPABILITY}"})
    return {
        "supported": not reason, "reason": reason,
        "apps": apps,
        "agents": {"scope": "all agents with workspace access",
                   "mount": "/workspace-remote", "access": "read-only"},
        "all_or_nothing": True,
    }


SCAN_TIMEOUT_S = 3.0
_scan_lock = threading.Lock()


def _scan(root: str, out: list) -> None:
    try:
        entries = list(os.scandir(root))
    except FileNotFoundError:
        return
    except OSError as e:
        out.append({"path": root, "error": errno.errorcode.get(e.errno or 0, str(e))})
        return
    for entry in entries:
        try:
            entry.stat()
        except OSError as e:
            if e.errno == errno.ENOTCONN:
                out.append({"path": entry.path, "error": "ENOTCONN"})


def _stale_entries(root: str, timeout: float = SCAN_TIMEOUT_S) -> list[dict[str, str]]:
    """Dead mounts under ``root``. A wedged FUSE daemon makes ``stat`` block in
    the kernel, so the scan runs on a daemon thread with a deadline and a hang
    is reported as a problem instead of hanging doctor. At most one scan is in
    flight: while a wedged one still holds the lock, later calls report it
    without piling up more stuck threads."""
    if not _scan_lock.acquire(blocking=False):
        return [{"path": root, "error": "scan still blocked"}]
    out: list[dict[str, str]] = []

    def run() -> None:
        try:
            _scan(root, out)
        finally:
            _scan_lock.release()

    t = threading.Thread(target=run, name="remote-mounts-scan", daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        return [{"path": root, "error": "scan timed out (unresponsive mount)"}]
    return out


def status(runtime, env: dict[str, str] | None = None) -> dict[str, Any]:
    """Doctor section. ``problems`` is what should turn doctor red: a mounter
    is installed *and* the host did grant fuse, yet the root is unusable, or
    dead mounts linger. An app merely sitting Unsupported is information."""
    mounters = []
    for slug in sorted(runtime.loaded_slugs()):
        loaded = runtime.get(slug)
        if loaded is not None and declares_mounter(loaded.manifest):
            mounters.append(slug)
    reason = unsupported_reason(env)
    fuse_granted = "fuse" in hostpower.available_grants(hostpower.host_grants(env))
    stale = _stale_entries(local_root()) if mounters and not reason else []
    problems: list[str] = []
    if mounters and fuse_granted and reason:
        problems.append(reason)
    problems += [f"dead mount {s['path']} ({s['error']})" for s in stale]
    return {
        "mounters": mounters, "supported": not reason, "reason": reason,
        "root": host_root(env), "stale": stale, "problems": problems,
    }
