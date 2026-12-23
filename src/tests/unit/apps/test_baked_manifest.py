"""image/baked.json — the manifest of what the IMAGE pre-provisions.

Covers what can be checked without the apps installed: that every profile
cites declared apps, that every referenced apt repo exists, and that every
non-apt installer is one bake.sh knows how to run. An error in any of these
would only show up in the image build — multi-arch, ~30min — and the build
is too far from the error to be a good place to discover it.

WHAT THIS FILE DOES **NOT** COVER, and the failure mode that stays open: if
the image installs something the app installer's guard does not recognise
(different name, different version from the one the script pins), the guard
fails, the installer runs at runtime anyway, and the bake becomes SILENT dead
weight — nobody notices, boot just stays slow. Closing this requires
comparing the manifest with the apps' real scripts, which are not in the
workspace repo (they come from a release). See the design in
docs/knowledge_base.
"""
from __future__ import annotations

import json
import pathlib

import pytest

MANIFEST = pathlib.Path(__file__).resolve().parents[4] / "image" / "baked.json"

#: The non-apt installers that image/bake.sh implements. Keep in sync with
#: the `case "$i" in` there — a name here that bake.sh does not know fails
#: the build with "unknown installer".
KNOWN_INSTALLERS = {"awscli-v2"}


@pytest.fixture(scope="module")
def manifest() -> dict:
    return json.loads(MANIFEST.read_text(encoding="utf-8"))


def test_manifest_exists_where_the_dockerfile_copies_it():
    assert MANIFEST.is_file(), f"{MANIFEST} does not exist — the Dockerfile does COPY image/"


def test_every_profile_cites_declared_apps(manifest):
    for profile, apps in manifest["profiles"].items():
        unknown = [a for a in apps if a not in manifest["apps"]]
        assert not unknown, f"profile {profile!r} cites apps with no entry in 'apps': {unknown}"


def test_there_is_a_default_profile(manifest):
    """O Dockerfile tem ARG AW_IMAGE_PROFILE=default — sem essa chave, um
    build sem build-arg falha."""
    assert "default" in manifest["profiles"]


def test_every_apt_repo_referenced_is_declared(manifest):
    for app, spec in manifest["apps"].items():
        repo = spec.get("apt_repo")
        if repo is not None:
            assert repo in manifest["apt_repos"], (
                f"app {app!r} references apt repo {repo!r}, which is not in 'apt_repos'"
            )


def test_every_apt_repo_has_the_fields_bake_sh_reads(manifest):
    for name, repo in manifest["apt_repos"].items():
        for field in ("key_url", "keyring", "list", "repo", "key_is_armored"):
            assert field in repo, f"apt repo {name!r} is missing field {field!r}"
        assert isinstance(repo["key_is_armored"], bool), (
            f"apt repo {name!r}: key_is_armored decides between `gpg --dearmor` and "
            "writing the key directly; getting it wrong only shows up as "
            "NO_PUBKEY on the next apt-get update"
        )


def test_every_installer_is_one_bake_sh_implements(manifest):
    for app, spec in manifest["apps"].items():
        inst = spec.get("installer")
        if inst is not None:
            assert inst in KNOWN_INSTALLERS, (
                f"app {app!r} asks for installer {inst!r}, which image/bake.sh does not "
                f"implement (known: {sorted(KNOWN_INSTALLERS)})"
            )


def test_every_app_declares_something_to_install(manifest):
    """An entry with neither `apt` nor `installer` is noise: it does nothing and
    falsely suggests that app is covered by the image."""
    for app, spec in manifest["apps"].items():
        assert spec.get("apt") or spec.get("installer"), (
            f"app {app!r} declares neither 'apt' nor 'installer'"
        )


def test_every_app_says_why_it_is_worth_baking(manifest):
    """The list has to resist turning into a pile. Each entry costs image
    size, so each one must carry the measured cost that justifies it being
    there — that is how awscli and gcloud became an explicit decision and
    not a default."""
    for app, spec in manifest["apps"].items():
        why = spec.get("why", "")
        assert why.strip(), f"app {app!r} has no 'why' — what measured cost justifies baking this?"


def test_nothing_host_mounted_is_declared_bakeable(manifest):
    """The rule that defines the file: the image only reaches the container
    layer. Any path under /opt/aw-workspace is a host bind mount —
    apps/ is excluded from syncWorkspaceSource, .aw-workspace/ is runtime
    state — so declaring something from there here would be wasted work on
    the first recreate."""
    blob = json.dumps({k: v for k, v in manifest["apps"].items()})
    for forbidden in ("/opt/aw-workspace/apps", ".aw-workspace/", "npm install -g"):
        assert forbidden not in blob, (
            f"manifest declares {forbidden!r}, which lives on the host mount (or goes "
            "to it) and cannot be baked into the image"
        )
