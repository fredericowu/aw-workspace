"""Safety net: an engine that cannot enforce memory/cpu/pids limits must not
stop an app from starting, and an engine failure must read as a sentence.

Design aw-desktop-windows-cgroup-delegation-v1 (child 2): on a Windows bundled
engine without cgroup delegation every Tier-2 start failed with
``crun: open memory.max for writing`` / ``controller pids is not available``.
"""
from __future__ import annotations

import pytest

from src.apps.containers import UNLIMITED_PIDS, ContainerError, ContainerSupervisor


class _Obj:
    id = "id-fake"
    status = "running"

    def reload(self): pass
    def remove(self, force=False): pass


class _Containers:
    def __init__(self, client):
        self._c = client

    def get(self, name):
        from docker.errors import NotFound
        raise NotFound("no such container")

    def run(self, image, **kwargs):
        self._c.runs.append(dict(kwargs))
        if self._c.fail:
            err = self._c.fail(kwargs)
            if err:
                raise err
        return _Obj()


class _Images:
    def pull(self, image, **kw): return None
    def get(self, image): return object()


class _Client:
    def __init__(self, info=None, fail=None):
        self.containers = _Containers(self)
        self.images = _Images()
        self.runs: list[dict] = []
        self._info = info if info is not None else {}
        self.fail = fail

    def info(self):
        if isinstance(self._info, Exception):
            raise self._info
        return self._info


def _sup(monkeypatch, client):
    s = ContainerSupervisor(socket="/dev/null")
    monkeypatch.setattr(s, "_new_client", lambda timeout: client)
    s.register("kali", image="ghcr.io/example/kali:latest", port=3000,
               resources={"mem_mb": 4096, "cpus": 2})
    return s


def test_limits_kept_when_engine_enforces_them(monkeypatch):
    client = _Client(info={"MemoryLimit": True, "CpuCfsQuota": True, "PidsLimit": True})
    s = _sup(monkeypatch, client)
    s.start("kali")
    run = client.runs[0]
    assert run["mem_limit"] == "4096m" and run["nano_cpus"] == 2_000_000_000
    assert "pids_limit" not in run
    assert s.limits_dropped == {}


def test_limits_dropped_when_engine_reports_no_control(monkeypatch):
    client = _Client(info={"MemoryLimit": False, "CpuCfsQuota": False, "PidsLimit": False})
    s = _sup(monkeypatch, client)
    s.start("kali")
    assert len(client.runs) == 1
    run = client.runs[0]
    assert "mem_limit" not in run and "nano_cpus" not in run
    assert run["pids_limit"] == UNLIMITED_PIDS
    assert s.limits_dropped == {"kali": ["cpu", "memory"]}


def test_doctor_marker_clears_when_a_later_start_keeps_limits(monkeypatch):
    client = _Client(info={"MemoryLimit": False})
    s = _sup(monkeypatch, client)
    s.start("kali")
    assert "kali" in s.limits_dropped
    s._engine_limits_cache = set()          # engine fixed
    s.start("kali")
    assert s.limits_dropped == {}


def test_marker_clears_on_stop(monkeypatch):
    client = _Client(info={"MemoryLimit": False})
    s = _sup(monkeypatch, client)
    s.start("kali")
    s.stop("kali")
    assert s.limits_dropped == {}


def test_lying_engine_gets_one_retry_without_limits(monkeypatch):
    from docker.errors import APIError

    def fail(kwargs):
        if "mem_limit" in kwargs:
            return APIError("500 Server Error", explanation=(
                "crun: open memory.max for writing: No such file or directory"))

    client = _Client(info={}, fail=fail)
    s = _sup(monkeypatch, client)
    s.start("kali")
    assert len(client.runs) == 2
    assert "mem_limit" not in client.runs[1] and client.runs[1]["pids_limit"] == UNLIMITED_PIDS
    assert s.limits_dropped["kali"] == ["cpu", "memory"]


def test_info_failure_is_trusted_not_fatal(monkeypatch):
    client = _Client(info=RuntimeError("boom"))
    s = _sup(monkeypatch, client)
    s.start("kali")
    assert client.runs[0]["mem_limit"] == "4096m"


def test_other_engine_failure_becomes_a_readable_container_error(monkeypatch):
    from docker.errors import APIError

    client = _Client(fail=lambda kw: APIError(
        "500 Server Error for http+docker://x/containers/create", explanation="image not known"))
    s = _sup(monkeypatch, client)
    with pytest.raises(ContainerError) as exc:
        s.start("kali")
    first = str(exc.value).splitlines()[0]
    assert first == "The container engine refused to start kali: image not known"
    assert len(client.runs) == 1   # no retry for an unrelated failure


def test_limits_not_enforced_doctor_section(monkeypatch):
    from types import SimpleNamespace
    from src.apps.routes import _limits_not_enforced_apps
    rt = SimpleNamespace(containers=SimpleNamespace(limits_dropped={"kali": ["memory"]}))
    assert _limits_not_enforced_apps(rt) == [
        {"app": "kali", "limits": ["memory"],
         "detail": "resource limits not enforced on this engine"}]
    assert _limits_not_enforced_apps(SimpleNamespace(containers=None)) == []
