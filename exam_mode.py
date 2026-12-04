"""Exam mode (the owner's wish, 2026-12-03: exams run in WISEflow on this PC, so nothing of Umay's may run, and the
battery should last as long as it can).

"/exam", "activate exam mode", "sınav modunu aç" (quiet_modes.asked, from the text box, voice or Telegram) call
enter(): the mode is written (quiet_modes.set_exam) and a small stand-in starts as its own process (Umay.exe --exam
<pid>, or main.py --exam <pid> from source). The stand-in waits STUB_DELAY seconds (so the reply still reaches the
owner), then ends Umay and everything she started: her process tree (the HUD, voice workers, the keyboard lights,
the big model), every flm.exe (the NPU servers outlive Umay) and Umay's llama-server.exe, and unloads Ollama's models
(the Ollama server itself is not Umay's and stays). The Team window (team_window.py, a Claude Code session the owner
may be working in) and what runs under it are left alone. Then it saves the power settings and turns on the most
saving ones (save_power): Windows' power mode "best power efficiency" (PowerSetActiveOverlayScheme) and Energy Saver on
battery at any charge (ESBATTTHRESHOLD 100 on DC).

The stand-in only holds Ctrl+F1 (RegisterHotKey, a blocking GetMessage loop: no CPU while it waits). Ctrl+F1 opens a
small box; "/exam" (or "sınav modunu kapat", anything quiet_modes reads as exam off or toggle) restores the power
settings, clears the mode and starts Umay again through explorer.exe (a clean environment, see docs/pitfalls.md:
_PYI_* and .env values must not be inherited). Anything else typed only says how to leave. A Umay started while the
mode is on (the PC restarted during an exam) hands over to the stand-in at once (main.main).

Only light imports here (the stand-in is Umay.exe without the rest of Umay): quiet_modes, psutil, tkinter, ctypes.
"""
import ctypes
import json
import os
import subprocess
import sys
import time
import urllib.request
import uuid
from ctypes import wintypes
from pathlib import Path

import quiet_modes

STUB_DELAY = 8          # seconds the stand-in waits before ending Umay (the reply to "/exam" goes out first)
OLLAMA = "http://127.0.0.1:11434"
POWER_SAVER = "961cc777-2547-4f9d-8174-7d86181b8a7a"   # power mode overlay: best power efficiency
ENERGY_SAVER = ("de830923-a562-41af-a086-e3a2c6bad2da", "e69653ca-cf7f-4f05-aa73-cb833fa90ad4")  # SUB_ENERGYSAVER, ESBATTTHRESHOLD
KILL_NAMES = ("flm.exe", "llama-server.exe", "umaylights.exe")
KEEP_MARKS = ("team_window",)   # command lines left alone, with what runs under them
MUTEX = "Local\\UmayExamStandIn"
HOTKEY_ID = 0x5E1
MOD_CONTROL, MOD_NOREPEAT, VK_F1, WM_HOTKEY = 0x0002, 0x4000, 0x70, 0x0312
NO_WINDOW = 0x08000000


def _log(text):
    try:
        path = quiet_modes.home() / "exam_mode.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}\n")
    except OSError:
        pass


# --- Umay's side ------------------------------------------------------------------------------------------------

def stub_command(pid, delay=STUB_DELAY):
    """The stand-in's command line: this same Umay.exe when frozen, else main.py with this Python."""
    if getattr(sys, "frozen", False):
        return [sys.executable, "--exam", str(delay), str(pid)]
    main = Path(__file__).resolve().parent / "main.py"
    return [sys.executable, "-X", "utf8", str(main), "--exam", str(delay), str(pid)]


def _child_env():
    return {k: v for k, v in os.environ.items() if not k.upper().startswith("_PYI_")}


def start_stub(delay=STUB_DELAY):
    """Starts the stand-in for this process; True when it started."""
    try:
        subprocess.Popen(stub_command(os.getpid(), delay), env=_child_env(), close_fds=True,
                         creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)
        return True
    except OSError as e:
        _log(f"stand-in failed to start: {e!r}")
        return False


def enter(language="en"):
    """'/exam' while Umay runs: the mode on and the stand-in started. The reply's text."""
    quiet_modes.set_exam(True)
    if not start_stub():
        quiet_modes.set_exam(False)
        return ("Sınav modunu açamadım: kapanış yardımcısı başlamadı." if language == "tr"
                else "I couldn't start exam mode: its stand-in didn't start.")
    _log("exam mode on")
    if language == "tr":
        return (f"Sınav modu: {STUB_DELAY} saniye içinde her şeyimi kapatıyorum ve pili tasarrufa alıyorum. "
                "Geri açmak için Ctrl+F1'e bas, /exam yaz. Başarılar!")
    return (f"Exam mode: I'm closing everything of mine in {STUB_DELAY} seconds and saving the battery. "
            "To bring me back, press Ctrl+F1 and type /exam. Good luck!")


# --- power ------------------------------------------------------------------------------------------------------

class _GUID(ctypes.Structure):
    _fields_ = [("d1", ctypes.c_ulong), ("d2", ctypes.c_ushort), ("d3", ctypes.c_ushort), ("d4", ctypes.c_ubyte * 8)]


def _guid(text):
    return _GUID.from_buffer_copy(uuid.UUID(text).bytes_le)


def power_mode():
    """Windows' power mode overlay (the Settings slider) as a GUID string, or None."""
    g = _GUID()
    try:
        if ctypes.windll.powrprof.PowerGetEffectiveOverlayScheme(ctypes.byref(g)) == 0:
            return str(uuid.UUID(bytes_le=bytes(g)))
    except (AttributeError, OSError):
        pass
    return None


def set_power_mode(text):
    try:
        return ctypes.windll.powrprof.PowerSetActiveOverlayScheme(ctypes.byref(_guid(text))) == 0
    except (AttributeError, OSError, ValueError):
        return False


def _powercfg(*args):
    return subprocess.run(["powercfg", *args], capture_output=True, text=True, creationflags=NO_WINDOW, timeout=20)


def saver_threshold(output=None):
    """Energy Saver's battery threshold (DC) in %, or None. output: powercfg's text (tests)."""
    if output is None:
        try:
            output = _powercfg("/qh", "SCHEME_CURRENT", *ENERGY_SAVER).stdout
        except (OSError, subprocess.SubprocessError):
            return None
    for line in output.splitlines():
        if "Current DC Power Setting Index" in line:
            try:
                return int(line.rsplit(":", 1)[1].strip(), 16)
            except ValueError:
                return None
    return None


def set_saver_threshold(percent):
    try:
        _powercfg("/setdcvalueindex", "SCHEME_CURRENT", *ENERGY_SAVER, str(int(percent)))
        _powercfg("/setactive", "SCHEME_CURRENT")
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def _power_file():
    return quiet_modes.home() / "exam_power.json"


def save_power():
    """Keeps the owner's settings (once: a second call during the same exam keeps the first ones), then turns on
    the most saving ones."""
    path = _power_file()
    if not path.exists():
        saved = {"mode": power_mode(), "threshold": saver_threshold()}
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(saved), encoding="utf-8")
        except OSError:
            pass
    set_power_mode(POWER_SAVER)
    set_saver_threshold(100)
    _log(f"power saving on (mode {power_mode()}, energy saver below {saver_threshold()}%)")


def restore_power():
    """Puts back what save_power kept; nothing when it kept nothing."""
    path = _power_file()
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if saved.get("mode"):
        set_power_mode(saved["mode"])
    if saved.get("threshold") is not None:
        set_saver_threshold(saved["threshold"])
    try:
        path.unlink()
    except OSError:
        pass
    _log(f"power restored ({saved})")


# --- ending Umay -------------------------------------------------------------------------------------------------

def to_end(procs, umay_pid, own_pids):
    """Which pids to end. procs: {pid: (parent pid, name, exe, command line)}. Umay's tree (minus own_pids and any
    process whose command line has a KEEP_MARKS word, with its own tree), plus every KILL_NAMES process anywhere
    (llama-server.exe only outside Ollama's folder: Ollama's runners go through its API)."""
    children = {}
    for pid, (parent, *_rest) in procs.items():
        children.setdefault(parent, []).append(pid)
    kept = set(own_pids)
    for pid, (_parent, _name, _exe, cmd) in procs.items():
        if any(mark in (cmd or "") for mark in KEEP_MARKS):
            stack = [pid]
            while stack:
                p = stack.pop()
                kept.add(p)
                stack.extend(children.get(p, []))
    out = set()
    stack = [umay_pid] if umay_pid in procs else []
    while stack:
        p = stack.pop()
        if p in kept:
            continue
        out.add(p)
        stack.extend(children.get(p, []))
    for pid, (_parent, name, exe, _cmd) in procs.items():
        name = (name or "").lower()
        if pid in kept or name not in KILL_NAMES:
            continue
        if name == "llama-server.exe" and "\\ollama\\" in (exe or "").lower():
            continue
        out.add(pid)
    return out


def _processes():
    import psutil
    procs = {}
    for p in psutil.process_iter(["ppid", "name", "exe", "cmdline"]):
        info = p.info
        procs[p.pid] = (info.get("ppid"), info.get("name") or "", info.get("exe") or "", " ".join(info.get("cmdline") or []))
    return procs


def _unload_ollama():
    try:
        with urllib.request.urlopen(f"{OLLAMA}/api/ps", timeout=5) as r:
            models = [m.get("name") for m in json.load(r).get("models", [])]
        for name in models:
            body = json.dumps({"model": name, "keep_alive": 0}).encode()
            urllib.request.urlopen(urllib.request.Request(f"{OLLAMA}/api/generate", data=body,
                                                          headers={"Content-Type": "application/json"}), timeout=20).read()
        _log(f"Ollama unloaded: {models}")
    except Exception as e:  # Ollama not running: nothing to unload
        _log(f"Ollama: {e!r}")


def end_umay(umay_pid):
    import psutil
    own = os.getpid()
    own_pids = {own}
    parent = psutil.Process(own).parent()   # Umay.exe --exam is two processes (PyInstaller's bootloader and Python):
    if parent is not None and parent.pid != umay_pid:  # keep the stand-in's own bootloader, never Umay
        own_pids.add(parent.pid)
    procs = _processes()
    pids = to_end(procs, umay_pid, own_pids)
    _log(f"ending {sorted((pid, procs[pid][1]) for pid in pids)}")
    for pid in pids:
        try:
            psutil.Process(pid).kill()
        except psutil.Error:
            pass
    _unload_ollama()


# --- the stand-in -----------------------------------------------------------------------------------------------

def leaving(text):
    """True when the box's text ends exam mode."""
    asked = quiet_modes.asked(text or "")
    return bool(asked) and asked[0] == "exam" and asked[1] is not True


def start_umay():
    """Umay again: Umay.exe through explorer.exe (a clean environment), or main.py from source."""
    if getattr(sys, "frozen", False):
        subprocess.Popen(["explorer.exe", sys.executable])
    else:
        main = Path(__file__).resolve().parent / "main.py"
        subprocess.Popen([sys.executable, "-X", "utf8", str(main)], env=_child_env(), cwd=str(main.parent),
                         creationflags=subprocess.DETACHED_PROCESS)


def _box():
    """The small box Ctrl+F1 opens. True when the owner typed a way out."""
    import tkinter as tk
    result = {"leave": False}
    root = tk.Tk()
    root.title("Umay")
    root.attributes("-topmost", True)
    root.configure(bg="#1a1416")
    root.resizable(False, False)
    tk.Label(root, text="Sınav modu: Umay kapalı. Açmak için /exam yaz.\nExam mode: Umay is off. Type /exam to bring her back.",
             bg="#1a1416", fg="#fff0f1", justify="left", padx=12, pady=8).pack()
    entry = tk.Entry(root, width=36, bg="#2a2023", fg="#fff0f1", insertbackground="#fff0f1", relief="flat")
    entry.pack(padx=12, pady=(0, 12))

    def submit(_event=None):
        if leaving(entry.get()):
            result["leave"] = True
            root.destroy()
        else:
            entry.delete(0, "end")

    entry.bind("<Return>", submit)
    root.bind("<Escape>", lambda _e: root.destroy())
    root.update_idletasks()
    x = (root.winfo_screenwidth() - root.winfo_width()) // 2
    root.geometry(f"+{x}+{root.winfo_screenheight() // 3}")
    root.after(50, lambda: (root.focus_force(), entry.focus_set()))
    root.mainloop()
    return result["leave"]


def stub_main(args):
    """main.py --exam <delay> <pid>: end Umay, save power, then wait for Ctrl+F1 + /exam."""
    kernel = ctypes.windll.kernel32
    kernel.CreateMutexW(None, False, MUTEX)
    if kernel.GetLastError() == 183:  # ERROR_ALREADY_EXISTS: a stand-in already waits
        return 0
    try:
        delay, pid = int(args[0]), int(args[1])
    except (IndexError, ValueError):
        delay, pid = 0, 0
    time.sleep(max(0, delay))
    try:
        end_umay(pid)
    except Exception as e:
        _log(f"ending Umay failed: {e!r}")
    save_power()
    user = ctypes.windll.user32
    if not user.RegisterHotKey(None, HOTKEY_ID, MOD_CONTROL | MOD_NOREPEAT, VK_F1):
        _log("Ctrl+F1 is taken; waiting until it is free")
        while not user.RegisterHotKey(None, HOTKEY_ID, MOD_CONTROL | MOD_NOREPEAT, VK_F1):
            time.sleep(2)
    _log("waiting for Ctrl+F1")
    msg = wintypes.MSG()
    while user.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        if msg.message == WM_HOTKEY and msg.wParam == HOTKEY_ID:
            try:
                leave = _box()
            except Exception as e:
                _log(f"box failed: {e!r}")
                continue
            if leave:
                break
    user.UnregisterHotKey(None, HOTKEY_ID)
    restore_power()
    quiet_modes.set_exam(False)
    _log("exam mode off; starting Umay")
    start_umay()
    return 0
