"""Reconciler tests (F3 acceptance core) — desired-vs-actual convergence.

Uses a fresh ``AppRuntime`` on a bare FastAPI host, an in-memory fake cloud
registry + local mirror (so no PG/network), and a fake ``fetch`` (a plain
directory copy) injected into the ``Reconciler`` in place of the real HTTP
tarball fetch (``src/apps/fetch.py``) — the reconciler's own convergence
logic is what's under test here, not the fetch transport (see
``test_fetch.py`` for tarball-download/extraction coverage). Proves:

* install → repo fetched, plugin hot-loaded (route answers), registry rows written;
* workspace recreation (fresh runtime, empty loaded-set, registry populated) →
  the reconciler auto-reinstalls with no manual step;
* uninstall → plugin gone, journal residue-free, repo removed, rows deleted;
* reconcile removes an app that is loaded but no longer desired.
"""
from __future__ import annotations

import asyncio
import shutil
import sys
import textwrap
import threading
import time
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from src.apps import fetch as fetch_mod
from src.apps.reconciler import AppSpec, Reconciler
from src.apps.runtime import AppRuntime


def _async(coro):
    return asyncio.run(coro)


def _fake_fetch(repo: str, ref: str = "HEAD", *, slug: str, token=None, dest=None) -> str:
    """Stand-in for the real tarball fetch: ``repo`` is a source dir on disk."""
    dest = dest or fetch_mod.package_dir_for(slug)
    if dest != repo:
        if shutil.os.path.exists(dest):  # noqa: SIM108 - mirrors fetch.py's swap
            shutil.rmtree(dest)
        shutil.copytree(repo, dest)
    return dest


def _make_app_repo(tmp_path, slug="widget", version="1.0.0", dependencies=None,
                    reload_mcp_gateway_on_save=False):
    src = tmp_path / f"src_{slug}_{version}"
    src.mkdir()
    deps_json = ""
    if dependencies:
        import json
        deps_json = ',\n      "dependencies": ' + json.dumps({"apps": dependencies})
    mcp_json = ',\n      "mcp": {"reload_on_save": true}' if reload_mcp_gateway_on_save else ""
    (src / "aw-app.json").write_text(textwrap.dedent(f"""
    {{
      "manifest_version": 1,
      "id": "{slug}",
      "name": "{slug}",
      "version": "{version}",
      "tier": "inprocess",
      "runtime": {{"entrypoint": "plugin:AppPlugin"}},
      "permissions": ["routes:register"],
      "contributes": {{"routes": [{{"prefix": "/api/apps/{slug}"}}]{mcp_json}}}
      {deps_json}
    }}
    """))
    (src / "plugin.py").write_text(textwrap.dedent(f"""
        from fastapi import FastAPI
        class AppPlugin:
            async def activate(self, ctx):
                api = FastAPI()
                @api.get("/")
                async def root():
                    return {{"app": "{slug}", "ok": True}}
                ctx.routes.register(api)
            async def deactivate(self):
                return None
    """))
    return str(src)


def _write_app_manifest(dir_path: Path, slug, version="1.0.0", dependencies=None):
    """Like ``_make_app_repo``, but writes INTO an existing directory instead
    of creating its own ``src_<slug>_<version>`` child — for building a
    dependency app nested inside a parent app's own checkout (e.g.
    aw-app-crispal/deploy)."""
    import json
    dir_path.mkdir(parents=True, exist_ok=True)
    deps_json = ""
    if dependencies:
        deps_json = ',\n      "dependencies": ' + json.dumps({"apps": dependencies})
    (dir_path / "aw-app.json").write_text(textwrap.dedent(f"""
    {{
      "manifest_version": 1,
      "id": "{slug}",
      "name": "{slug}",
      "version": "{version}",
      "tier": "inprocess",
      "runtime": {{"entrypoint": "plugin:AppPlugin"}},
      "permissions": ["routes:register"],
      "contributes": {{"routes": [{{"prefix": "/api/apps/{slug}"}}]}}
      {deps_json}
    }}
    """))
    (dir_path / "plugin.py").write_text(textwrap.dedent(f"""
        from fastapi import FastAPI
        class AppPlugin:
            async def activate(self, ctx):
                api = FastAPI()
                @api.get("/")
                async def root():
                    return {{"app": "{slug}", "ok": True}}
                ctx.routes.register(api)
            async def deactivate(self):
                return None
    """))
    return str(dir_path)


def test_sideloaded_dependency_package_dir_relative_resolves_against_parent(tmp_path, monkeypatch):
    """crispal-dev:sideload-breaks-on-crispal-deploy-package-dir — a
    dependency nested inside the parent app's own checkout (e.g.
    aw-app-crispal/deploy) must resolve against wherever THIS install
    actually put the parent, not a path baked in for one install mode.

    A sideload's package_dir is an arbitrary directory under repos/, never
    apps_root()/<slug> — ``package_dir_relative`` is what lets the nested
    dependency still be found there."""
    cloud = FakeCloud()
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)

    parent_dir = tmp_path / "sideload-checkout"
    _write_app_manifest(
        parent_dir, "crispal",
        dependencies=[{"id": "crispal-deploy", "required": True,
                       "package_dir_relative": "deploy"}],
    )
    _write_app_manifest(parent_dir / "deploy", "crispal-deploy")

    async def run():
        summary = await rc.install(AppSpec(app_id="crispal", package_dir=str(parent_dir)))
        assert summary["dependencies_installed"] == ["crispal-deploy"]
        assert rt.is_loaded("crispal-deploy")
        assert rt.is_loaded("crispal")

    _async(run())


def test_dependency_hardcoded_marketplace_package_dir_breaks_under_sideload(tmp_path, monkeypatch):
    """The bug itself: a dependency's package_dir hardcoded to the
    MARKETPLACE extraction path (apps_root()/<parent>/deploy) resolves for a
    marketplace install but not a sideload, whose package_dir is an
    unrelated directory elsewhere — exactly what deinstalled aw-app-crispal
    on every sideload. Guards against the hardcoded-absolute pattern
    reappearing now that package_dir_relative is the supported fix."""
    cloud = FakeCloud()
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)

    parent_dir = tmp_path / "sideload-checkout"
    marketplace_dep_path = str(Path(fetch_mod.package_dir_for("crispal")) / "deploy")
    _write_app_manifest(
        parent_dir, "crispal",
        dependencies=[{"id": "crispal-deploy", "required": True,
                       "package_dir": marketplace_dep_path}],
    )
    _write_app_manifest(parent_dir / "deploy", "crispal-deploy")

    async def run():
        with pytest.raises(ValueError, match="crispal-deploy"):
            await rc.install(AppSpec(app_id="crispal", package_dir=str(parent_dir)))

    _async(run())


def _make_app_repo_with_permissions(tmp_path, slug, version, permissions):
    """Same shape as _make_app_repo, with the manifest's permission list under
    test — the thing an update is supposed to re-read."""
    import json
    src = tmp_path / f"src_{slug}_{version}"
    src.mkdir()
    (src / "aw-app.json").write_text(json.dumps({
        "manifest_version": 1,
        "id": slug,
        "name": slug,
        "version": version,
        "tier": "inprocess",
        "runtime": {"entrypoint": "plugin:AppPlugin"},
        "permissions": permissions,
        "contributes": {"routes": [{"prefix": f"/api/apps/{slug}"}]},
    }))
    (src / "plugin.py").write_text(textwrap.dedent("""
        from fastapi import FastAPI
        class AppPlugin:
            async def activate(self, ctx):
                ctx.routes.register(FastAPI())
            async def deactivate(self):
                return None
    """))
    return str(src)


class FakeCloud:
    """In-memory stand-in for the aw-backend cloud registry."""

    def __init__(self, rows=None):
        self.rows = list(rows or [])
        self.configured = True

    def list_desired(self):
        return [dict(r) for r in self.rows]

    def put_desired(self, app_id, *, version, repo=None, ref="HEAD",
                    granted_permissions=None, config=None, instance_id="", signed=False):
        self.delete_desired(app_id)
        self.rows.append({"app_id": app_id, "version": version, "repo": repo, "ref": ref,
                          "granted_permissions": granted_permissions or [],
                          "config": config or {}, "signed": signed, "state": "installed"})

    def delete_desired(self, app_id, instance_id=""):
        self.rows = [r for r in self.rows if r["app_id"] != app_id]


class FakeMirror:
    def __init__(self):
        self.rows = {}

    def list(self):
        return [dict(r) for r in self.rows.values()]

    def upsert(self, spec, package_dir):
        self.rows[spec.app_id] = {
            "app_id": spec.app_id, "version": spec.version, "package_dir": package_dir,
            "repo": spec.repo, "ref": spec.ref,
            "granted_permissions": spec.granted_permissions, "config": spec.config,
            "signed": spec.signed, "state": "installed"}

    def forget(self, app_id):
        self.rows.pop(app_id, None)


async def _get(host, path):
    transport = httpx.ASGITransport(app=host)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        return await c.get(path)


def _reconciler(tmp_path, monkeypatch, cloud, fetch=None):
    monkeypatch.setenv("AW_APPS_ROOT", str(tmp_path / "apps"))
    # Isolate skills_sync's workspace root too: install()/reconcile() now
    # fan the skills mirrors out as part of a normal install/upgrade (see
    # Reconciler.install/reconcile's sync_skill_mirrors), and without this
    # that fan-out would materialize/mirror the REAL skills/ tree this
    # suite happens to run inside.
    monkeypatch.setenv("AW_WORKSPACE_CONTAINER_DIR", str(tmp_path / "root"))
    host = FastAPI()
    rt = AppRuntime(host, guard_identity=False)
    rc = Reconciler(rt, cloud=cloud, local=FakeMirror(),
                    fetch=fetch or _fake_fetch)
    return host, rt, rc


def test_install_fetches_hot_loads_and_writes_registry(tmp_path, monkeypatch):
    repo = _make_app_repo(tmp_path)
    cloud = FakeCloud()
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)

    async def run():
        await rc.install(AppSpec(app_id="widget", repo=repo, ref="main"))
        assert rt.is_loaded("widget")
        r = await _get(host, "/api/apps/widget/")
        assert r.status_code == 200 and r.json() == {"app": "widget", "ok": True}
        # registry + mirror both recorded
        assert [row["app_id"] for row in cloud.list_desired()] == ["widget"]
        assert "widget" in rc.local.rows
        assert (tmp_path / "apps" / "widget" / "aw-app.json").exists()

    _async(run())


def test_install_loads_required_app_dependencies_first(tmp_path, monkeypatch):
    dep_repo = _make_app_repo(tmp_path, "proxy")
    browser_repo = _make_app_repo(
        tmp_path,
        "browser",
        dependencies=[{"id": "proxy", "package_dir": dep_repo}],
    )
    cloud = FakeCloud()
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)

    async def run():
        summary = await rc.install(AppSpec(app_id="browser", repo=browser_repo, ref="main"))
        assert summary["dependencies_installed"] == ["proxy"]
        assert rt.loaded_slugs() == ["proxy", "browser"]

        desired_browser_only = [{
            "app_id": "browser",
            "version": "1.0.0",
            "repo": browser_repo,
            "ref": "main",
            "granted_permissions": ["routes:register"],
            "config": {},
            "state": "installed",
        }]
        result = await rc.reconcile(desired_browser_only)
        assert result["removed"] == []
        assert rt.is_loaded("proxy")
        assert rt.is_loaded("browser")

    _async(run())


def test_recreation_auto_reinstalls_from_registry(tmp_path, monkeypatch):
    """Acceptance (b): a fresh runtime with an EMPTY loaded-set but a populated
    cloud registry reinstalls the app with no manual step."""
    repo = _make_app_repo(tmp_path)
    # registry already has the app (as if a prior install / another worker wrote it)
    cloud = FakeCloud([{"app_id": "widget", "version": "1.0.0", "repo": repo,
                        "ref": "main", "granted_permissions": ["routes:register"],
                        "config": {}, "state": "installed"}])
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)

    async def run():
        assert rt.loaded_slugs() == []          # fresh runtime — nothing loaded
        result = await rc.reconcile()           # boot-equivalent converge
        assert result["source"] == "cloud"
        assert result["installed"] == ["widget"]
        assert rt.is_loaded("widget")
        r = await _get(host, "/api/apps/widget/")
        assert r.status_code == 200

    _async(run())


def test_local_fallback_preserves_signed_component_grants(tmp_path, monkeypatch):
    """A signed component app must keep ``ui:code`` when boot reconcile falls
    back to the local mirror; otherwise the SPA downgrades it and never imports
    the bundle.

    The fixture declares ``ui:code`` in its manifest, as the real devctl does:
    the manifest is what an app REQUESTS, and a grant can only narrow it. It
    used to declare only ``routes:register`` while the spec asked for both,
    which no real flow produces — the SPA and CLI send no grant at all, and the
    cloud row mirrors back what the workspace derived from the manifest.
    """
    repo = _make_app_repo_with_permissions(
        tmp_path, "devctl", "1.0.0", ["routes:register", "ui:code"])
    cloud = FakeCloud()
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)

    async def run():
        await rc.install(AppSpec(
            app_id="devctl",
            repo=repo,
            ref="main",
            granted_permissions=["routes:register", "ui:code"],
            signed=True,
        ))

        fallback_rows = rc.local.list()
        assert fallback_rows[0]["signed"] is True
        assert "ui:code" in fallback_rows[0]["granted_permissions"]

        fresh_host = FastAPI()
        fresh_rt = AppRuntime(fresh_host, guard_identity=False)
        fallback = Reconciler(
            fresh_rt,
            cloud=FakeCloud(),
            local=rc.local,
            fetch=_fake_fetch,
        )
        fallback.cloud.configured = False

        result = await fallback.reconcile()
        assert result["source"] == "local"
        loaded = fresh_rt.get("devctl")
        assert loaded is not None
        assert loaded.signed is True
        assert "ui:code" in loaded.granted_permissions

    _async(run())


def test_uninstall_is_residue_free(tmp_path, monkeypatch):
    repo = _make_app_repo(tmp_path)
    cloud = FakeCloud()
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)

    async def run():
        await rc.install(AppSpec(app_id="widget", repo=repo, ref="main"))
        assert (tmp_path / "apps" / "widget").exists()

        res = await rc.uninstall("widget")
        assert res["uninstalled"] is True and res["repo_removed"] is True
        assert not rt.is_loaded("widget")
        assert rt.journal.entries_for("widget") == []          # journal clean
        assert not any(n.startswith("aw_apps.widget") for n in sys.modules)
        assert cloud.list_desired() == []                       # registry row gone
        assert "widget" not in rc.local.rows                    # mirror row gone
        assert not (tmp_path / "apps" / "widget").exists()      # repo removed
        r = await _get(host, "/api/apps/widget/")
        assert r.status_code == 404

    _async(run())


def test_reconcile_removes_undesired_and_installs_missing(tmp_path, monkeypatch):
    repo_a = _make_app_repo(tmp_path, "aaa")
    repo_b = _make_app_repo(tmp_path, "bbb")
    cloud = FakeCloud()
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)

    async def run():
        # start with aaa loaded + in the registry
        await rc.install(AppSpec(app_id="aaa", repo=repo_a, ref="main"))
        # now the desired set is {bbb} only — aaa must be removed, bbb installed
        cloud.rows = [{"app_id": "bbb", "version": "1.0.0", "repo": repo_b, "ref": "main",
                       "granted_permissions": ["routes:register"], "config": {},
                       "state": "installed"}]
        result = await rc.reconcile()
        assert result["installed"] == ["bbb"]
        assert result["removed"] == ["aaa"]
        assert rt.is_loaded("bbb") and not rt.is_loaded("aaa")
        assert not result["errors"]

    _async(run())


def test_reconcile_version_drift_triggers_upgrade_uninstall_then_install(tmp_path, monkeypatch):
    """ADR app-update-mechanism.md, Metade B (1): a desired.version bump for an
    app already loaded is an upgrade — uninstall the old version, then install
    the new one, in that order."""
    repo_v1 = _make_app_repo(tmp_path, "widget", "1.0.0")
    cloud = FakeCloud()
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)

    async def run():
        await rc.install(AppSpec(app_id="widget", repo=repo_v1, ref="main"))
        assert rt.get("widget").manifest.version == "1.0.0"

        repo_v2 = _make_app_repo(tmp_path, "widget", "2.0.0")
        cloud.rows = [{"app_id": "widget", "version": "2.0.0", "repo": repo_v2,
                       "ref": "main", "granted_permissions": ["routes:register"],
                       "config": {}, "state": "installed"}]

        calls: list[tuple[str, str]] = []
        real_uninstall = rc.uninstall
        real_install = rc.install

        async def spy_uninstall(app_id, **kw):
            calls.append(("uninstall", app_id))
            return await real_uninstall(app_id, **kw)

        async def spy_install(spec, **kw):
            calls.append(("install", spec.app_id))
            return await real_install(spec, **kw)

        rc.uninstall = spy_uninstall
        rc.install = spy_install

        result = await rc.reconcile()
        assert result["upgraded"] == ["widget"]
        assert result["installed"] == [] and result["removed"] == []
        assert not result["errors"]
        assert calls == [("uninstall", "widget"), ("install", "widget")]
        assert rt.get("widget").manifest.version == "2.0.0"

    _async(run())


def test_update_shaped_reconcile_fans_the_skill_mirrors_out_in_request(tmp_path, monkeypatch):
    """The residual gap this card closes (card 3ca5bf3b): ``POST
    /api/apps/{slug}/update`` goes through ``Reconciler.reconcile()``, not
    ``install()`` directly (see ``update_app`` in src/apps/routes.py) — so a
    single-app version-drift upgrade, exactly like the one above, must also
    refresh the .claude/.cursor/.gemini mirrors in-request, without a manual
    ``aw-workspace-cli agent sync`` and without waiting for the next boot.
    ``reconcile()``'s ``sync_skill_mirrors`` defaults to True for exactly
    this caller."""
    repo_v1 = _make_app_repo(tmp_path, "widget", "1.0.0")
    cloud = FakeCloud()
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)

    root = tmp_path / "root"
    native_skill = root / "native-skills" / "demo-skill"

    async def run():
        await rc.install(AppSpec(app_id="widget", repo=repo_v1, ref="main"))

        # Added only AFTER the initial install, so the mirror copy below can
        # only have come from the upcoming reconcile()'s OWN fan-out — not
        # from install()'s (which already ran, before this skill existed).
        native_skill.mkdir(parents=True)
        (native_skill / "SKILL.md").write_text("# demo skill\n")

        repo_v2 = _make_app_repo(tmp_path, "widget", "2.0.0")
        cloud.rows = [{"app_id": "widget", "version": "2.0.0", "repo": repo_v2,
                       "ref": "main", "granted_permissions": ["routes:register"],
                       "config": {}, "state": "installed"}]

        result = await rc.reconcile()  # default sync_skill_mirrors=True
        assert result["upgraded"] == ["widget"]

        for cli in ("claude", "cursor", "gemini"):
            mirrored = root / f".{cli}" / "skills" / "demo-skill" / "SKILL.md"
            assert mirrored.is_file(), f".{cli}/skills was not fanned out in-request"
            assert mirrored.read_text() == "# demo skill\n"

    _async(run())


def test_boot_style_reconcile_does_not_fan_the_skill_mirrors_out(tmp_path, monkeypatch):
    """The other half of the same constraint: an unattended multi-app
    convergence pass — what ``reconcile_on_boot`` and the periodic
    convergence watchdog both run, see their ``sync_skill_mirrors=False``
    calls in src/apps/routes.py — must NOT rewrite the shared mirror dirs
    itself. ``sync_on_boot`` (boot) or the next explicit action owns that
    instead, so N converged apps never redo the same mirror copy."""
    repo = _make_app_repo(tmp_path, "widget", "1.0.0")
    cloud = FakeCloud([{"app_id": "widget", "version": "1.0.0", "repo": repo,
                        "ref": "main", "granted_permissions": ["routes:register"],
                        "config": {}, "state": "installed"}])
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)

    root = tmp_path / "root"
    native_skill = root / "native-skills" / "demo-skill"
    native_skill.mkdir(parents=True)
    (native_skill / "SKILL.md").write_text("# demo skill\n")

    async def run():
        result = await rc.reconcile(sync_skill_mirrors=False)
        assert result["installed"] == ["widget"]
        assert rt.is_loaded("widget")

        for cli in ("claude", "cursor", "gemini"):
            assert not (root / f".{cli}" / "skills" / "demo-skill").exists(), (
                f".{cli}/skills was fanned out during a boot-style reconcile pass")

    _async(run())


def test_concurrent_installs_do_not_race_the_skill_mirror_fan_out(tmp_path, monkeypatch):
    """``_provisioning()`` releases its lock before the fan-out runs
    (deliberately — see ``install()``'s own docstring, so a slow fan-out
    never makes another worker's install wait on it), so two installs of
    DIFFERENT apps could otherwise launch two concurrent
    ``asyncio.to_thread(skills_sync.sync_all)`` calls and interleave writes/
    deletes against the same shared mirror dirs. ``_skill_mirror_lock`` must
    serialize them within this process."""
    from src.libs import skills_sync as skills_sync_mod

    repo_a = _make_app_repo(tmp_path, "aaa")
    repo_b = _make_app_repo(tmp_path, "bbb")
    cloud = FakeCloud()
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)

    in_flight = 0
    max_concurrent = 0
    real_sync_all = skills_sync_mod.sync_all

    def spy_sync_all(*a, **kw):
        nonlocal in_flight, max_concurrent
        in_flight += 1
        max_concurrent = max(max_concurrent, in_flight)
        try:
            time.sleep(0.05)  # runs on a real OS thread via asyncio.to_thread
            return real_sync_all(*a, **kw)
        finally:
            in_flight -= 1

    monkeypatch.setattr(skills_sync_mod, "sync_all", spy_sync_all)

    async def run():
        await asyncio.gather(
            rc.install(AppSpec(app_id="aaa", repo=repo_a, ref="main")),
            rc.install(AppSpec(app_id="bbb", repo=repo_b, ref="main")),
        )
        assert max_concurrent == 1, (
            f"{max_concurrent} concurrent skills_sync.sync_all() calls — the "
            "fan-out lock did not serialize them")

    _async(run())


def test_reconcile_no_version_drift_is_a_noop(tmp_path, monkeypatch):
    repo = _make_app_repo(tmp_path, "widget", "1.0.0")
    cloud = FakeCloud()
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)

    async def run():
        await rc.install(AppSpec(app_id="widget", repo=repo, ref="main"))

        result = await rc.reconcile()
        assert result["upgraded"] == []
        assert result["installed"] == [] and result["removed"] == []
        assert rt.get("widget").manifest.version == "1.0.0"

    _async(run())


def test_reconcile_one_bad_app_does_not_block_others(tmp_path, monkeypatch):
    repo_ok = _make_app_repo(tmp_path, "good")
    cloud = FakeCloud([
        {"app_id": "good", "version": "1.0.0", "repo": repo_ok, "ref": "main",
         "granted_permissions": ["routes:register"], "config": {}, "state": "installed"},
        {"app_id": "broken", "version": "1.0.0", "repo": "file:///no/such/repo",
         "ref": "main", "granted_permissions": [], "config": {}, "state": "installed"},
    ])
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)

    async def run():
        result = await rc.reconcile()
        assert "good" in result["installed"]
        assert rt.is_loaded("good")
        assert any(e["app_id"] == "broken" for e in result["errors"])

    _async(run())


def test_reconcile_warns_once_for_an_unresolvable_app_then_goes_quiet(tmp_path, monkeypatch, caplog):
    """Regression for the reconcile-noise half of card 4155bf3b: a desired
    app with neither a ``repo`` nor an on-disk ``package_dir`` — exactly the
    shape of a leaked test-fixture app id (see
    ``apps-sem-repopackage-dir-falham-...`` card) — must warn loudly ONCE and
    then go quiet, not re-raise a full traceback plus a fresh ``errors[]``
    entry on every subsequent reconcile pass forever (measured live: 779
    log.exception occurrences/app over one 7-day retention window)."""
    import logging

    repo_ok = _make_app_repo(tmp_path, "good")
    cloud = FakeCloud([
        {"app_id": "good", "version": "1.0.0", "repo": repo_ok, "ref": "main",
         "granted_permissions": ["routes:register"], "config": {}, "state": "installed"},
        {"app_id": "orphan", "version": "1.0.0", "ref": "main",
         "granted_permissions": [], "config": {}, "state": "installed"},
    ])
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)

    async def run():
        caplog.set_level(logging.WARNING)
        result1 = await rc.reconcile()
        assert any(e["app_id"] == "orphan" for e in result1["errors"])
        assert any(r.levelname == "WARNING" and "orphan" in r.getMessage()
                  for r in caplog.records)

        caplog.clear()
        result2 = await rc.reconcile()
        assert not any(e["app_id"] == "orphan" for e in result2["errors"])
        assert not any("orphan" in r.getMessage() for r in caplog.records)

    _async(run())


def test_unresolvable_warning_resets_after_a_successful_install(tmp_path, monkeypatch, caplog):
    """A gap found reviewing card 4155bf3b's own fix: ``_warned_unresolvable``
    must not latch forever. An app that was unresolvable, got fixed,
    installed successfully, and LATER regresses again (a fresh mistake, not
    the original one persisting) must warn again — staying silently
    suppressed for the rest of the process's life just because it once hit
    this condition earlier is the identical silent-degradation failure mode
    this whole mechanism exists to avoid."""
    import logging

    repo_ok = _make_app_repo(tmp_path, "flaky")
    cloud = FakeCloud([
        {"app_id": "flaky", "version": "1.0.0", "ref": "main",
         "granted_permissions": [], "config": {}, "state": "installed"},
    ])
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)

    async def run():
        caplog.set_level(logging.WARNING)
        result1 = await rc.reconcile()
        assert any(e["app_id"] == "flaky" for e in result1["errors"])

        # Fixed: the desired row now has a real repo — installs cleanly.
        cloud.rows = [{"app_id": "flaky", "version": "1.0.0", "repo": repo_ok,
                       "ref": "main", "granted_permissions": [], "config": {},
                       "state": "installed"}]
        result2 = await rc.reconcile()
        assert result2["installed"] == ["flaky"]
        assert rt.is_loaded("flaky")

        # Regressed again: something external unloads it (crash, manual
        # uninstall) while its desired row independently loses its repo
        # again — a fresh occurrence of the same condition, not a holdover.
        await rc.uninstall("flaky", write_cloud=False)
        cloud.rows = [{"app_id": "flaky", "version": "1.0.0", "ref": "main",
                       "granted_permissions": [], "config": {}, "state": "installed"}]

        caplog.clear()
        result3 = await rc.reconcile()
        assert any(e["app_id"] == "flaky" for e in result3["errors"]), \
            "a resolved-then-regressed app must warn again, not stay silently suppressed"
        assert any(r.levelname == "WARNING" and "flaky" in r.getMessage()
                  for r in caplog.records)

    _async(run())


def test_install_triggers_mcp_gateway_reload_when_manifest_opts_in(tmp_path, monkeypatch):
    # An app that self-registers its own mcp.json on activate() (e.g.
    # aw-app-whiteboard) only gets picked up by an ALREADY-RUNNING
    # mcp-gateway on its own next reload/restart — install()/update() must
    # trigger that reload itself, reusing the same reload_on_save flag/hook
    # config-save already uses.
    calls = []

    async def fake_reload(runtime):
        calls.append(runtime)

    monkeypatch.setattr("src.apps.routes._reload_mcp_gateway", fake_reload)

    repo = _make_app_repo(tmp_path, "widget-mcp", reload_mcp_gateway_on_save=True)
    cloud = FakeCloud()
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)

    _async(rc.install(AppSpec(app_id="widget-mcp", repo=repo, ref="main")))

    assert len(calls) == 1
    assert calls[0] is rt


def test_install_does_not_reload_gateway_when_manifest_opts_out(tmp_path, monkeypatch):
    calls = []

    async def fake_reload(runtime):
        calls.append(runtime)

    monkeypatch.setattr("src.apps.routes._reload_mcp_gateway", fake_reload)

    repo = _make_app_repo(tmp_path, "widget-plain", reload_mcp_gateway_on_save=False)
    cloud = FakeCloud()
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)

    _async(rc.install(AppSpec(app_id="widget-plain", repo=repo, ref="main")))

    assert calls == []


def test_install_does_not_block_the_event_loop_during_fetch(tmp_path, monkeypatch):
    """Regression (reported live 2026-08-06, Frederico) — measured a real
    ~15s stall of an UNRELATED /api/health call while ``reconcile()`` was
    mid-fetch for an app upgrade. ``fetch_app_repo`` (synchronous
    httpx.stream + tarfile download/extract) was called directly from
    ``Reconciler.install()``'s async body with no ``asyncio.to_thread`` —
    fixed by offloading the fetch (and the cloud-registry writes/removes)
    to a thread, same pattern as the containers.py fix from the day before."""
    import time

    repo = _make_app_repo(tmp_path)
    cloud = FakeCloud()
    PULL_DELAY = 0.3
    TICK_TOTAL = 0.2

    def slow_fetch(*args, **kwargs):
        time.sleep(PULL_DELAY)
        return _fake_fetch(*args, **kwargs)

    monkeypatch.setenv("AW_APPS_ROOT", str(tmp_path / "apps"))
    monkeypatch.setenv("AW_WORKSPACE_CONTAINER_DIR", str(tmp_path / "root"))
    host = FastAPI()
    rt = AppRuntime(host, guard_identity=False)
    rc = Reconciler(rt, cloud=cloud, local=FakeMirror(), fetch=slow_fetch)

    async def run():
        async def other_work():
            for _ in range(4):
                await asyncio.sleep(0.05)

        start = time.monotonic()
        install_task = asyncio.create_task(
            rc.install(AppSpec(app_id="widget", repo=repo, ref="main")))
        other_task = asyncio.create_task(other_work())
        await asyncio.gather(install_task, other_task)
        elapsed = time.monotonic() - start

        assert rt.is_loaded("widget")
        assert elapsed < 0.4, (
            f"install() took {elapsed:.3f}s alongside other_work — event loop "
            f"was blocked (expected ~{max(PULL_DELAY, TICK_TOTAL)}s if truly "
            f"concurrent, ~{PULL_DELAY + TICK_TOTAL}s if serialized)"
        )

    _async(run())


# ---- MCP gateway reload triggers (install / uninstall / reconcile) --------
#
# The 2026-08-12 bug: the reload was gated on contributes.mcp.reload_on_save,
# an opt-in flag, so codegraphcontext/notion (mcp.json, flag absent) and every
# uninstall were silently skipped. The gate is now "does this app change what
# the gateway's app-scan finds" — see Reconciler._app_touches_mcp.

def _patch_reload(monkeypatch, sink):
    async def fake_reload(runtime, **kwargs):
        sink.append(runtime)
    monkeypatch.setattr("src.apps.routes._reload_mcp_gateway", fake_reload)


def test_install_reloads_gateway_for_mcp_json_on_disk_without_the_optin_flag(
        tmp_path, monkeypatch):
    """aw-app-browser / aw-app-code-server ship an mcp.json with no
    contributes.mcp block at all — the manifest alone under-reports them."""
    calls = []
    _patch_reload(monkeypatch, calls)

    repo = _make_app_repo(tmp_path, "widget-diskmcp", reload_mcp_gateway_on_save=False)
    (Path(repo) / "mcp.json").write_text('{"mcpServers": {"widget": {"type": "http"}}}')
    cloud = FakeCloud()
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)

    _async(rc.install(AppSpec(app_id="widget-diskmcp", repo=repo, ref="main")))

    assert len(calls) == 1


def test_uninstall_reloads_gateway_so_the_dead_upstream_gets_dropped(
        tmp_path, monkeypatch):
    calls = []
    _patch_reload(monkeypatch, calls)

    repo = _make_app_repo(tmp_path, "widget-mcp", reload_mcp_gateway_on_save=True)
    cloud = FakeCloud()
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)
    _async(rc.install(AppSpec(app_id="widget-mcp", repo=repo, ref="main")))
    calls.clear()

    _async(rc.uninstall("widget-mcp"))

    assert len(calls) == 1


def test_uninstall_does_not_reload_gateway_for_a_plain_app(tmp_path, monkeypatch):
    calls = []
    _patch_reload(monkeypatch, calls)

    repo = _make_app_repo(tmp_path, "widget-plain", reload_mcp_gateway_on_save=False)
    cloud = FakeCloud()
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)
    _async(rc.install(AppSpec(app_id="widget-plain", repo=repo, ref="main")))
    calls.clear()

    _async(rc.uninstall("widget-plain"))

    assert calls == []


# ---- Plugin.on_workspace_mcp_changed fan-out ------------------------------
#
# The gateway reload tells the GATEWAY the surface moved. These tests cover the
# other half: telling every loaded PLUGIN, so an app whose own long-lived
# clients were built against the old surface can invalidate them. The fan-out
# lives inside _trigger_gateway_reload precisely so it inherits that method's
# coalescing — a boot reconcile over ~50 apps must notify once, not fifty
# times.


def _make_subscriber_repo(tmp_path, slug, *, body="ctx.mcp_changed.append(1)"):
    """A plain (non-MCP) app that implements the hook. Non-MCP on purpose: it
    must be notified about OTHER apps moving the surface, which is the whole
    point — its own install triggers nothing."""
    src = tmp_path / f"src_{slug}"
    src.mkdir(exist_ok=True)
    (src / "aw-app.json").write_text(textwrap.dedent(f"""
    {{
      "manifest_version": 1,
      "id": "{slug}",
      "name": "{slug}",
      "version": "1.0.0",
      "tier": "inprocess",
      "runtime": {{"entrypoint": "plugin:AppPlugin"}},
      "permissions": [],
      "contributes": {{}}
    }}
    """))
    (src / "plugin.py").write_text(textwrap.dedent(f"""
        class AppPlugin:
            async def activate(self, ctx):
                ctx.mcp_changed = []
            async def deactivate(self):
                return None
            async def on_workspace_mcp_changed(self, ctx):
                {body}
    """))
    return str(src)


def _with_subscriber(tmp_path, monkeypatch, calls, slug="watcher", **kw):
    _patch_reload(monkeypatch, calls)
    cloud = FakeCloud()
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)
    _async(rc.install(AppSpec(
        app_id=slug, repo=_make_subscriber_repo(tmp_path, slug, **kw), ref="main")))
    # The subscriber is plain, so installing IT moved nothing.
    assert calls == []
    assert rt.get(slug).ctx.mcp_changed == []
    return host, rt, rc, cloud


def test_another_apps_install_notifies_every_loaded_plugin(tmp_path, monkeypatch):
    """The card's own title case: app B is installed, and app A — which never
    changed — is the one that has to hear about it."""
    calls = []
    host, rt, rc, cloud = _with_subscriber(tmp_path, monkeypatch, calls)

    repo = _make_app_repo(tmp_path, "widget-mcp", reload_mcp_gateway_on_save=True)
    _async(rc.install(AppSpec(app_id="widget-mcp", repo=repo, ref="main")))

    assert rt.get("watcher").ctx.mcp_changed == [1]


def test_another_apps_uninstall_notifies_every_loaded_plugin(tmp_path, monkeypatch):
    calls = []
    host, rt, rc, cloud = _with_subscriber(tmp_path, monkeypatch, calls)
    repo = _make_app_repo(tmp_path, "widget-mcp", reload_mcp_gateway_on_save=True)
    _async(rc.install(AppSpec(app_id="widget-mcp", repo=repo, ref="main")))
    rt.get("watcher").ctx.mcp_changed.clear()

    _async(rc.uninstall("widget-mcp"))

    assert rt.get("watcher").ctx.mcp_changed == [1]


def test_a_plain_apps_install_notifies_nobody(tmp_path, monkeypatch):
    """Gated on _app_touches_mcp, same as the reload it rides on. Installing a
    pure-UI app must not condemn anything — a subscriber's response is not
    free (for the warm pool it costs a CLI cold start on the next turn)."""
    calls = []
    host, rt, rc, cloud = _with_subscriber(tmp_path, monkeypatch, calls)

    repo = _make_app_repo(tmp_path, "widget-plain", reload_mcp_gateway_on_save=False)
    _async(rc.install(AppSpec(app_id="widget-plain", repo=repo, ref="main")))

    assert calls == []
    assert rt.get("watcher").ctx.mcp_changed == []


def test_a_reconcile_pass_coalesces_the_notification_to_exactly_one(
        tmp_path, monkeypatch):
    """Three MCP apps installed in ONE pass → one reload and ONE notification.
    Without the coalescing (i.e. if the fan-out sat in _trigger_gateway_reload's
    three CALLERS instead of inside it) a boot over ~50 apps would fire ~50
    times, and every warm container would be condemned repeatedly for a single
    logical change."""
    calls = []
    host, rt, rc, cloud = _with_subscriber(tmp_path, monkeypatch, calls)

    cloud.rows = [
        {"app_id": "watcher", "version": "1.0.0",
         "repo": _make_subscriber_repo(tmp_path, "watcher"), "ref": "main",
         "granted_permissions": [], "config": {}, "state": "installed"},
    ] + [
        {"app_id": f"mcp{i}", "version": "1.0.0",
         "repo": _make_app_repo(tmp_path, f"mcp{i}", reload_mcp_gateway_on_save=True),
         "ref": "main", "granted_permissions": ["routes:register"], "config": {},
         "state": "installed"}
        for i in range(3)
    ]
    result = _async(rc.reconcile())

    assert sorted(result["installed"]) == ["mcp0", "mcp1", "mcp2"]
    assert not result["errors"]
    assert len(calls) == 1
    assert rt.get("watcher").ctx.mcp_changed == [1]


def test_a_plugin_that_raises_does_not_break_the_install(tmp_path, monkeypatch):
    """The fan-out is awaited on the install critical path, so one bad
    subscriber must not fail an unrelated app's install — nor stop the walk
    before the subscribers after it."""
    calls = []
    _patch_reload(monkeypatch, calls)
    cloud = FakeCloud()
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)
    # Installed FIRST, so it is walked first: loaded_slugs() is install order.
    _async(rc.install(AppSpec(
        app_id="badsub", ref="main",
        repo=_make_subscriber_repo(tmp_path, "badsub", body='raise RuntimeError("boom")'))))
    _async(rc.install(AppSpec(
        app_id="goodsub", repo=_make_subscriber_repo(tmp_path, "goodsub"), ref="main")))

    repo = _make_app_repo(tmp_path, "widget-mcp", reload_mcp_gateway_on_save=True)
    res = _async(rc.install(AppSpec(app_id="widget-mcp", repo=repo, ref="main")))

    assert res["app_id"] == "widget-mcp"
    assert rt.is_loaded("widget-mcp")
    assert rt.get("goodsub").ctx.mcp_changed == [1]


def test_a_plugin_without_the_hook_is_skipped(tmp_path, monkeypatch):
    """Duck-typed, like on_config_reloaded's call site: every app predating
    this hook has no such method, and a Tier-2 app has no plugin at all."""
    calls = []
    _patch_reload(monkeypatch, calls)
    cloud = FakeCloud()
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)
    _async(rc.install(AppSpec(
        app_id="oldapp", repo=_make_app_repo(tmp_path, "oldapp"), ref="main")))

    repo = _make_app_repo(tmp_path, "widget-mcp", reload_mcp_gateway_on_save=True)
    _async(rc.install(AppSpec(app_id="widget-mcp", repo=repo, ref="main")))

    assert len(calls) == 1  # got as far as the reload, no AttributeError


# ---- sideloaded package_dir outside the gateway's scan root (2026-08-26) --
#
# A sideloaded app's package_dir (POST /api/apps/install {"package_dir": ...},
# a dev checkout anywhere on disk — e.g. under repos/) is never copied into
# AW_APPS_ROOT the way a repo= install is (fetch_app_repo always extracts
# straight into apps_root()/<slug>). The gateway's own scan_app_mcp_servers()
# only ever walks AW_APP_SCAN_ROOTS == apps_root(), so a sideloaded app that
# contributes.mcp was loaded, functional, and answering its own /mcp route —
# yet permanently invisible to the gateway, no matter how many times reload()
# or the periodic rescan watchdog fired. Confirmed live on aw-windows-pilot.
#
# A symlink at apps_root()/<slug> was the first fix attempted and does NOT
# work against the real deployment: mcp-gateway is its own Tier-2 container
# whose manifest bind-mounts ONLY $AW_APPS_ROOT (read-only) — a link pointing
# outside it (e.g. into repos/) is dangling from inside that container, so
# _ensure_mcp_scan_visible copies the mcp.json bytes instead.

def test_install_copies_a_sideloaded_apps_mcp_json_into_the_gateway_scan_root(
        tmp_path, monkeypatch):
    calls = []
    _patch_reload(monkeypatch, calls)

    # Lives OUTSIDE AW_APPS_ROOT on purpose — e.g. repos/aw-app-widget-mcp,
    # not fetched by the reconciler at all.
    package_dir = _make_app_repo(tmp_path, "widget-sideload-mcp",
                                 reload_mcp_gateway_on_save=True)
    mcp_json = '{"mcpServers": {"widget-sideload-mcp": {"type": "http", "url": "http://x"}}}'
    (Path(package_dir) / "mcp.json").write_text(mcp_json)
    cloud = FakeCloud()
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)

    _async(rc.install(AppSpec(app_id="widget-sideload-mcp", package_dir=package_dir)))

    assert len(calls) == 1
    copied = Path(fetch_mod.package_dir_for("widget-sideload-mcp"))
    assert not copied.is_symlink()  # a real file, not a link the gateway container can't see
    assert (copied / "mcp.json").read_text() == mcp_json
    # The real dev checkout is untouched — only its mcp.json got mirrored.
    assert not (copied / "aw-app.json").exists()
    assert (Path(package_dir) / "aw-app.json").is_file()


def test_install_copies_a_sideloaded_apps_gateway_profiles_into_the_scan_root(
        tmp_path, monkeypatch):
    """contributes.mcp.profiles renders gateway-profiles.json into
    package_dir during activate() (_render_gateway_profiles) — this must
    mirror that rendered file the same way it mirrors mcp.json, or a
    sideloaded app's named profile (e.g. aw-app-crispal's crispal-full)
    never reaches the gateway's scan root and its scoped agents see zero
    tools. Confirmed live 2026-10-05."""
    calls = []
    _patch_reload(monkeypatch, calls)

    import json

    slug = "widget-sideload-profile"
    package_dir = _make_app_repo(tmp_path, slug, reload_mcp_gateway_on_save=True)
    manifest = json.loads((Path(package_dir) / "aw-app.json").read_text())
    manifest["contributes"]["mcp"] = {
        "profiles": {f"{slug}-full": {"upstreams": [slug]}}}
    (Path(package_dir) / "aw-app.json").write_text(json.dumps(manifest))
    cloud = FakeCloud()
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)

    _async(rc.install(AppSpec(app_id=slug, package_dir=package_dir)))

    assert len(calls) == 1
    copied = Path(fetch_mod.package_dir_for(slug))
    rendered = (copied / "gateway-profiles.json")
    assert rendered.is_file()
    assert json.loads(rendered.read_text()) == {
        "profiles": {f"{slug}-full": {"upstreams": [slug]}}}
    # The real dev checkout kept its own rendered copy too.
    assert (Path(package_dir) / "gateway-profiles.json").is_file()


def test_install_does_not_copy_mcp_json_for_a_normal_marketplace_app(tmp_path, monkeypatch):
    """package_dir already IS apps_root()/<slug> for a repo= install — no
    separate copy to make, _ensure_mcp_scan_visible must no-op."""
    calls = []
    _patch_reload(monkeypatch, calls)

    repo = _make_app_repo(tmp_path, "widget-mcp2", reload_mcp_gateway_on_save=True)
    (Path(repo) / "mcp.json").write_text('{"mcpServers": {"widget-mcp2": {"type": "http"}}}')
    cloud = FakeCloud()
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)

    _async(rc.install(AppSpec(app_id="widget-mcp2", repo=repo, ref="main")))

    installed = Path(fetch_mod.package_dir_for("widget-mcp2"))
    assert (installed / "aw-app.json").is_file()  # the real fetched app, not a bare copy


def test_install_skips_the_copy_when_mcp_json_needs_its_own_package_dir(
        tmp_path, monkeypatch):
    """cwd_app_dir ties a stdio server's cwd (and its relative command/args)
    to the REAL package_dir — a bare mcp.json copy elsewhere would silently
    point it at an empty directory, so this must refuse instead."""
    calls = []
    _patch_reload(monkeypatch, calls)

    package_dir = _make_app_repo(tmp_path, "widget-sideload-stdio",
                                 reload_mcp_gateway_on_save=True)
    (Path(package_dir) / "mcp.json").write_text(
        '{"mcpServers": {"widget-sideload-stdio": '
        '{"type": "stdio", "command": "./run.sh", "cwd_app_dir": true}}}')
    cloud = FakeCloud()
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)

    _async(rc.install(AppSpec(app_id="widget-sideload-stdio", package_dir=package_dir)))

    assert len(calls) == 1  # the reload still fires — this is a visibility gap, not an install failure
    copied = Path(fetch_mod.package_dir_for("widget-sideload-stdio"))
    assert not copied.exists()


def test_uninstall_removes_the_copied_mcp_json_without_touching_the_real_repo(
        tmp_path, monkeypatch):
    calls = []
    _patch_reload(monkeypatch, calls)

    package_dir = _make_app_repo(tmp_path, "widget-sideload-mcp2",
                                 reload_mcp_gateway_on_save=True)
    (Path(package_dir) / "mcp.json").write_text(
        '{"mcpServers": {"widget-sideload-mcp2": {"type": "http", "url": "http://x"}}}')
    cloud = FakeCloud()
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)
    _async(rc.install(AppSpec(app_id="widget-sideload-mcp2", package_dir=package_dir)))
    copied = Path(fetch_mod.package_dir_for("widget-sideload-mcp2"))
    assert copied.is_dir()

    _async(rc.uninstall("widget-sideload-mcp2"))

    assert not copied.exists()
    assert Path(package_dir).is_dir()  # the real dev checkout survives


def test_reconcile_coalesces_many_app_installs_into_one_gateway_reload(
        tmp_path, monkeypatch):
    """Boot reconciles ~20 apps; each /reload re-dials every upstream, so the
    per-app calls must collapse to one at the end of the pass."""
    calls = []
    _patch_reload(monkeypatch, calls)

    repos = [_make_app_repo(tmp_path, f"widget-m{i}", reload_mcp_gateway_on_save=True)
             for i in range(3)]
    cloud = FakeCloud()
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)

    summary = _async(rc.reconcile([
        {"app_id": f"widget-m{i}", "repo": repos[i], "ref": "main"} for i in range(3)
    ]))

    assert sorted(summary["installed"]) == ["widget-m0", "widget-m1", "widget-m2"]
    assert len(calls) == 1
    assert summary["mcp_gateway_reloaded"] is True


def test_reconcile_does_not_reload_gateway_when_nothing_mcp_changed(
        tmp_path, monkeypatch):
    calls = []
    _patch_reload(monkeypatch, calls)

    repo = _make_app_repo(tmp_path, "widget-plain", reload_mcp_gateway_on_save=False)
    cloud = FakeCloud()
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)

    summary = _async(rc.reconcile([{"app_id": "widget-plain", "repo": repo, "ref": "main"}]))

    assert calls == []
    assert summary["mcp_gateway_reloaded"] is False


def test_reconciler_leaves_no_pending_reload_state_after_a_pass(tmp_path, monkeypatch):
    """_pending_gateway_reload must return to None, or every later install()
    would only ever mark a flag nobody flushes."""
    calls = []
    _patch_reload(monkeypatch, calls)

    repo = _make_app_repo(tmp_path, "widget-mcp", reload_mcp_gateway_on_save=True)
    cloud = FakeCloud()
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)

    _async(rc.reconcile([{"app_id": "widget-mcp", "repo": repo, "ref": "main"}]))
    assert rc._pending_gateway_reload is None

    calls.clear()
    repo2 = _make_app_repo(tmp_path, "widget-mcp2", reload_mcp_gateway_on_save=True)
    _async(rc.install(AppSpec(app_id="widget-mcp2", repo=repo2, ref="main")))
    assert len(calls) == 1


def test_update_grants_a_permission_the_new_manifest_added(tmp_path, monkeypatch):
    """An update must re-read the NEW version's manifest for what to request.

    Regression (aw-app-diff-tool, 2026-08-12): the request was taken from the
    spec's carried grant — the *effective* result of the previous install — so
    a permission first declared by the new version was never granted, and the
    app silently degraded wherever it guarded on ctx.has().
    """
    v1 = _make_app_repo_with_permissions(tmp_path, "widget", "1.0.0", ["routes:register"])
    cloud = FakeCloud()
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)

    _async(rc.install(AppSpec(app_id="widget", version="1.0.0", repo=v1, signed=True)))
    assert rt.get("widget").granted_permissions == ["routes:register"]

    v2 = _make_app_repo_with_permissions(
        tmp_path, "widget", "2.0.0", ["routes:register", "fs:workspace-data"])
    # Exactly what POST /api/apps/{slug}/update builds: the previous effective
    # grant carried forward onto the new version's spec.
    _async(rc.uninstall("widget", write_cloud=False))
    _async(rc.install(AppSpec(
        app_id="widget", version="2.0.0", repo=v2,
        granted_permissions=["routes:register"], signed=True)))

    assert "fs:workspace-data" in rt.get("widget").granted_permissions


def test_update_drops_a_permission_the_new_manifest_removed(tmp_path, monkeypatch):
    """The manifest is the whole request, so a withdrawn permission goes away
    instead of being carried forever by the stored grant."""
    v1 = _make_app_repo_with_permissions(
        tmp_path, "widget", "1.0.0", ["routes:register", "fs:workspace-data"])
    cloud = FakeCloud()
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)
    _async(rc.install(AppSpec(app_id="widget", version="1.0.0", repo=v1, signed=True)))

    v2 = _make_app_repo_with_permissions(tmp_path, "widget", "2.0.0", ["routes:register"])
    _async(rc.uninstall("widget", write_cloud=False))
    _async(rc.install(AppSpec(
        app_id="widget", version="2.0.0", repo=v2,
        granted_permissions=["routes:register", "fs:workspace-data"], signed=True)))

    assert rt.get("widget").granted_permissions == ["routes:register"]


def test_trust_filter_still_strips_high_risk_from_an_unsigned_app(tmp_path, monkeypatch):
    """Re-reading the manifest widens what an app may ASK for, never what it
    is granted — an unsigned app still loses ui:code."""
    repo = _make_app_repo_with_permissions(
        tmp_path, "widget", "1.0.0", ["routes:register", "ui:code"])
    cloud = FakeCloud()
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)

    _async(rc.install(AppSpec(app_id="widget", version="1.0.0", repo=repo, signed=False)))

    granted = rt.get("widget").granted_permissions
    assert "routes:register" in granted
    assert "ui:code" not in granted


class _FakeManifest:
    def __init__(self, tier, version="1.0.0"):
        self.tier = tier
        self.version = version
        self.dependencies = {}


class _FakeLoaded:
    """Stands in for a real ``LoadedApp`` without needing a container engine
    socket — only the attributes ``_reconcile_provisioned``'s trust_changed
    check actually reads."""

    def __init__(self, granted_permissions, signed, tier="container", version="1.0.0"):
        self.manifest = _FakeManifest(tier, version)
        self.granted_permissions = granted_permissions
        self.signed = signed


def test_reconcile_does_not_loop_a_container_apps_forced_containers_manage_grant(
        tmp_path, monkeypatch):
    """Regression: aw-app-crispal (+ its db/wordpress sidecars) self-recreated
    every ~30-40s, forever (bug:arvin-health-probe-false-unhealthy, 2026-09-28).

    ``runtime._load_container`` always force-adds ``containers:manage`` into
    the EFFECTIVE grant for a tier=container app, independent of ``signed``
    (the F8 signing gate is disabled) — but every automatic reconcile pass
    calls ``install(write_cloud=False)``, so that correction never reaches
    the cloud's stored desired row. Comparing the raw stored grant
    (``spec.granted_permissions``, missing ``containers:manage`` because an
    unsigned app's install flow filtered it out as high-risk) against the
    effective one (``loaded.granted_permissions``, which always has it) read
    as a permanent trust change and reinstalled the app on every single pass.
    """
    cloud = FakeCloud([
        {"app_id": "crispal", "version": "1.0.0", "repo": "unused", "ref": "main",
         "granted_permissions": ["net:outbound"], "signed": False,
         "config": {}, "state": "installed"},
    ])
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)

    monkeypatch.setattr(rt, "is_loaded", lambda app_id: True)
    monkeypatch.setattr(rt, "loaded_slugs", lambda: ["crispal"])
    monkeypatch.setattr(rt, "get", lambda app_id: _FakeLoaded(
        granted_permissions=["net:outbound", "containers:manage"], signed=False))

    calls: list[str] = []

    async def spy_uninstall(app_id, **kw):
        calls.append(app_id)

    async def spy_install(spec, **kw):
        calls.append(spec.app_id)

    rc.uninstall = spy_uninstall
    rc.install = spy_install

    result = _async(rc.reconcile())
    assert result["upgraded"] == []
    assert result["removed"] == []
    assert not result["errors"]
    assert calls == []


def test_reconcile_still_upgrades_a_container_app_that_lost_a_low_risk_permission(
        tmp_path, monkeypatch):
    """The normalization above must not swallow a REAL grant change — only
    the containers:manage force-add it exists to neutralize."""
    cloud = FakeCloud([
        {"app_id": "crispal", "version": "1.0.0", "repo": "unused", "ref": "main",
         "granted_permissions": ["net:outbound"], "signed": False,
         "config": {}, "state": "installed"},
    ])
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)

    monkeypatch.setattr(rt, "is_loaded", lambda app_id: True)
    monkeypatch.setattr(rt, "loaded_slugs", lambda: ["crispal"])
    monkeypatch.setattr(rt, "get", lambda app_id: _FakeLoaded(
        # still running with a permission the desired row no longer grants.
        granted_permissions=["net:outbound", "secrets:own", "containers:manage"],
        signed=False))

    calls: list[str] = []

    async def spy_uninstall(app_id, **kw):
        calls.append(("uninstall", app_id))

    async def spy_install(spec, **kw):
        calls.append(("install", spec.app_id))

    rc.uninstall = spy_uninstall
    rc.install = spy_install

    result = _async(rc.reconcile())
    assert result["upgraded"] == ["crispal"]
    assert calls == [("uninstall", "crispal"), ("install", "crispal")]


# ---------------------------------------------------------------------------
# A failed update must not leave the app down — both halves of that, measured
# on aw-app-crispal on 2026-08-16.
# ---------------------------------------------------------------------------

def test_a_failed_load_reverts_its_own_side_effects(tmp_path, monkeypatch):
    """A load that raises part way has usually already journaled something —
    a registered container above all. Left behind, the next attempt fails with
    "container already registered", so the app is not merely down, it is STUCK
    down: install says "already installed", update says "not installed"."""
    repo = _make_app_repo(tmp_path)
    cloud = FakeCloud()
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)

    reverted = []
    real_unload = rt.unload

    async def boom(*a, **kw):
        raise RuntimeError("load blew up half way")

    async def spy_unload(slug):
        reverted.append(slug)
        return await real_unload(slug)

    monkeypatch.setattr(rt, "load", boom)
    monkeypatch.setattr(rt, "unload", spy_unload)

    async def run():
        with pytest.raises(RuntimeError, match="blew up"):
            await rc.install(AppSpec(app_id="widget", repo=repo, ref="main"))
        assert reverted == ["widget"], "the failed load left its side effects behind"

    _async(run())


def test_a_failed_upgrade_rolls_back_to_the_running_version(tmp_path, monkeypatch):
    """An upgrade is uninstall + install, so a failed install leaves NOTHING
    running — not the previous version, which is what "the update failed"
    sounds like it means."""
    repo = _make_app_repo(tmp_path, version="1.0.0")
    cloud = FakeCloud()
    host, rt, rc = _reconciler(tmp_path, monkeypatch, cloud)

    async def run():
        await rc.install(AppSpec(app_id="widget", repo=repo, ref="main"))
        assert rt.is_loaded("widget")

        # the catalog now wants 2.0.0, and installing it fails
        cloud.put_desired("widget", version="2.0.0", repo=repo, ref="main")
        real_install = rc.install
        calls = {"n": 0}

        async def flaky_install(spec, **kw):
            calls["n"] += 1
            if spec.version == "2.0.0":
                raise RuntimeError("the new version does not come up")
            return await real_install(spec, **kw)

        monkeypatch.setattr(rc, "install", flaky_install)
        summary = await rc.reconcile()

        assert rt.is_loaded("widget"), "the app was left down after a failed upgrade"
        err = next(e for e in summary["errors"] if e["app_id"] == "widget")
        assert err["action"] == "upgrade"
        assert err.get("rolled_back_to") == "1.0.0", err

    _async(run())


# ---- boot ordering (BOOT_PRIORITY) ---------------------------------------
#
# The 2026-09-10 incident: a cold recreate left mcp-gateway — the whole
# workspace's MCP surface — unstarted 11 minutes in, and a human had to run
# `aw-workspace-cli start mcp-gateway` by hand. The install loop is serial and
# was unordered, and `LocalMirror.list` has no ORDER BY, so the gateway's
# position in a 450s+ pass was effectively random from one boot to the next.


def _desired_row(slug, repo):
    return {"app_id": slug, "version": "1.0.0", "repo": repo, "ref": "main",
            "granted_permissions": ["routes:register"], "config": {},
            "state": "installed"}


def test_reconcile_installs_the_boot_priority_app_first_then_alphabetically(
        tmp_path, monkeypatch):
    """mcp-gateway goes first; everything else falls in behind it by app_id.

    Pinned to ``AW_APPS_RECONCILE_CONCURRENCY=1`` since the 2026-09-28 pool
    landed: at N=1 the pass is byte-for-byte the old serial one, which is
    exactly the rollback-switch claim worth a test. The tail's COMPLETION order
    is deliberately no longer fixed at N>1 (a pooled install of 47 apps
    finishes in whatever order podman and GitHub answer) — what still holds
    there is BOOT_PRIORITY-before-everything, covered by
    ``test_boot_priority_app_finishes_before_any_pooled_install_starts``.
    """
    monkeypatch.setenv("AW_APPS_RECONCILE_CONCURRENCY", "1")
    _patch_reload(monkeypatch, [])
    slugs = ["zeta", "mcp-gateway", "alpha", "middle"]
    repos = {s: _make_app_repo(tmp_path, s) for s in slugs}
    # Deliberately neither alphabetical nor gateway-first — with no ORDER BY
    # upstream this permutation is exactly as legitimate an input as any other.
    desired = [_desired_row(s, repos[s])
               for s in ["zeta", "middle", "mcp-gateway", "alpha"]]
    host, rt, rc = _reconciler(tmp_path, monkeypatch, FakeCloud())

    async def run():
        result = await rc.reconcile(desired)
        assert result["errors"] == []
        assert result["installed"] == ["mcp-gateway", "alpha", "middle", "zeta"]
        # ...and the runtime really did load them in that order, not just the
        # summary list.
        assert rt.loaded_slugs() == ["mcp-gateway", "alpha", "middle", "zeta"]

    _async(run())


def test_reconcile_install_order_is_identical_across_shuffled_desired_lists(
        tmp_path, monkeypatch):
    """The bug was NONDETERMINISM, not just a missing priority: the same
    workspace with the same apps could put mcp-gateway at position 3 one boot
    and position 40 the next. Two different permutations of one desired set
    must now converge to the same install order.

    Also pinned to N=1 (see the test above): the property under test is that the
    INPUT permutation stops mattering, which lives in the shared sort — and a
    pool that finishes apps out of order would mask it rather than test it."""
    monkeypatch.setenv("AW_APPS_RECONCILE_CONCURRENCY", "1")
    _patch_reload(monkeypatch, [])
    slugs = ["delta", "mcp-gateway", "bravo", "echo", "charlie"]
    repos = {s: _make_app_repo(tmp_path, s) for s in slugs}
    first = ["echo", "mcp-gateway", "bravo", "delta", "charlie"]
    second = ["charlie", "delta", "bravo", "echo", "mcp-gateway"]

    async def install_order(root, order):
        _, rt, rc = _reconciler(root, monkeypatch, FakeCloud())
        result = await rc.reconcile([_desired_row(s, repos[s]) for s in order])
        assert result["errors"] == []
        return result["installed"]

    async def run():
        a = await install_order(tmp_path / "ws_a", first)
        b = await install_order(tmp_path / "ws_b", second)
        assert a == b == ["mcp-gateway", "bravo", "charlie", "delta", "echo"]

    _async(run())


# ---- bounded intra-pass parallelism (2026-09-28) --------------------------
#
# Frederico, via Telegram: after a restart/update it takes "like 5 minutes"
# before every app is running. The pass installs apps one at a time, and the
# 09-10 card measured 450s+ / "0 of 22 apps, 11 minutes in". The missing-install
# phase now runs through a bounded pool (AW_APPS_RECONCILE_CONCURRENCY, default
# 3); mcp-gateway still goes up alone and first, and upgrades/removals stay
# sequential.
#
# The 2026-09-17 incident is the reason the bound exists at all: ~21 duplicated
# FULL passes (each: 47 fetches + pip installs + podman starts) took the
# container to 99% memory and 88% of its PID ceiling. That was N WORKERS
# duplicating one pass — src/apps/boot_reconcile_coord.py fixed that and is
# untouched here — but it is also why nothing below is an unbounded gather.


class _SlowFetch:
    """A fetch that burns real wall-clock time in a worker thread (exactly like
    the real tarball download, which ``_install_provisioned`` runs through
    ``asyncio.to_thread``) and records how many installs were inside it at once.

    Threads, not ``asyncio.sleep``, on purpose: overlapping to_thread calls is
    the mechanism the whole change rests on, so a fake that only yields to the
    event loop would prove less than it looks like it does.
    """

    def __init__(self, delay=0.4):
        self.delay = delay
        self._lock = threading.Lock()
        self._in_flight = 0
        self.max_in_flight = 0
        self.started: list[str] = []
        # loaded_slugs() as seen the moment each fetch began — how "mcp-gateway
        # finished before anything else started" is checked below.
        self.loaded_at_start: list[tuple[str, tuple[str, ...]]] = []
        self.observe = lambda: ()

    def __call__(self, repo, ref="HEAD", *, slug, token=None, dest=None):
        with self._lock:
            self._in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self._in_flight)
            self.started.append(slug)
            self.loaded_at_start.append((slug, tuple(self.observe())))
        try:
            time.sleep(self.delay)
            return _fake_fetch(repo, ref, slug=slug, token=token, dest=dest)
        finally:
            with self._lock:
                self._in_flight -= 1


def test_reconcile_overlaps_missing_installs_up_to_the_concurrency_cap(
        tmp_path, monkeypatch):
    """The point of the change: six apps must not cost six serial installs.

    Both halves are asserted, because either one alone would pass the wrong
    implementation — overlap without a cap is the 09-17 resource profile, and a
    cap without overlap is today's serial pass with extra machinery.
    """
    monkeypatch.setenv("AW_APPS_RECONCILE_CONCURRENCY", "3")
    _patch_reload(monkeypatch, [])
    slugs = [f"app{i}" for i in range(6)]
    repos = {s: _make_app_repo(tmp_path, s) for s in slugs}
    fetch = _SlowFetch()
    host, rt, rc = _reconciler(tmp_path, monkeypatch, FakeCloud(), fetch=fetch)

    async def run():
        result = await rc.reconcile([_desired_row(s, repos[s]) for s in slugs])
        assert result["errors"] == []
        assert sorted(result["installed"]) == slugs
        assert fetch.max_in_flight == 3, "no overlap, or the cap was exceeded"
        # Self-calibrating rather than a hardcoded seconds budget: the summary
        # now carries both numbers, so the claim is "the pass was much shorter
        # than the sum of its apps", which is exactly what parallelism means.
        serial_sum = sum(result["app_durations_s"].values())
        assert result["duration_s"] < serial_sum * 0.7, (
            f"pass took {result['duration_s']}s vs {serial_sum}s of per-app work")
        assert result["concurrency"] == 3

    _async(run())


def test_concurrency_one_installs_strictly_serially(tmp_path, monkeypatch):
    """The rollback switch. ``AW_APPS_RECONCILE_CONCURRENCY=1`` must be the old
    pass, not a pool of size one — no overlap at all, and (asserted in the two
    BOOT_PRIORITY ordering tests above) the same completion order."""
    monkeypatch.setenv("AW_APPS_RECONCILE_CONCURRENCY", "1")
    _patch_reload(monkeypatch, [])
    slugs = ["one", "three", "two"]
    repos = {s: _make_app_repo(tmp_path, s) for s in slugs}
    fetch = _SlowFetch(delay=0.05)
    host, rt, rc = _reconciler(tmp_path, monkeypatch, FakeCloud(), fetch=fetch)

    async def run():
        result = await rc.reconcile([_desired_row(s, repos[s]) for s in slugs])
        assert result["errors"] == []
        assert result["installed"] == ["one", "three", "two"]
        assert fetch.max_in_flight == 1
        assert result["concurrency"] == 1

    _async(run())


def test_boot_priority_app_finishes_before_any_pooled_install_starts(
        tmp_path, monkeypatch):
    """mcp-gateway is the whole workspace's MCP surface: every agent session is
    blind until it answers, and on 2026-09-10 a human had to start it by hand 11
    minutes into a boot. The pool must not merely put it in the first batch —
    it must be up and loaded before any other app's install begins."""
    monkeypatch.setenv("AW_APPS_RECONCILE_CONCURRENCY", "3")
    _patch_reload(monkeypatch, [])
    slugs = ["mcp-gateway", "aaa", "bbb", "ccc", "ddd"]
    repos = {s: _make_app_repo(tmp_path, s) for s in slugs}
    fetch = _SlowFetch(delay=0.2)
    host, rt, rc = _reconciler(tmp_path, monkeypatch, FakeCloud(), fetch=fetch)
    fetch.observe = rt.loaded_slugs

    async def run():
        # Gateway deliberately last in the desired list — with no ORDER BY
        # upstream that is as legitimate an input as any other.
        result = await rc.reconcile(
            [_desired_row(s, repos[s]) for s in ["ddd", "bbb", "ccc", "aaa", "mcp-gateway"]])
        assert result["errors"] == []
        assert sorted(result["installed"]) == sorted(slugs)

        assert fetch.started[0] == "mcp-gateway"
        gateway_call = fetch.loaded_at_start[0]
        assert gateway_call == ("mcp-gateway", ()), (
            f"something was already loaded when the gateway started: {gateway_call}")
        for slug, loaded_then in fetch.loaded_at_start[1:]:
            assert "mcp-gateway" in loaded_then, (
                f"{slug} started installing before the gateway had finished")
        # ...and it really was alone: the pool only opened afterwards.
        assert fetch.max_in_flight == 3

    _async(run())


def test_two_pooled_apps_sharing_a_dependency_install_it_exactly_once(
        tmp_path, monkeypatch):
    """The hazard the per-app_id locks exist for. Concurrently, two apps that
    both require the same app both see ``is_loaded(dep) is False`` before either
    has registered it at runtime — so both install it, and the loser dies on
    runtime.load's "already loaded" ValueError, taking a perfectly good app
    down with it."""
    monkeypatch.setenv("AW_APPS_RECONCILE_CONCURRENCY", "3")
    _patch_reload(monkeypatch, [])
    dep_repo = _make_app_repo(tmp_path, "shared-dep")
    repos = {
        s: _make_app_repo(tmp_path, s,
                          dependencies=[{"id": "shared-dep", "repo": dep_repo}])
        for s in ("left", "right")
    }
    fetch = _SlowFetch(delay=0.2)
    host, rt, rc = _reconciler(tmp_path, monkeypatch, FakeCloud(), fetch=fetch)

    async def run():
        result = await rc.reconcile(
            [_desired_row(s, repos[s]) for s in ("left", "right")])
        assert result["errors"] == []
        assert sorted(result["installed"]) == ["left", "right"]
        assert rt.is_loaded("shared-dep")
        assert fetch.started.count("shared-dep") == 1, (
            f"the shared dependency was fetched {fetch.started.count('shared-dep')} "
            "times — the keyed lock is not deduping")

    _async(run())


def test_one_failing_app_does_not_sink_the_rest_of_the_pool(tmp_path, monkeypatch):
    """Same guarantee the serial loop gave (``test_reconcile_one_bad_app_does
    _not_block_others``), now that the installs share a gather: one app's
    exception must be recorded per-app and not cancel its siblings."""
    monkeypatch.setenv("AW_APPS_RECONCILE_CONCURRENCY", "3")
    _patch_reload(monkeypatch, [])
    good = [f"ok{i}" for i in range(4)]
    repos = {s: _make_app_repo(tmp_path, s) for s in good}
    desired = [_desired_row(s, repos[s]) for s in good]
    desired += [_desired_row(s, "file:///no/such/repo") for s in ("bad1", "bad2")]
    host, rt, rc = _reconciler(tmp_path, monkeypatch, FakeCloud(),
                              fetch=_SlowFetch(delay=0.1))

    async def run():
        result = await rc.reconcile(desired)
        assert sorted(result["installed"]) == good
        for slug in good:
            assert rt.is_loaded(slug)
        assert sorted(e["app_id"] for e in result["errors"]) == ["bad1", "bad2"]
        assert {e["action"] for e in result["errors"]} == {"install"}
        # Even the failures are timed — a boot that is slow because of retries
        # against a dead repo is a thing worth seeing in the summary.
        assert set(result["app_durations_s"]) >= {*good, "bad1", "bad2"}

    _async(run())


def test_boot_starts_the_gateway_rescan_watchdog_while_the_pass_is_still_running(
        tmp_path, monkeypatch):
    """The half an ordering test cannot prove.

    Sorting the loop only helps if something re-dials the gateway while the
    other 40-odd apps trickle up behind it. The 60s rescan watchdog is that
    something, and it used to be started only AFTER the whole 450s+ pass
    returned — so it sat idle through the entire window it exists for.

    Asserting it is registered once ``reconcile_on_boot`` has returned proves
    nothing (that was already true before the fix). The claim under test is
    that it starts MID-pass, so this holds the reconcile open and asserts the
    registration lands while it is demonstrably still in flight.
    """
    from types import SimpleNamespace

    from src.apps import routes as routes_mod
    from src.apps.runtime import _MCP_RESCAN_TASK_ID, _SYSTEM_APP_ID

    reloads = []
    _patch_reload(monkeypatch, reloads)
    monkeypatch.setattr("src.api.otel.ensure_export_state", lambda _rt: None)

    gw_repo = _make_app_repo(tmp_path, "mcp-gateway")
    host, rt, rc = _reconciler(tmp_path, monkeypatch, FakeCloud())

    async def run():
        gateway_up = asyncio.Event()
        release = asyncio.Event()

        class SlowPass:
            """Stands in for the real boot pass: brings mcp-gateway up first
            (as BOOT_PRIORITY now guarantees), then keeps running for a long
            time — the other 46 apps."""

            async def reconcile(self, *, sync_skill_mirrors=True):
                await rc.install(AppSpec(app_id="mcp-gateway", repo=gw_repo, ref="main"),
                                 write_cloud=False, sync_skill_mirrors=False)
                gateway_up.set()
                await release.wait()
                return {"installed": ["mcp-gateway"]}

        app = SimpleNamespace(state=SimpleNamespace(
            app_reconciler=SlowPass(), app_runtime=rt))

        task = asyncio.ensure_future(routes_mod.reconcile_on_boot(app))
        await asyncio.wait_for(gateway_up.wait(), timeout=10)

        registered = False
        for _ in range(1000):  # the waiter polls is_loaded on a 2s cadence
            if _MCP_RESCAN_TASK_ID in rt.watchdog.task_ids_for(_SYSTEM_APP_ID):
                registered = True
                break
            await asyncio.sleep(0.01)

        assert registered, "rescan watchdog never started during the reconcile pass"
        # Without this the test would pass just as happily against the old
        # after-the-pass behaviour.
        assert not task.done(), ("the reconcile pass had already finished — this "
                                 "test proves nothing unless it is still in flight")
        # Gated on a real /reload, not merely on is_loaded: is_loaded means the
        # container was created, and a watchdog whose first ticks fail backs off
        # to ~8 minutes (src/apps/watchdog.py), i.e. worse than doing nothing.
        assert reloads, "the watchdog started without probing that the gateway answers"

        release.set()
        await asyncio.wait_for(task, timeout=10)

    _async(run())


def test_audit_install_does_not_revert_config_saved_mid_install(tmp_path, monkeypatch):
    """Card 4305bf3b: an install with write_cloud=False (activation_audit I1
    repair / convergence) holds a spec.config snapshotted before a slow
    fetch+load. A config save landing mid-install must survive in the file,
    the local mirror and the loaded config — not be reverted to the stale spec.
    """
    from src.apps import config_store

    monkeypatch.setenv("AW_WORKSPACE_HOME", str(tmp_path / "home"))
    repo = _make_app_repo(tmp_path)
    host, rt, rc = _reconciler(tmp_path, monkeypatch, FakeCloud())
    real_load = rt.load

    async def slow_load(*a, **kw):
        loaded = await real_load(*a, **kw)
        # The operator's save (routes.save_app_config order: file, then mirror).
        config_store.save("widget", {"flag": True})
        rc.local.rows.setdefault("widget", {})["config"] = {"flag": True}
        await asyncio.sleep(0)
        return loaded

    monkeypatch.setattr(rt, "load", slow_load)

    async def run():
        await rc.install(AppSpec(app_id="widget", repo=repo, ref="main",
                                 config={"flag": False}), write_cloud=False)
        assert config_store.load("widget") == {"flag": True}
        assert rc.local.rows["widget"]["config"] == {"flag": True}
        assert rt.get("widget").config == {"flag": True}
        assert rt.get("widget").ctx.config == {"flag": True}

    _async(run())


def test_audit_install_keeps_desired_config_when_no_save_happened(tmp_path, monkeypatch):
    """Review finding 1: an upgrade-style install whose desired config differs
    from the outgoing snapshot, with NO save during the install, must keep the
    desired config (the snapshot predating the install is not a newer save)."""
    from src.apps import config_store

    monkeypatch.setenv("AW_WORKSPACE_HOME", str(tmp_path / "home"))
    repo = _make_app_repo(tmp_path)
    host, rt, rc = _reconciler(tmp_path, monkeypatch, FakeCloud())
    config_store.save("widget", {"flag": False})  # outgoing app's snapshot

    async def run():
        await rc.install(AppSpec(app_id="widget", repo=repo, ref="main",
                                 config={"flag": True}), write_cloud=False)
        assert rc.local.rows["widget"]["config"] == {"flag": True}
        assert rt.get("widget").config == {"flag": True}
        assert config_store.load("widget") == {"flag": True}

    _async(run())


def test_audit_install_does_not_revert_config_saved_during_mirror_upsert(tmp_path, monkeypatch):
    """Review finding 2: a save landing during the final mirror upsert must
    survive in the file, the mirror and the loaded config."""
    from src.apps import config_store

    monkeypatch.setenv("AW_WORKSPACE_HOME", str(tmp_path / "home"))
    repo = _make_app_repo(tmp_path)
    host, rt, rc = _reconciler(tmp_path, monkeypatch, FakeCloud())
    real_upsert = rc.local.upsert
    calls = []

    def upsert(spec, package_dir):
        real_upsert(spec, package_dir)  # writes the stale value...
        if not calls:                   # ...then the operator's save lands
            config_store.save("widget", {"flag": True})
        calls.append(dict(spec.config))

    monkeypatch.setattr(rc.local, "upsert", upsert)

    async def run():
        await rc.install(AppSpec(app_id="widget", repo=repo, ref="main",
                                 config={"flag": False}), write_cloud=False)
        assert config_store.load("widget") == {"flag": True}
        assert rc.local.rows["widget"]["config"] == {"flag": True}
        assert rt.get("widget").config == {"flag": True}

    _async(run())
