"""Team mode, Umay's side (2026-12-01, step 3 of the owner's design): Ctrl+F10 or "ekip modunu aç" / "turn on team
mode" opens the team window (team_window.py: Claude orchestrates, Umay's big model works as Scout and Coders), and
while it lives Umay lends the team her big model.

- On: team_state.on() (her picking-mode replies come from the NPU, as in a game: ai_assistant._on_npu; the big model
  never rests: local_llm.dormant; voice_guard counts the workers' marked requests as her own load). The big model's
  address goes to the window (--url), with --umay so Claude knows the server is lent to it, and the server is switched
  to team mode's model ahead, off this thread (llama_server.team_model: the faster official Bonsai MTP, the owner's
  choice 2026-12-01; a request of her own in flight delays it, it is tried again each second for SWITCH_SECONDS).
  Plans, research and deep answers still use the big model (then the team's) and wait behind the team's requests.
- Off: when the window's process ends (its X); the server goes back to her normal model right away (her talker is
  always on). The hotkey never closes it (an accidental press would end the owner's
  Claude session mid-task): pressed again it only says the window is open.
- A game: the game wins (the owner's choice): the window is not opened during one; one that starts later stops the
  big model as always and the workers report "a game took the GPU" (team_state's game marker, team_core).
- A Umay restart (a deploy) does not end the window: it is not tied to her process. At start resume() finds it
  (team_state.window_file) and goes back into team mode while it lives.
- The window is not inside Umay.exe (QtWebEngine, pywinpty and the claude CLI are developer tools): it runs with the
  system's Python from her source folder (UMAY_TEAM_DIR, else this module's folder when run from source, else
  Documents\\Projects\\Umay; UMAY_TEAM_PYTHON, else python on PATH), with an environment cleaned of PyInstaller's
  leftovers and UMAY_*. A missing piece is said in a sentence, never silently skipped.
- The folder: VS Code's open folder when team mode may work there (team_core.closed_list), else the last one used.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import coding_workspace as cw
import team_state

ASK_EN = re.compile(r"\b(?:activate|start|open|enable|turn on|launch)\s+(?:the\s+)?team\s+(?:mode|window)\b", re.I)
ASK_TR = re.compile(r"\bekip\s+(?:mod\w*|pencere\w*)\s*(?:u\s*|i\s*)?(?:aç|ac|başlat|baslat|aktif|etkinle)", re.I)
WATCH_SECONDS = 2
SWITCH_SECONDS = 120
_s = {"proc": None, "watching": False}
_lock = threading.Lock()


def asked(text):
    """"ekip modunu aç" / "turn on team mode" (the spoken hint at the end of a voice message is not part of it)."""
    import voice
    text = (text or "").split(voice.SPOKEN_HINT.strip()[:20])[0]
    return bool(ASK_EN.search(text) or ASK_TR.search(text))


def source_dir():
    custom = os.environ.get("UMAY_TEAM_DIR", "").strip()
    if custom:
        return Path(custom)
    if not getattr(sys, "frozen", False):
        return Path(__file__).resolve().parent
    return Path.home() / "Documents" / "Projects" / "Umay"


def python_exe():
    custom = os.environ.get("UMAY_TEAM_PYTHON", "").strip()
    if custom:
        return custom
    found = shutil.which("python")
    if found and "_MEI" not in found:
        return found
    return ""


def clean_env(base):
    """The window's environment: without PyInstaller's leftovers (_PYI_*, TCL/TK_LIBRARY, PATH entries in her _MEI
    folder: Qt would load her bundled DLLs) and without UMAY_* (the window gives Claude what it needs itself)."""
    env = {k: v for k, v in base.items() if not k.upper().startswith(("_PYI_", "UMAY_"))
           and k.upper() not in ("TCL_LIBRARY", "TK_LIBRARY")}
    for key in [k for k in env if k.upper() == "PATH"]:
        env[key] = os.pathsep.join(p for p in env[key].split(os.pathsep) if "_MEI" not in p)
    team_home = os.environ.get("UMAY_TEAM_HOME", "").strip()
    if team_home:
        env["UMAY_TEAM_HOME"] = team_home
    return env


def _last_file():
    return team_state.home() / "last_folder.json"


def _allowed(folder):
    import team_core
    return folder is not None and Path(folder).is_dir() and not cw.why_closed(folder, team_core.closed_list())


def default_folder():
    """VS Code's open folder when the team may work there, else the last one used; (folder or None, sentence)."""
    import coding_mode
    code = coding_mode.vscode_folder()
    if _allowed(code):
        return code, ""
    try:
        last = Path(json.loads(_last_file().read_text(encoding="utf-8"))["folder"])
    except (OSError, ValueError, KeyError):
        last = None
    if _allowed(last):
        return last, ""
    if code is not None:
        return None, f"VS Code has {code.name} open, which is closed to the team. Open a project folder in VS Code first."
    return None, "Open the project in VS Code first: the team works in VS Code's folder."


def command(folder, url):
    return [python_exe(), "-X", "utf8", str(source_dir() / "team_window.py"), "--folder", str(folder),
            "--url", url, "--umay"]


def _model_url():
    """The big model's chat address ("" when Umay has none): the team's server while team mode is on."""
    import llama_server
    import local_llm
    if not local_llm.llama():
        return ""
    return llama_server.chat_url()


def _switch():
    """Makes the big model the one wanted now (team mode's while it is on, else her normal one; llama_server.ensure),
    waiting out a request of her own in flight. Nothing in a game (it starts the right one after)."""
    import llama_server
    import local_llm
    if not local_llm.llama():
        return
    deadline = time.monotonic() + SWITCH_SECONDS
    while time.monotonic() < deadline:
        if llama_server.hold["on"]:
            return
        try:
            if llama_server.ensure():
                print(f"Team mode: the big model is {llama_server.running_model() or '?'}")
                return
        except Exception as e:
            print(f"Team mode: the big model did not start: {type(e).__name__}: {e}")
            return
        time.sleep(1)
    print("Team mode: the big model was busy the whole time, it switches on its next request")


def _switch_later():
    threading.Thread(target=_switch, daemon=True).start()


def _say(text):
    try:
        import hud
        hud.say(text, seconds=10)
    except Exception:
        pass
    print(f"Team mode: {text}")


def open_window(via="other"):
    """Opens the team window and turns team mode on; the sentence for the owner."""
    import voice
    if voice.gaming["on"]:
        return "A game is running: team mode stays off until it ends (the game comes first)."
    if team_state.window() is not None:
        return "The team window is already open (close it with its X to end team mode)."
    if not (source_dir() / "team_window.py").is_file():
        return f"The team window's code was not found in {source_dir()} (UMAY_TEAM_DIR)."
    if not python_exe():
        return "No Python was found for the team window (python on PATH, or UMAY_TEAM_PYTHON)."
    folder, problem = default_folder()
    if folder is None:
        return problem
    url = _model_url()
    if not url:
        return "Team mode needs the big local model (UMAY_LOCAL_BACKEND=llamacpp), and it is not set up."
    try:
        proc = subprocess.Popen(command(folder, url), cwd=str(source_dir()), env=clean_env(dict(os.environ)),
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except OSError as e:
        return f"The team window could not start: {e}"
    team_state.save_window(proc.pid, folder)
    try:
        _last_file().write_text(json.dumps({"folder": str(folder)}), encoding="utf-8")
    except OSError:
        pass
    _start(proc.pid, proc)
    return f"Team mode is on: the team window opened in {Path(folder).name}. My replies come from the NPU until you close it."


def hotkey():
    """Ctrl+F10: opens the window; pressed while it is open it only says so (it never closes Claude's session)."""
    _say(open_window("hotkey"))


def _start(pid, proc=None):
    with _lock:
        _s["proc"] = proc
        team_state.set_on(True)
        if _s["watching"]:
            return
        _s["watching"] = True
    _switch_later()
    threading.Thread(target=_watch, args=(pid,), daemon=True).start()


def _watch(pid):
    """Team mode lasts as long as the window's process."""
    try:
        while team_state.alive(pid):
            time.sleep(WATCH_SECONDS)
    finally:
        with _lock:
            _s["watching"], _s["proc"] = False, None
            team_state.forget_window()
            team_state.set_on(False)
        _switch_later()
        _say("Team mode off: my replies are back on the big model.")


def resume():
    """At Umay's start: a team window from before a restart still open -> team mode on again."""
    data = team_state.window()
    if data is None:
        team_state.forget_window()
        return False
    _start(data["pid"])
    print(f"Team mode: the team window is still open ({data.get('folder')}), team mode is on again")
    return True
