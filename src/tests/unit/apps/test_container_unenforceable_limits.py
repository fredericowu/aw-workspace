"""Safety net: an engine that cannot enforce memory/cpu/pids limits must not
stop an app from starting, and an engine failure must read as a sentence.

Design aw-desktop-windows-cgroup-delegation-v1 (child 2): on a Windows bundled
engine without cgroup delegation every Tier-2 start failed with
``crun: open memory.max for writing`` / ``controller pids is not available``.
"""
from __future__ import annotations

import pytest

from src.apps.containers import (UNLIMITED_PIDS, UNLIMITED_PIDS_PODMAN, _CGROUP_ERROR_RE,
                                 ContainerError, ContainerSupervisor)


class _Obj:
    id = "id-fake"
    status = "running"

    def __init__(self, labels=None):
        self.attrs = {"Config": {"Labels": labels or {}}}

    def reload(self): pass
    def remove(self, force=False): pass


class _Containers:
    def __init__(self, client):
        self._c = client

    def get(self, name):
        from docker.errors import NotFound
        if name in self._c.live:
            return self._c.live[name]
        raise NotFound("no such container")

    def run(self, image, **kwargs):
        self._c.runs.append(dict(kwargs))
        if self._c.fail:
            err = self._c.fail(kwargs)
            if err:
                raise err
        obj = _Obj(kwargs.get("labels"))
        self._c.live[kwargs["name"]] = obj
        return obj


class _Images:
    def pull(self, image, **kw): return None
    def get(self, image): return object()


class _Client:
    def __init__(self, info=None, fail=None):
        self.containers = _Containers(self)
        self.images = _Images()
        self.runs: list[dict] = []
        self.live: dict = {}
        self._info = info if info is not None else {}
        self.fail = fail

    version_payload = None

    def version(self):
        if self.version_payload is None:
            raise RuntimeError("no version")
        return self.version_payload

    def info(self):
        if isinstance(self._info, Exception):
            raise self._info
        return self._info


def _sup(monkeypatch, client, resources=True):
    s = ContainerSupervisor(socket="/dev/null")
    monkeypatch.setattr(s, "_new_client", lambda timeout: client)
    kw = {"resources": {"mem_mb": 4096, "cpus": 2}} if resources else {}
    s.register("kali", image="ghcr.io/example/kali:latest", port=3000, **kw)
    return s


def test_limits_kept_when_engine_enforces_them(monkeypatch):
    client = _Client(info={"MemoryLimit": True, "CpuCfsQuota": True, "PidsLimit": True})
    s = _sup(monkeypatch, client)
    s.start("kali")
    run = client.runs[0]
    assert run["mem_limit"] == "4096m" and run["nano_cpus"] == 2_000_000_000
    assert "pids_limit" not in run
    assert s.limits_dropped() == {}


def test_limits_dropped_when_engine_reports_no_control(monkeypatch):
    client = _Client(info={"MemoryLimit": False, "CpuCfsQuota": False, "PidsLimit": False})
    s = _sup(monkeypatch, client)
    s.start("kali")
    assert len(client.runs) == 1
    run = client.runs[0]
    assert "mem_limit" not in run and "nano_cpus" not in run
    assert run["pids_limit"] == UNLIMITED_PIDS
    assert s.limits_dropped() == {"kali": ["cpu", "memory"]}


def test_restart_reprobes_engine_without_touching_any_cache(monkeypatch):
    """Engine regains support between starts: the next start sends the limit
    again and the doctor marker is gone (no private state reset by the test)."""
    client = _Client(info={"MemoryLimit": False})
    s = _sup(monkeypatch, client)
    s.start("kali")
    assert "mem_limit" not in client.runs[0] and "kali" in s.limits_dropped()
    s.stop("kali")
    client.live.clear()
    client._info = {"MemoryLimit": True}
    s.start("kali")
    assert client.runs[1]["mem_limit"] == "4096m"
    assert s.limits_dropped() == {}


def test_dropped_limits_visible_to_another_supervisor_sharing_the_engine(monkeypatch):
    """Doctor may run on a worker that never started the app."""
    client = _Client(info={"MemoryLimit": False})
    starter = _sup(monkeypatch, client)
    starter.start("kali")
    other = _sup(monkeypatch, client)
    assert other.limits_dropped() == {"kali": ["memory"]}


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
    assert s.limits_dropped()["kali"] == ["cpu", "memory"]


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
    rt = SimpleNamespace(containers=SimpleNamespace(limits_dropped=lambda: {"kali": ["memory"]}))
    assert _limits_not_enforced_apps(rt) == [
        {"app": "kali", "limits": ["memory"],
         "detail": "resource limits not enforced on this engine"}]
    assert _limits_not_enforced_apps(SimpleNamespace(containers=None)) == []


# Exact strings from Podman 6.0.2 / crun on a Surface with no pids controller
# (card 4295bf3b): the file name is backticked, which the first regex missed.
@pytest.mark.parametrize("msg", [
    "crun: open `memory.max` for writing: No such file or directory: OCI runtime "
    "attempted to invoke a command that was not found",
    "crun: controller `pids` is not available under /sys/fs/cgroup/non-systemd/x/"
    "cgroup.controllers: OCI runtime error",
    "crun: open memory.max for writing: No such file or directory",
])
def test_cgroup_regex_matches_real_crun_wording(msg):
    assert _CGROUP_ERROR_RE.search(msg)


def test_cgroup_regex_ignores_unrelated_failure():
    assert not _CGROUP_ERROR_RE.search(
        "crun: executable file `/aw-qa-missing` not found: No such file or directory")


def test_backticked_crun_error_retries_with_podman_unlimited_pids(monkeypatch):
    from docker.errors import APIError

    def fail(kwargs):
        if "mem_limit" in kwargs or kwargs.get("pids_limit") != 0:
            return APIError("500", explanation=(
                "crun: open `memory.max` for writing: No such file or directory"))

    client = _Client(info={"MemoryLimit": True}, fail=fail)
    client.version_payload = {"Components": [{"Name": "Podman Engine"}]}
    s = _sup(monkeypatch, client)
    s.start("kali")
    assert len(client.runs) == 2
    assert client.runs[1]["pids_limit"] == UNLIMITED_PIDS_PODMAN == 0
    assert "mem_limit" not in client.runs[1]
    assert s.limits_dropped()["kali"] == ["cpu", "memory"]


def test_upfront_drop_uses_podman_value_and_docker_keeps_minus_one(monkeypatch):
    info = {"MemoryLimit": False, "PidsLimit": False}
    podman = _Client(info=info)
    podman.version_payload = {"Components": [{"Name": "Podman Engine"}]}
    _sup(monkeypatch, podman).start("kali")
    assert podman.runs[0]["pids_limit"] == 0

    docker = _Client(info=info)
    docker.version_payload = {"Components": [{"Name": "Engine"}]}
    _sup(monkeypatch, docker).start("kali")
    assert docker.runs[0]["pids_limit"] == -1


def test_podman_zero_survives_docker_py_serialization():
    """The SDK drops a plain 0 from HostConfig; the request must carry PidsLimit 0."""
    import json
    from docker.api import APIClient
    api = APIClient.__new__(APIClient)
    api._version = "1.43"
    for value, expected in ((UNLIMITED_PIDS_PODMAN, 0), (UNLIMITED_PIDS, -1)):
        hc = api.create_host_config(pids_limit=value)
        assert json.loads(json.dumps(hc))["PidsLimit"] == expected
    assert "PidsLimit" not in api.create_host_config(pids_limit=0)   # the trap


_PODMAN = {"Components": [{"Name": "Podman Engine"}]}


def _no_pids_controller(kwargs):
    from docker.errors import APIError
    if kwargs.get("pids_limit") != 0:
        return APIError("500", explanation=(
            "crun: controller `pids` is not available under /sys/fs/cgroup/x/"
            "cgroup.controllers: OCI runtime error"))


def test_podman_pids_only_fallback_is_reported_after_retry(monkeypatch):
    from types import SimpleNamespace
    from src.apps.routes import _limits_not_enforced_apps
    client = _Client(info={"PidsLimit": True}, fail=_no_pids_controller)
    client.version_payload = _PODMAN
    s = _sup(monkeypatch, client, resources=False)
    s.start("kali")
    assert len(client.runs) == 2
    assert client.runs[1]["pids_limit"] == UNLIMITED_PIDS_PODMAN == 0
    assert client.runs[1]["labels"]["aw.limits-dropped"] == "pids"
    assert s.limits_dropped() == {"kali": ["pids"]}
    rows = _limits_not_enforced_apps(SimpleNamespace(containers=s))
    assert [r["limits"] for r in rows] == [["pids"]]


def test_podman_upfront_no_resources_does_not_guess_a_default_cap(monkeypatch):
    """containers.conf may set pids_limit=0; without a refusal naming the pids
    controller the default's existence is unknown, so nothing is reported."""
    client = _Client(info={"PidsLimit": False})
    client.version_payload = _PODMAN
    s = _sup(monkeypatch, client, resources=False)
    s.start("kali")
    assert len(client.runs) == 1 and client.runs[0]["pids_limit"] == 0
    assert "aw.limits-dropped" not in client.runs[0].get("labels", {})
    assert s.limits_dropped() == {}


def test_docker_no_resources_reports_nothing(monkeypatch):
    client = _Client(info={"PidsLimit": False})
    client.version_payload = {"Components": [{"Name": "Engine"}]}
    s = _sup(monkeypatch, client, resources=False)
    s.start("kali")
    assert client.runs[0]["pids_limit"] == -1
    assert "aw.limits-dropped" not in client.runs[0].get("labels", {})
    assert s.limits_dropped() == {}


def test_enforced_start_has_no_label_and_no_pids_limit(monkeypatch):
    client = _Client(info={"MemoryLimit": True, "CpuCfsQuota": True, "PidsLimit": True})
    client.version_payload = _PODMAN
    s = _sup(monkeypatch, client, resources=False)
    s.start("kali")
    assert "pids_limit" not in client.runs[0]
    assert "aw.limits-dropped" not in client.runs[0].get("labels", {})
    assert s.limits_dropped() == {}


def test_pids_only_row_clears_after_stop_and_enforced_restart(monkeypatch):
    client = _Client(info={"PidsLimit": True}, fail=_no_pids_controller)
    client.version_payload = _PODMAN
    s = _sup(monkeypatch, client, resources=False)
    s.start("kali")
    assert s.limits_dropped() == {"kali": ["pids"]}
    s.stop("kali")
    client.live.clear()
    client.fail = None
    s.start("kali")
    assert "aw.limits-dropped" not in client.runs[-1].get("labels", {})
    assert s.limits_dropped() == {}
