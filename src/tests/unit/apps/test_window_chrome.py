"""Core-owned ``open_in_new_window`` stamp on contributions windows.

Run: aw-workspace-cli test src/tests/unit/apps/test_window_chrome.py
"""
from __future__ import annotations

import copy

import pytest

from src.apps.manifest import validate_manifest
from src.apps.runtime import AppRuntime
from src.apps.window_chrome import safe_app_path, stamp_window


def _iframe(src):
    return {"regions": [{"id": "r", "widgets": [{"type": "iframe", "src": src}]}]}


def _win(spec, wid="notes.main", **extra):
    return {"app": "notes", "id": wid, "title": "N",
            "body": {"type": "declarative", "spec_data": spec}, **extra}


def _stamp(entry, contributes=None):
    return stamp_window("notes", contributes or {}, entry)


def test_single_iframe_is_eligible():
    out = _stamp(_win(_iframe("/api/apps/notes/panel?x=1")))
    assert out["open_in_new_window"] == {"path": "/api/apps/notes/panel?x=1"}


def test_root_path_is_eligible():
    assert _stamp(_win(_iframe("/api/apps/notes/")))["open_in_new_window"]


def test_mixed_window_has_no_stamp():
    spec = {"regions": [{"widgets": [
        {"type": "markdown", "text": "hi"},
        {"type": "iframe", "src": "/api/apps/notes/panel"}]}]}
    assert "open_in_new_window" not in _stamp(_win(spec))


def test_nested_extra_widget_has_no_stamp():
    spec = {"regions": [{"widgets": [{"type": "collapsible", "widgets": [
        {"type": "iframe", "src": "/api/apps/notes/panel"}]}]}]}
    assert "open_in_new_window" not in _stamp(_win(spec))


@pytest.mark.parametrize("src", [
    "/api/apps/other/panel", "/api/apps/notes", "/api/apps/notesx/p",
    "https://evil.example/api/apps/notes/p", "//evil.example/api/apps/notes/p",
    "/api/apps/notes/../other/p", "/api/apps/notes/./p", "/api/apps/notes//p",
    "/api/apps/notes/%2e%2e/p", "/api/apps/notes/a%2Fb", "/api/apps/notes/a%5cb",
    "/api/apps/notes/a\\b", "/api/apps/notes/a b", "/api/apps/notes/a\nb",
    "https://signoz.example/ui", "${config.web_ui_url}", "", None, 5,
])
def test_unsafe_or_foreign_src_has_no_stamp(src):
    assert "open_in_new_window" not in _stamp(_win(_iframe(src)))


def test_component_and_non_iframe_windows_have_no_stamp():
    comp = {"app": "notes", "id": "notes.c", "body": {"type": "component"}}
    assert "open_in_new_window" not in _stamp(comp)
    form = _win({"regions": [{"widgets": [{"type": "form"}]}]})
    assert "open_in_new_window" not in _stamp(form)


def test_unrecognised_spec_shape_has_no_stamp():
    for spec in (None, [], {"regions": "x"}, {"regions": [{"widgets": "x"}]}):
        assert "open_in_new_window" not in _stamp(_win(spec))


def test_opt_out_stamps_false_on_every_window_even_ineligible():
    contributes = {"window_chrome": {"open_in_new_window": False}}
    for entry in (_win(_iframe("/api/apps/notes/p")),
                  {"app": "notes", "id": "notes.m", "body": {"type": "managed_app"}}):
        assert _stamp(entry, contributes)["open_in_new_window"] is False


def test_manifest_supplied_stamp_is_discarded():
    forged = _win({"regions": []}, open_in_new_window={"path": "/api/apps/notes/x"})
    assert "open_in_new_window" not in _stamp(forged)
    forged2 = _win(_iframe("/api/apps/notes/p"), open_in_new_window={"path": "/evil"})
    assert _stamp(forged2)["open_in_new_window"] == {"path": "/api/apps/notes/p"}


def test_safe_app_path_rejects_other_app():
    assert safe_app_path("notes", "/api/apps/other/p") is None


class _App:
    def __init__(self, raw, pkg):
        self.manifest = validate_manifest(raw)
        self.package_dir = pkg
        self.config = {}
        self.granted_permissions = []
        self.signed = False


def test_contributions_stamps_through_the_runtime(tmp_path):
    import json
    (tmp_path / "windows").mkdir()
    (tmp_path / "windows" / "main.json").write_text(json.dumps(_iframe("/api/apps/notes/panel")))
    raw = {
        "manifest_version": 1, "id": "notes", "name": "Notes", "version": "0.1.0",
        "tier": "inprocess", "runtime": {"entrypoint": "notes.plugin:Plugin"},
        "permissions": [],
        "contributes": {"windows": [{
            "id": "notes.main", "title": "Notes",
            "body": {"type": "declarative", "spec": "windows/main.json"},
            "open_in_new_window": {"path": "/evil"}}]},
        "config_schema": {"type": "object"},
    }
    for optout, expected in ((False, False), (None, {"path": "/api/apps/notes/panel"})):
        r = copy.deepcopy(raw)
        if optout is False:
            r["contributes"]["window_chrome"] = {"open_in_new_window": False}
        rt = AppRuntime.__new__(AppRuntime)
        rt._apps = {"notes": _App(r, str(tmp_path))}
        wins = AppRuntime.contributions(rt)["windows"]
        assert wins[0]["open_in_new_window"] == expected
