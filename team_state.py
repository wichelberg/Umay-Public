"""Team mode's shared state (2026-12-01, step 3): what Umay (team_mode, voice_guard, ai_assistant, local_llm) and the
team's workers (team_core, other processes) tell each other through files in the team's home. No imports of Umay's
modules, so anything may import it.

- on(): team mode is on in this Umay (team_mode sets it while the team window lives). Replies of a picking mode then
  come from the NPU (ai_assistant._on_npu, as in a game) and the big model never rests (local_llm.dormant).
- In-flight markers: a worker's request to the model holds a file in inflight/ (request()). While one is fresh and its
  process lives, busy() is true and voice_guard counts the GPU's load as Umay's own: an unmarked worker request made
  it call the load a game and stop the big model (2026-12-01, docs/pitfalls.md). A crashed worker's file stops
  counting after INFLIGHT_SECONDS or when its process is gone, so the game rule can't stay off for good.
- The game marker: voice_guard writes it when a game starts while team mode is on (set_game), so a worker whose
  request broke can say "a game took the GPU" (the owner's choice: the game wins, the team stops).
- window.json: the team window's process, so a restarted Umay (a deploy) goes back into team mode while it lives.
"""
import json
import os
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

INFLIGHT_SECONDS = 600      # a request older than this is not counted (a worker's request times out at 600 s)
_state = {"on": False, "game": None}


def home():
    custom = os.environ.get("UMAY_TEAM_HOME", "").strip()
    return Path(custom) if custom else Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "UmayTeam"


def on():
    return _state["on"]


def set_on(value):
    _state["on"] = bool(value)
    if not value:
        set_game(False)


def alive(pid):
    """True while process `pid` runs."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)    # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(handle)
        return bool(ok) and code.value == 259      # STILL_ACTIVE
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


# --- in-flight markers ---------------------------------------------------------------------------------------

def inflight_dir():
    return home() / "inflight"


@contextmanager
def request():
    """Around one worker request to the model (team_core.make_post)."""
    folder = inflight_dir()
    path = folder / f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        path.write_text(str(time.time()), encoding="utf-8")
    except OSError:
        path = None
    try:
        yield
    finally:
        if path is not None:
            try:
                path.unlink()
            except OSError:
                pass


def busy(now=None):
    """A worker's request is in flight: a fresh marker whose process lives (one listing a second, voice_guard)."""
    now = time.time() if now is None else now
    try:
        entries = list(os.scandir(inflight_dir()))
    except OSError:
        return False
    for entry in entries:
        try:
            if now - entry.stat().st_mtime > INFLIGHT_SECONDS:
                continue
        except OSError:
            continue
        if alive(entry.name.split("-")[0]):
            return True
    return False


# --- the game marker -----------------------------------------------------------------------------------------

def game_file():
    return home() / "game"


def set_game(value):
    """Written only when it changes (voice_guard calls it on every reading)."""
    value = bool(value)
    if _state["game"] == value:
        return
    _state["game"] = value
    try:
        if value:
            game_file().parent.mkdir(parents=True, exist_ok=True)
            game_file().write_text(str(time.time()), encoding="utf-8")
        else:
            game_file().unlink(missing_ok=True)
    except OSError:
        pass


def game_on():
    return game_file().is_file()


# --- the window's process ------------------------------------------------------------------------------------

def window_file():
    return home() / "window.json"


def save_window(pid, folder):
    try:
        window_file().parent.mkdir(parents=True, exist_ok=True)
        window_file().write_text(json.dumps({"pid": int(pid), "folder": str(folder), "started": time.time()}),
                                 encoding="utf-8")
    except OSError:
        pass


def window():
    """{"pid", "folder", ...} of the team window while its process lives, else None."""
    try:
        data = json.loads(window_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if alive(data.get("pid")) else None


def forget_window():
    try:
        window_file().unlink(missing_ok=True)
    except OSError:
        pass
