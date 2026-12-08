"""Window chrome contributions: the generic "Open in new window" titlebar action.

Core owns the decision. ``stamp_window`` adds a core-owned ``open_in_new_window``
field to every window entry served by ``GET /api/apps/-/contributions``:

* ``{"path": "/api/apps/<owner>/..."}`` - enabled and eligible, show the button
* ``False``                            - the app opted out (all its windows)
* absent                               - no standalone page, no button

The UI only obeys the stamp (and re-checks origin + prefix). Opt-out is the
app-level manifest flag ``contributes.window_chrome.open_in_new_window: false``
(default true).
"""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit

STAMP_KEY = "open_in_new_window"
_BAD_CHARS = re.compile(r"[\\\s\x00-\x1f\x7f]")
_BAD_ENCODED = re.compile(r"%(2e|2f|5c)", re.IGNORECASE)


def validate_window_chrome(contributes: dict[str, Any]) -> None:
    """Raise ``ValueError`` on a malformed ``contributes.window_chrome``."""
    chrome = contributes.get("window_chrome")
    if chrome is None:
        return
    if not isinstance(chrome, dict):
        raise ValueError("contributes.window_chrome must be an object")
    flag = chrome.get(STAMP_KEY)
    # A string "false" is truthy and would fail open, so require a real bool.
    if flag is not None and not isinstance(flag, bool):
        raise ValueError(
            "contributes.window_chrome.open_in_new_window must be a boolean")


def open_in_new_window_enabled(contributes: dict[str, Any]) -> bool:
    chrome = contributes.get("window_chrome")
    if not isinstance(chrome, dict):
        return True
    return chrome.get(STAMP_KEY, True) is not False


def safe_app_path(slug: str, src: Any) -> str | None:
    """``src`` if it is a same-origin path under ``/api/apps/<slug>/``, else None."""
    if not isinstance(src, str):
        return None
    prefix = f"/api/apps/{slug}/"
    if not src.startswith(prefix) or _BAD_CHARS.search(src):
        return None
    parts = urlsplit(src)
    if parts.scheme or parts.netloc or _BAD_ENCODED.search(parts.path):
        return None
    segments = parts.path[len(prefix):].split("/")
    # An empty trailing segment (``/api/apps/x/``) is fine; an empty middle one is not.
    for i, seg in enumerate(segments):
        if seg in (".", "..") or (seg == "" and i != len(segments) - 1):
            return None
    return src


def _widgets(spec: Any) -> list[Any] | None:
    """Every widget in a resolved spec, or None if the shape is unrecognised."""
    if not isinstance(spec, dict) or not isinstance(spec.get("regions"), list):
        return None
    out: list[Any] = []

    def walk(widgets: Any) -> bool:
        if not isinstance(widgets, list):
            return False
        for w in widgets:
            out.append(w)
            if isinstance(w, dict) and w.get("widgets") is not None:
                if not walk(w["widgets"]):
                    return False
        return True

    for region in spec["regions"]:
        if not isinstance(region, dict) or not walk(region.get("widgets") or []):
            return None
    return out


def standalone_page_path(slug: str, body: Any) -> str | None:
    """The app page a window consists of, or None if it has no standalone page.

    Eligible: a ``declarative`` window whose resolved spec holds exactly one
    widget in total, an ``iframe`` whose ``src`` is under ``/api/apps/<slug>/``.
    """
    if not isinstance(body, dict) or body.get("type") != "declarative":
        return None
    widgets = _widgets(body.get("spec_data"))
    if not widgets or len(widgets) != 1:
        return None
    w = widgets[0]
    if not isinstance(w, dict) or w.get("type") != "iframe":
        return None
    return safe_app_path(slug, w.get("src"))


def stamp_window(slug: str, contributes: dict[str, Any], entry: dict[str, Any]) -> dict[str, Any]:
    """Return ``entry`` with the core-owned stamp (any manifest-supplied one dropped)."""
    entry = {k: v for k, v in entry.items() if k != STAMP_KEY}
    if not open_in_new_window_enabled(contributes):
        return {**entry, STAMP_KEY: False}
    path = standalone_page_path(slug, entry.get("body"))
    if path is None:
        return entry
    return {**entry, STAMP_KEY: {"path": path}}
