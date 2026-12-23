"""The reconciler trusts the disk when the version matches (fetch-skip).

Measured on the aw host on 2026-10-09: EVERY boot re-fetched EVERY app. The
only skip on the path is ``already-loaded``, which is in-process and so
empty in a fresh process. And that is not just wasted download —
``fetch_app_repo`` swaps the package directory via ``os.replace``, taking
the app's own ``.data`` with it. The google-workspace-mcp venv (246s) and
the codegraph bundle (98s) were rebuilt from scratch on every boot, both
behind the global installer flock, delaying every queued app.

It is also what makes it possible to ship an app ALREADY installed in the
image: a new workspace is seeded from the image by ``podman cp``
(aw-remote-host, bootstrap/workspace/install.sh), and without this check
the first reconcile would throw that seed away and download everything
again.

The rule is **by version, not by presence** — keeping a ``.data`` built for
v1 while serving v2 is worse than rebuilding.
"""
from __future__ import annotations

import json
import pathlib

import pytest

from src.apps.reconciler import AppSpec, Reconciler


@pytest.fixture
def apps_root(tmp_path, monkeypatch) -> pathlib.Path:
    root = tmp_path / "apps"
    root.mkdir()
    monkeypatch.setenv("AW_APPS_ROOT", str(root))
    return root


def _install(apps_root: pathlib.Path, slug: str, version: str) -> pathlib.Path:
    pkg = apps_root / slug
    (pkg / ".data").mkdir(parents=True, exist_ok=True)
    (pkg / ".data" / "venv-marker").write_text("caro de construir")
    (pkg / "aw-app.json").write_text(json.dumps(
        {"manifest_version": 1, "id": slug, "name": slug, "version": version}))
    return pkg


class _Recorder:
    """Substitui fetch_app_repo e registra se foi chamado."""

    def __init__(self, apps_root: pathlib.Path):
        self.calls: list[tuple] = []
        self._root = apps_root

    def __call__(self, repo, ref, *, slug, **kw):
        self.calls.append((repo, ref, slug))
        # Mimics the rename-swap: the whole dir is replaced, .data included.
        pkg = _install(self._root, slug, str(ref).lstrip("v"))
        (pkg / ".data" / "venv-marker").unlink(missing_ok=True)
        return str(pkg)


def _bare(fetch) -> Reconciler:
    """Only _resolve_package_dir is exercised here; the runtime is not touched."""
    r = Reconciler.__new__(Reconciler)
    r._fetch = fetch
    return r


def _spec(slug: str, ref: str) -> AppSpec:
    return AppSpec(app_id=slug, repo=f"tekflox/aw-app-{slug}", ref=ref)


def test_same_version_on_disk_is_not_refetched(apps_root):
    _install(apps_root, "demo", "0.13.0")
    fetch = _Recorder(apps_root)

    got = _bare(fetch)._resolve_package_dir(_spec("demo", "v0.13.0"))

    assert fetch.calls == [], "re-fetched an app that was already at the right version"
    assert got == str(apps_root / "demo")


def test_the_apps_own_data_survives_the_skip(apps_root):
    """The whole point: pre-built venvs and bundles are still there."""
    _install(apps_root, "demo", "0.13.0")
    fetch = _Recorder(apps_root)

    _bare(fetch)._resolve_package_dir(_spec("demo", "v0.13.0"))

    assert (apps_root / "demo" / ".data" / "venv-marker").exists()


def test_a_different_version_still_fetches_and_wipes_data(apps_root):
    """The other half of the rule. A .data built for the old version must not
    survive a version change — rebuilding is cheaper than serving a wrong
    venv."""
    _install(apps_root, "demo", "0.12.3")
    fetch = _Recorder(apps_root)

    _bare(fetch)._resolve_package_dir(_spec("demo", "v0.13.0"))

    assert len(fetch.calls) == 1
    assert not (apps_root / "demo" / ".data" / "venv-marker").exists()


def test_nothing_on_disk_fetches(apps_root):
    fetch = _Recorder(apps_root)
    _bare(fetch)._resolve_package_dir(_spec("demo", "v0.13.0"))
    assert len(fetch.calls) == 1


def test_an_unreadable_manifest_is_treated_as_absent(apps_root):
    """The one state fetch_app_repo's atomic rename does not discard.
    Trusting it would leave a corrupted directory trusted forever."""
    pkg = apps_root / "demo"
    pkg.mkdir()
    (pkg / "aw-app.json").write_text("{ this is not json")
    fetch = _Recorder(apps_root)

    _bare(fetch)._resolve_package_dir(_spec("demo", "v0.13.0"))

    assert len(fetch.calls) == 1


def test_a_manifest_without_a_version_is_treated_as_absent(apps_root):
    pkg = apps_root / "demo"
    pkg.mkdir()
    (pkg / "aw-app.json").write_text(json.dumps({"id": "demo"}))
    fetch = _Recorder(apps_root)

    _bare(fetch)._resolve_package_dir(_spec("demo", "v0.13.0"))

    assert len(fetch.calls) == 1


@pytest.mark.parametrize("ref", ["HEAD", "main", "feature/x", "a1b2c3d"])
def test_a_non_version_ref_always_fetches(apps_root, ref):
    """A branch or sha carries no version to compare. Matching by presence
    here would freeze a dev checkout forever."""
    _install(apps_root, "demo", "0.13.0")
    fetch = _Recorder(apps_root)

    _bare(fetch)._resolve_package_dir(_spec("demo", ref))

    assert len(fetch.calls) == 1, f"ref {ref!r} should always fetch"


def test_package_dir_specs_are_untouched(tmp_path):
    """A sideloaded app (dev checkout via POST /api/apps/install) has no
    repo and never went through the fetch — this path must not change."""
    pkg = tmp_path / "sideloaded"
    pkg.mkdir()
    fetch = _Recorder(tmp_path)
    spec = AppSpec(app_id="demo", package_dir=str(pkg))

    assert _bare(fetch)._resolve_package_dir(spec) == str(pkg)
    assert fetch.calls == []
