""""Always yes" for low-risk questions the owner is tired of (the owner, 2026-11-21, suggestion 5): a question can be
answered "always" (a third Telegram button, or "always" / "her zaman" / "bir daha sorma" aloud), and that kind of
step at that place is not asked again: launching that app, opening / creating in that folder, typing / clicking /
ticking / downloading on that site.

What can never be "always" (it isn't offered, and an "always" to it counts as one yes only):
- anything not in SCOPES: sending (mail, WhatsApp, a form's submit), paying and buying, deleting, moving, overwriting,
  closing / ending programs, running scripts, uploads, closing tabs, uninstalling, sleep mode;
- a question with a warning in front (web_control's tier 3: a password field, a pay / send button, an account page);
- any question asked after something untrusted was read in the request (a web page, a mail: pc_tools.untrusted()),
  so a page can never ride on an earlier "always".
The rules live in %LOCALAPPDATA%\\Umay\\always_yes.json; /onaylar on Telegram lists them, "/onaylar sil 2" or
"/onaylar sil hepsi" removes them.
"""
import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

import paths

ALWAYS_WORDS = ("always", "every time", "don't ask again", "dont ask again", "her zaman", "hep evet", "bir daha sorma",
                "artık sorma", "artik sorma", "hep yap")


def _folder(kwargs):
    path = str(kwargs.get("path") or "")
    return str(Path(path).parent).lower() if path else ""


# Opening one of these runs something: never "always" for a folder (an "always" for Downloads would run whatever is
# downloaded next).
RUNS = {".exe", ".com", ".bat", ".cmd", ".ps1", ".psm1", ".vbs", ".vbe", ".js", ".jse", ".wsf", ".wsh", ".hta", ".msi",
        ".msp", ".lnk", ".url", ".scr", ".pif", ".cpl", ".reg", ".jar", ".py", ".pyw", ".appref-ms", ".application"}


def _open_place(kwargs):
    path = str(kwargs.get("path") or "")
    if not path or Path(path).suffix.lower() in RUNS or Path(path).is_dir():
        return ""
    return _folder(kwargs)


def _app(kwargs):
    """A Start-menu app's own id (launch_application passes `app` only for those): an .exe path never qualifies, so an
    "always" for one setup.exe can't run the next setup.exe."""
    return str(kwargs.get("app") or "").lower()


def _site(kwargs):
    site = str(kwargs.get("site") or "")
    if not site and kwargs.get("url"):
        site = urlparse(str(kwargs["url"]).rstrip("…")).hostname or ""
    return site.lower().removeprefix("www.")


# confirm key -> (what it is for the owner, how its place is named)
SCOPES = {
    "confirm_launch": ("launch", _app),
    "confirm_open": ("open documents in", _open_place),
    "confirm_create_folder": ("create folders in", _folder),
    "confirm_write_file": ("create new files in", _folder),
    "confirm_web_open": ("open tabs on", _site),
    "confirm_web_click": ("click on", _site),
    "confirm_web_type": ("type (without sending) on", _site),
    "confirm_web_select": ("pick options on", _site),
    "confirm_web_check": ("tick boxes on", _site),
    "confirm_web_uncheck": ("untick boxes on", _site),
    "confirm_web_download": ("download from", _site),
}

_lock = threading.Lock()


def _path():
    return paths.voice_home().parent / "always_yes.json"


def load():
    try:
        return json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def _save(rules):
    try:
        _path().write_text(json.dumps(rules, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass


def _untrusted():
    import pc_tools
    return pc_tools.untrusted()


def scope(key, kwargs):
    """(key, place) when this question may be "always", else None."""
    if not isinstance(key, str) or key not in SCOPES or _untrusted():
        return None
    place = SCOPES[key][1](kwargs)
    return (key, place) if place else None


def offered(key, kwargs):
    """True when the question may show an "always" choice."""
    return scope(key, kwargs) is not None


def allowed(key, kwargs):
    """True when an earlier "always" covers this question (it is then not asked)."""
    found = scope(key, kwargs)
    return bool(found) and any([r["key"], r["place"]] == list(found) for r in load())


def remember(key, kwargs):
    """Keeps an "always" for this question's kind and place; False when it may not be one."""
    found = scope(key, kwargs)
    if not found:
        return False
    with _lock:
        rules = [r for r in load() if [r["key"], r["place"]] != list(found)]
        rules.append({"key": found[0], "place": found[1], "since": datetime.now().isoformat(timespec="minutes")})
        _save(rules)
    return True


def is_always(text):
    """True when a spoken answer says "always"."""
    low = (text or "").lower().replace("’", "'")
    return any(w in low for w in ALWAYS_WORDS)


def listing():
    rules = load()
    if not rules:
        return "Nothing is on 'always yes': I ask every time."
    return "Always yes (not asked any more):\n" + "\n".join(
        f"{i}. {SCOPES.get(r['key'], (r['key'],))[0]} {r['place']} (since {r['since']})" for i, r in enumerate(rules, 1))


def forget(which):
    with _lock:
        rules = load()
        text = str(which or "").strip().lower()
        if text in ("all", "hepsi", "tümü", "tumu"):
            _save([])
            return f"Removed all {len(rules)}: I ask every time again."
        if text.isdigit() and 1 <= int(text) <= len(rules):
            gone = rules.pop(int(text) - 1)
            _save(rules)
            return f"Removed: {SCOPES.get(gone['key'], (gone['key'],))[0]} {gone['place']}. I ask for it again."
    return "Which one? Give its number from /onaylar, or 'hepsi'."
