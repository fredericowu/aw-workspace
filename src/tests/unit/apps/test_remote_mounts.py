"""Remote-folder publishing in core (card 43d5bf3b, design-aw-app-filesystem-v1).

Covers the two volume placeholders, authorization, safe degradation without
host power / shared root, the scoped vault key, the audience and doctor views.
No real mount, FUSE or host change is involved.
"""
import errno
import os
from types import SimpleNamespace

import pytest

from src.apps import remote_mounts as rm
from src.apps.runtime import ContainerError

PERMS = ("fs:workspace-data", "containers:manage", "host:device-fuse")


def _manifest(volumes, permissions=PERMS, app_id="filesystem"):
    from src.apps.manifest import Manifest

    m = Manifest.__new__(Manifest)
    m.id = app_id
    m.runtime = {"volumes": volumes}
    m.permissions = list(permissions)
    return m


def _runtime():
    from src.apps.runtime import AppRuntime

    return AppRuntime.__new__(AppRuntime)


@pytest.fixture
def host(tmp_path, monkeypatch):
    """A host that granted fuse and exported a root visible in this container."""
    home = tmp_path / "home"
    (home / "mounts").mkdir(parents=True)
    monkeypatch.setenv("AW_WORKSPACE_HOME", str(home))
    monkeypatch.setenv("AW_HOST_POWER", "fuse")
    monkeypatch.setenv(rm.ROOT_ENV, "/host/aw/.aw-workspace/mounts")
    return home


MOUNTER = {"source": "$AW_REMOTE_MOUNTS_ROOT", "target": "/remote-mounts", "mode": "rw"}
SUBSCRIBER = {"source": "$AW_REMOTE_FOLDERS", "target": "/workspace-remote", "mode": "ro"}


def test_mounter_gets_the_root_rw_rshared(host, tmp_path):
    binds = _runtime()._container_volumes(
        _manifest([MOUNTER]), str(tmp_path), granted=list(PERMS))
    assert binds == {"/host/aw/.aw-workspace/mounts":
                     {"bind": "/remote-mounts", "mode": "rw,rshared"}}


def test_subscriber_gets_the_root_ro_rslave(host, tmp_path):
    binds = _runtime()._container_volumes(
        _manifest([SUBSCRIBER], permissions=("fs:workspace-data",)),
        str(tmp_path), granted=["fs:workspace-data"])
    assert binds == {"/host/aw/.aw-workspace/mounts":
                     {"bind": "/workspace-remote", "mode": "ro,rslave"}}


def test_subscriber_cannot_be_declared_writable(host, tmp_path):
    bad = dict(SUBSCRIBER, mode="rw")
    with pytest.raises(ContainerError, match="read-only"):
        _runtime()._container_volumes(
            _manifest([bad], permissions=("fs:workspace-data",)), str(tmp_path),
            granted=["fs:workspace-data"])


def test_mounter_must_be_granted_fuse_not_merely_declare_it(host, tmp_path):
    # an unsigned app declares host:device-fuse but filter_grants strips it
    with pytest.raises(ContainerError, match="host:device-fuse"):
        _runtime()._container_volumes(
            _manifest([MOUNTER]), str(tmp_path), granted=["fs:workspace-data"])
    # a caller that cannot supply the granted set is denied, not trusted
    with pytest.raises(ContainerError, match="host:device-fuse"):
        _runtime()._container_volumes(_manifest([MOUNTER]), str(tmp_path))


@pytest.mark.parametrize("source", [MOUNTER, SUBSCRIBER])
def test_both_placeholders_need_the_data_permission(host, tmp_path, source):
    with pytest.raises(ContainerError, match="fs:workspace-data"):
        _runtime()._container_volumes(
            _manifest([source], permissions=("host:device-fuse",)),
            str(tmp_path), granted=["host:device-fuse"])


def test_mounter_must_be_read_write(host, tmp_path):
    with pytest.raises(ContainerError, match="read-write"):
        _runtime()._container_volumes(
            _manifest([dict(MOUNTER, mode="ro")]), str(tmp_path), granted=list(PERMS))


@pytest.mark.parametrize("break_it", ["no_fuse_power", "no_env", "root_not_visible"])
def test_unsupported_host_expands_to_nothing_for_both(host, tmp_path, monkeypatch, break_it):
    if break_it == "no_fuse_power":
        monkeypatch.setenv("AW_HOST_POWER", "")
    elif break_it == "no_env":
        monkeypatch.delenv(rm.ROOT_ENV)
    else:
        (host / "mounts").rmdir()
    rt = _runtime()
    assert rt._container_volumes(_manifest([MOUNTER]), str(tmp_path), granted=list(PERMS)) == {}
    assert rt._container_volumes(
        _manifest([SUBSCRIBER]), str(tmp_path), granted=list(PERMS)) == {}
    assert rm.unsupported_reason()


def test_relative_root_is_refused(host, monkeypatch):
    monkeypatch.setenv(rm.ROOT_ENV, "mounts")
    assert "not exported" in rm.unsupported_reason()


def test_no_mapped_folder_fallback_is_ever_produced(host, tmp_path, monkeypatch):
    """Unsupported must stay empty even if mapped folders exist."""
    monkeypatch.delenv(rm.ROOT_ENV)
    rt = _runtime()
    monkeypatch.setattr(type(rt), "_mapped_folders", staticmethod(
        lambda: [{"name": "x", "path": str(tmp_path), "mode": "rw"}]))
    assert rt._container_volumes(
        _manifest([SUBSCRIBER]), str(tmp_path), granted=list(PERMS)) == {}


# ---- vault key -----------------------------------------------------------


def test_vault_rules_reach_only_read_and_request_status():
    from src.api.scoped_api_keys import scope_allows

    r = rm.VAULT_RULES
    assert scope_allows(r, "secrets", "/secrets/db-pass/read", "POST")
    assert scope_allows(r, "secrets", "/requests/abc", "GET")
    for app, path, method in [
        ("secrets", "/secrets", "GET"),          # list names
        ("secrets", "/secrets", "POST"),         # write
        ("secrets", "/secrets/db-pass", "DELETE"),
        ("secrets", "/policies/db-pass", "PUT"),
        ("secrets", "/secrets/x/read", "GET"),
        ("kanban", "/secrets/x/read", "POST"),   # another app
        ("secrets", "/requests/abc", "POST"),
    ]:
        assert not scope_allows(r, app, path, method), (app, path, method)


def test_vault_key_is_reused_while_valid_and_replaced_when_revoked(host, monkeypatch):
    from src.api import scoped_api_keys as sk

    store = {"keys": [], "scopes": []}
    monkeypatch.setattr(sk, "list_scopes", lambda: list(store["scopes"]))

    def create_scope(name, rules):
        row = {"id": "s1", "name": name, "rules": rules}
        store["scopes"].append(row)
        return row

    def create_key(name, scope_id, ttl):
        assert scope_id == "s1" and ttl is None
        n = len(store["keys"]) + 1
        store["keys"].append({"id": f"k{n}", "name": name, "revoked_at": None,
                              "token": f"awsk_{n}"})
        return {"token": f"awsk_{n}"}

    def revoke(kid):
        for k in store["keys"]:
            if k["id"] == kid:
                k["revoked_at"] = 1.0

    monkeypatch.setattr(sk, "create_scope", create_scope)
    monkeypatch.setattr(sk, "create_key", create_key)
    monkeypatch.setattr(sk, "list_keys", lambda: list(store["keys"]))
    monkeypatch.setattr(sk, "revoke_key", revoke)
    monkeypatch.setattr(sk, "resolve_scoped_key", lambda t: next(
        ({"sub": "x"} for k in store["keys"] if k["token"] == t and not k["revoked_at"]),
        None))

    first = rm.ensure_vault_key("filesystem")
    assert first == "awsk_1" and rm.ensure_vault_key("filesystem") == "awsk_1"
    assert len(store["keys"]) == 1
    mode = os.stat(rm._key_path("filesystem")).st_mode & 0o777
    assert mode == 0o600

    revoke("k1")  # operator revoked it
    assert rm.ensure_vault_key("filesystem") == "awsk_2"

    rm.revoke_vault_key("filesystem")
    assert all(k["revoked_at"] for k in store["keys"])
    assert not os.path.exists(rm._key_path("filesystem"))


def test_vault_key_failure_degrades_to_no_env(host, monkeypatch):
    from src.api import scoped_api_keys as sk

    def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(sk, "list_scopes", boom)
    monkeypatch.setattr(sk, "list_keys", boom)
    assert rm.ensure_vault_key("filesystem") is None
    assert rm.vault_env("filesystem", "ws", 9030) == {}


# ---- audience + doctor ---------------------------------------------------


class _Rt:
    def __init__(self, apps):
        self._apps = apps

    def loaded_slugs(self):
        return list(self._apps)

    def get(self, slug):
        a = self._apps[slug]
        return SimpleNamespace(manifest=a) if a is not None else None


def test_audience_lists_only_declaring_apps_and_marks_who_is_active(host):
    rt = _Rt({
        "code-server": _manifest([SUBSCRIBER], ("fs:workspace-data",), "code-server"),
        "kb": _manifest([{"source": "$AW_WORKSPACE_FOLDERS", "target": "/x", "mode": "ro"}],
                        ("fs:workspace-data",), "kb"),
        "nodata": _manifest([SUBSCRIBER], (), "nodata"),
        "ghost": None,
    })
    out = rm.audience(rt)
    assert out["supported"] is True
    assert out["apps"] == [
        {"app": "code-server", "active": True, "reason": ""},
        {"app": "nodata", "active": False, "reason": "missing fs:workspace-data"},
    ]
    assert out["agents"]["scope"] == "all agents with workspace access"
    assert out["all_or_nothing"] is True


def test_audience_is_inactive_without_a_root(host, monkeypatch):
    monkeypatch.delenv(rm.ROOT_ENV)
    rt = _Rt({"code-server": _manifest([SUBSCRIBER], ("fs:workspace-data",), "c")})
    out = rm.audience(rt)
    assert out["supported"] is False and out["reason"]
    assert out["apps"][0]["active"] is False


def test_doctor_is_silent_when_nothing_publishes(host):
    s = rm.status(_Rt({"kb": _manifest([], (), "kb")}))
    assert s["mounters"] == [] and s["problems"] == []


def test_doctor_unsupported_without_grant_is_information_not_a_problem(host, monkeypatch):
    monkeypatch.setenv("AW_HOST_POWER", "")
    s = rm.status(_Rt({"filesystem": _manifest([MOUNTER])}))
    assert s["mounters"] == ["filesystem"] and not s["supported"]
    assert "fuse" in s["reason"] and s["problems"] == []


def test_doctor_flags_a_granted_fuse_with_no_usable_root(host, monkeypatch):
    monkeypatch.delenv(rm.ROOT_ENV)
    s = rm.status(_Rt({"filesystem": _manifest([MOUNTER])}))
    assert s["problems"] and "not exported" in s["problems"][0]


def test_doctor_flags_a_dead_mount(host, monkeypatch):
    (host / "mounts" / "nas").mkdir()
    (host / "mounts" / "ok").mkdir()
    real = os.DirEntry.stat

    class _E:
        def __init__(self, e):
            self._e, self.path = e, e.path

        def stat(self):
            if self._e.name == "nas":
                raise OSError(errno.ENOTCONN, "Transport endpoint is not connected")
            return self._e.stat()

    real_scandir = os.scandir
    monkeypatch.setattr(rm.os, "scandir", lambda p: [_E(e) for e in real_scandir(p)])
    s = rm.status(_Rt({"filesystem": _manifest([MOUNTER])}))
    assert s["stale"] == [{"path": str(host / "mounts" / "nas"), "error": "ENOTCONN"}]
    assert s["problems"] == [f"dead mount {host / 'mounts' / 'nas'} (ENOTCONN)"]


def test_doctor_reports_a_wedged_mount_instead_of_hanging(host, monkeypatch):
    import threading
    import time
    (host / "mounts" / "nas").mkdir()
    release = threading.Event()

    class _E:
        path = str(host / "mounts" / "nas")

        def stat(self):
            release.wait(30)  # a FUSE daemon that never answers

    monkeypatch.setattr(rm.os, "scandir", lambda p: [_E()])
    monkeypatch.setattr(rm, "SCAN_TIMEOUT_S", 0.3)
    t0 = time.monotonic()
    s = rm.status(_Rt({"filesystem": _manifest([MOUNTER])}))
    second = rm.status(_Rt({"filesystem": _manifest([MOUNTER])}))
    release.set()
    assert time.monotonic() - t0 < 5
    assert s["problems"] and "timed out" in s["problems"][0]
    assert second["problems"] and "blocked" in second["problems"][0]
