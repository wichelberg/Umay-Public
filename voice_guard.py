"""Keeps Umay's voice models ready without getting in a game's way. The PC's health comes first.

Every check_seconds() (1 s through NVML since 2026-11-22, CHECK_SECONDS with nvidia-smi, BATTERY_CHECK_SECONDS on battery)
it reads the NVIDIA GPU and picks a mode (the always-on Inkling 2 Mini: stopped the moment a game starts, back a few
seconds after it ends, UMAY_GUARD_CALM_SECONDS / UMAY_GUARD_FIRST_CALM_SECONDS):
- game: something else keeps the GPU busy (>= UMAY_TTS_GPU_BUSY %, default 40, twice in a row),
  the GPU is at UMAY_HEALTH_GPU_TEMP (default 87 °C) or hotter, or its memory is 97% full (memory_full()).
  While our own models work (loading, answering, 5 s after) the load counts as ours, unless the VRAM
  beyond our models (OTHERS_GAME_MB) shows a big program too. Models load off the guard's thread, so
  readings go on while they load. Whisper, Chatterbox and the voice pack stop at once, even half
  loaded, and nothing local runs (the owner types
  during games): replies stay as text, and a voice note that still comes in goes to OpenRouter.
  The local model (local_llm.py) goes second, only if the VRAM is still over UMAY_GAME_VRAM_LIMIT_MB
  (default 7000) without the voice models: a loaded but idle model costs a game nothing but VRAM (see
  below), so a light game keeps it and replies stay quick; a heavier one gets all the VRAM. It is
  looked at on every reading of the game (a new level takes more), and a reply that loads it again
  during a game is let finish first. When the NPU serves a chat model and the local model only talks
  (UMAY_NPU_CHAT with UMAY_TOOL_CHOICE=npu), replies come from the NPU during a game (ai_assistant._on_npu)
  and the local model is unloaded at once: the game gets all the VRAM.
- ready: the GPU has been calm for a while (30 s after Umay starts, 2 minutes after a game),
  is cool, has room for the models, and the PC is on mains power. Whisper, the TTS (Piper on the
  CPU, or Chatterbox) and the local model are loaded ahead and kept loaded, so a reply starts fast;
  the voice pack loads when 🎤 is pressed (on the GPU only with UMAY_RVC_DEVICE=gpu or without the
  local model: RVC_GPU_MB). Only in this mode does wake.py listen for "Hey Umay" (it is
  told through `listeners`, and closes the microphone at the first busy reading). After
  UMAY_LOCAL_IDLE_MINUTES (5) without a reply (local_llm.dormant) it rests: nothing is loaded ahead, the
  local model is unloaded (_rest) and the next reply loads it; wake.py still listens.
- idle: on battery, or UMAY_VOICE_PRELOAD=off. Nothing is loaded ahead; models load when
  needed and unload after their idle time (a loaded model keeps a laptop's NVIDIA GPU awake).

Measured on the RTX 5070 Laptop: loaded but idle models changed neither power (11.3 W vs 11.4 W),
temperature nor clocks; what they cost is ~5 GB of VRAM, which a game may need (it then stutters).
Mode changes are written to voice_home/voice_guard.log.
"""
import ctypes
import os
import re
import shutil
import subprocess
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime

import psutil

import coding_server
import hud
import llama_server
import local_llm
import npu
import paths
import team_state
import voice

CHECK_SECONDS = 5            # on mains power, read by nvidia-smi (a process each time): a game is noticed in ~10 s
FAST_CHECK_SECONDS = 1        # read through NVML (the driver's own library, in this process: ~1 ms): the owner, 2026-11-22
BATTERY_CHECK_SECONDS = 30    # nvidia-smi wakes a sleeping laptop GPU: rarely on battery
BUSY_HITS = 2                 # readings in a row (at CHECK_SECONDS; busy_hits() keeps it a time when the gap is shorter)
BUSY_SECONDS = 5              # others' load this long in a row is a game (UMAY_GAME_BUSY_SECONDS) at a short gap
FIRST_CALM_SECONDS = 30       # after Umay starts (UMAY_GUARD_FIRST_CALM_SECONDS)
CALM_SECONDS = 2 * 60         # after a game (UMAY_GUARD_CALM_SECONDS). The always-on Inkling: a few seconds, so the
#                               model is back right after the game; a game still holding VRAM keeps it out by "fits"
# Share of VRAM: step aside (UMAY_GUARD_MEMORY_FULL). 0.95 until 2026-11-23; then 0.97 (7.9 of 8.15 GB, the owner's "a bit
# higher, with a safe margin"): the desktop apps were pinned to the AMD GPU (Windows' per-app GPU preference), so only
# dwm (~150 MB, a monitor is on the RTX) and small things share the card with Inkling, and Inkling's -ub 384 takes 7.27 GB.
MEMORY_FULL = 0.97
MEMORY_ROOM = 0.90            # load only if the models fit under this share
# The big model alone (llama backend: nothing else is loaded ahead beside it, Whisper on the NPU, Piper on the CPU) may
# fill up to this share (UMAY_GUARD_BIG_ROOM): Inkling 2 Mini as the owner runs it is 6.8-7.0 GB of the 8 GB card, which
# never fits under 90% with the desktop. Still under MEMORY_FULL, so loading it is never a "game" by itself. 0.94 until
# 2026-11-23, moved up with MEMORY_FULL.
BIG_MODEL_ROOM = 0.96
COOL_MARGIN = 5               # °C below the temperature limit to load again
# What each loaded model takes (measured: Whisper 1.22 GB, Chatterbox 2.73 GB with T3 in bf16, the local
# qwen3.5:4b 3.7 GB at 4096 tokens: "llm" leaves room for its larger window). Piper runs on the CPU.
NEED_MB = {"stt": 1300, "tts": 2900, "llm": 4000}
# The voice pack on the GPU (measured: up to ~2 GB). Not loaded ahead, so only ~4 GB stay loaded while
# the owner isn't talking; with all three the 8 GB card is ~81% full (measured 6.58 GB; 93.7% before
# Chatterbox's T3 went to bf16). It loads when 🎤 is pressed (~3 s, while the owner talks) and unloads
# after UMAY_RVC_IDLE_MINUTES (default 3). If the VRAM gets full while it is on the GPU, it moves to
# the CPU before anything else (_make_room).
RVC_GPU_MB = 2100
# VRAM used by others (all of it minus our models) that means a big program: the desktop, browser and
# overlays take 0.5-1.2 GB here (measured in voice_guard.log), a game 3 GB and more.
OTHERS_GAME_MB = 2500
# One other program's share of the NVIDIA card's 3D engine (Windows' per-process "GPU Engine" counters) that makes the
# load not ours even while a model of ours works (UMAY_GAME_3D_BUSY). 2026-12-04: ONCE_HUMAN started while the big model
# answered memory requests back to back; the model kept its 6.8 GB, the game got only 810 MB (so OTHERS_GAME_MB never saw
# it, the card at 96% stayed under MEMORY_FULL) and its 94% load was taken as ours for ~5 minutes. Measured: the desktop's
# dwm ~4%, the game 34-97% (34 in a menu: the line keeps a margin under it). Browsers are pinned to the AMD GPU, so they
# don't show on the card. Our models use the CUDA / compute engines, not 3D.
OTHERS_3D_BUSY = 20
# In a game, the VRAM above which the local model is unloaded too, after the voice models (the owner's
# rule, 2026-11-02: Whisper first; if it is still tight, the local model as well).
GAME_VRAM_LIMIT_MB = 7000


@dataclass
class Reading:
    util: float      # %
    mem_used: float  # MiB
    mem_total: float
    temp: float      # °C


def _setting(name, default):
    try:
        return float(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


def first_calm_seconds():
    return _setting("UMAY_GUARD_FIRST_CALM_SECONDS", FIRST_CALM_SECONDS)


def memory_full():
    """The share of VRAM that means "step aside" (UMAY_GUARD_MEMORY_FULL, else MEMORY_FULL); at most 0.99."""
    return min(0.99, _setting("UMAY_GUARD_MEMORY_FULL", MEMORY_FULL))


def big_model_room():
    """The share the big model may fill when loaded ahead (UMAY_GUARD_BIG_ROOM, else BIG_MODEL_ROOM): always below
    memory_full(), so loading it is never a game by itself."""
    return min(_setting("UMAY_GUARD_BIG_ROOM", BIG_MODEL_ROOM), memory_full() - 0.01)


def calm_seconds():
    return _setting("UMAY_GUARD_CALM_SECONDS", CALM_SECONDS)


@dataclass
class State:
    mode: str = "idle"
    hits: int = 0
    calm_since: float = None
    calm_needed: float = None

    def __post_init__(self):
        if self.calm_needed is None:
            self.calm_needed = first_calm_seconds()


def check_seconds(fast=None):
    """The gap between two readings on mains power: UMAY_GAME_CHECK_SECONDS, else FAST_CHECK_SECONDS when NVML reads
    the card (cheap), else CHECK_SECONDS (nvidia-smi is a process each time)."""
    fast = _nvml.ready() if fast is None else fast
    return max(0.5, _setting("UMAY_GAME_CHECK_SECONDS", FAST_CHECK_SECONDS if fast else CHECK_SECONDS))


def busy_hits(gap=None):
    """Busy readings in a row that make a game: BUSY_HITS at the old 5 s gap (10 s), and at a shorter gap as many as
    UMAY_GAME_BUSY_SECONDS (5) take, so a second's spike of a browser is no game."""
    gap = check_seconds() if gap is None else gap
    if gap >= CHECK_SECONDS:
        return BUSY_HITS
    return max(BUSY_HITS, int(-(-_setting("UMAY_GAME_BUSY_SECONDS", BUSY_SECONDS) // gap)))


def need_mb(tts_on_gpu=True, llm_local=False, llm_mb=0, stt=True):
    """VRAM the models loaded ahead take together. llm_mb: what the local model takes if it is loaded already:
    that, not NEED_MB's guess (2026-11-03 qwen3.5:4b took 3481 MB of the 4000 guessed, and those 519 MB kept
    the voice from ever loading with Blender open). stt=False: Whisper on the NPU hears (npu.asr_ready), so the
    GPU's worker isn't loaded ahead and needs no room.""" 
    llm = (llm_mb or NEED_MB["llm"]) if llm_local else 0
    return (NEED_MB["stt"] if stt else 0) + (NEED_MB["tts"] if tts_on_gpu else 0) + llm


def llm_must_go(reading, voice_mb, limit=None):
    """In a game: the VRAM without the voice models being stopped (voice_mb) is still over the limit, so
    the local model goes too. No reading: it goes (nothing to judge by, the game comes first)."""
    limit = _setting("UMAY_GAME_VRAM_LIMIT_MB", GAME_VRAM_LIMIT_MB) if limit is None else limit
    return reading is None or reading.mem_used - voice_mb > limit


def step(state, reading, now, plugged, ours_busy, ours_mb, preload=True, need=None, hits_needed=BUSY_HITS,
         room_share=MEMORY_ROOM, others_3d=0.0):
    """The mode for this reading (pure: no GPU, no workers). ours_busy: a model is working right now,
    so the GPU load is partly ours; ours_mb: VRAM our loaded models take; need: VRAM the models loaded
    ahead take together (default: Whisper and Chatterbox); hits_needed: busy readings in a row for a game;
    room_share: the share of the card the models loaded ahead may fill (BIG_MODEL_ROOM for the big model);
    others_3d: the busiest other program's share of the card's 3D engine (%, _Engines)."""
    if reading is None:  # no nvidia-smi: nothing to judge by
        return state.mode
    busy_limit = _setting("UMAY_TTS_GPU_BUSY", 40)
    temp_limit = _setting("UMAY_HEALTH_GPU_TEMP", 87)
    # While a model of ours works the load is taken as ours, unless the VRAM beyond our models shows
    # another big program (a game starting while ours load), or another program draws on the card's 3D
    # engine (a game our model leaves no VRAM to): then it counts all the same.
    ours_only = (ours_busy and reading.mem_used - ours_mb < OTHERS_GAME_MB
                 and others_3d < _setting("UMAY_GAME_3D_BUSY", OTHERS_3D_BUSY))
    others_busy = busy_limit > 0 and not ours_only and reading.util >= busy_limit
    state.hits = state.hits + 1 if others_busy else 0
    if state.hits >= hits_needed or reading.temp >= temp_limit or reading.mem_used >= memory_full() * reading.mem_total:
        if state.mode != "game":
            state.calm_needed = calm_seconds()
        state.mode, state.calm_since = "game", None
        return state.mode

    room = room_share * reading.mem_total - (reading.mem_used - ours_mb)
    need = need_mb() if need is None else need
    # Nothing left to load (what is wanted ahead is loaded already) needs no room: the 35B alone is 6.8 GB of the 8 GB card,
    # so with the desktop's ~0.8 GB it never fits under MEMORY_ROOM, and after a restart with the server still up the mode
    # stayed "idle" for good: the wake microphone never opened and the rest (only in "ready") never freed the card
    # (2026-11-17, "Hey Umay" dead after two restarts)
    fits = need <= ours_mb or room >= need
    calm = not others_busy and reading.temp < temp_limit - COOL_MARGIN and fits
    if not calm:
        state.calm_since = None
    else:
        state.calm_since = state.calm_since if state.calm_since is not None else now
        if now - state.calm_since >= state.calm_needed:
            state.mode = "ready" if plugged and preload else "idle"
    if state.mode == "ready" and not (plugged and preload):
        state.mode = "idle"
    return state.mode


# --- the running guard ----------------------------------------------------------------------

_state = State()
_started = {"on": False}
# Called with (mode, suspect) after every reading; suspect: one busy reading already, a game may be
# starting (wake.py closes the microphone then, without waiting for the second one).
listeners = []
# Called with (i18n key, format fields) when game mode starts or ends (game_notice); main.py shows it beside the orb.
notices = []


def game_notice(before, mode, reading):
    """The owner's line for a game-mode change (2026-12-01: the everyday model sits at 92-95% of the card, so a false
    "game" from a full card must be visible), else None. Pure. Why it started: the card's memory at the line, its heat,
    or another program's load."""
    if (before == "game") == (mode == "game"):
        return None
    if mode != "game":
        return "game_off", {}
    if reading is None:
        return "game_on_busy", {"util": "?"}
    if reading.mem_used >= memory_full() * reading.mem_total:
        return "game_on_vram", {"pct": round(100 * reading.mem_used / reading.mem_total)}
    if reading.temp >= _setting("UMAY_HEALTH_GPU_TEMP", 87):
        return "game_on_temp", {"temp": round(reading.temp)}
    return "game_on_busy", {"util": round(reading.util)}


class _Nvml:
    """The first NVIDIA card through NVML (nvml.dll, which the driver puts in System32), in this process: a reading costs
    ~1 ms, where nvidia-smi starts a process (~50-100 ms of CPU). That makes a reading every second cheap (the owner,
    2026-11-22: the always-on model goes the moment a game starts and comes back the moment it ends). Any failure:
    None, and _read_gpu falls back to nvidia-smi.

    A reading that fails drops the handle, and NVML opens again REOPEN_SECONDS later. After a driver reset (TDR,
    2026-11-25 23:47, in Once Human) the old handle pointed at nothing: every reading was an access violation, once a
    second, until Umay restarted, and the guard no longer saw a game start. A card that never opened is not tried
    again (no NVIDIA card, no driver)."""

    REOPEN_SECONDS = 30

    def __init__(self):
        self._dll, self._handle, self._tried, self._lost_at = None, None, False, None
        self._lock = threading.Lock()

    def _open(self):
        if self._handle is not None:
            return True
        if self._tried and (self._lost_at is None or time.monotonic() - self._lost_at < self.REOPEN_SECONDS):
            return False
        if self._lost_at is not None:
            self._lost_at = time.monotonic()   # a failed reopen waits another REOPEN_SECONDS, not one second
        self._tried = True
        try:
            import ctypes
            dll = ctypes.WinDLL("nvml.dll")
            if dll.nvmlInit_v2() != 0:
                return False
            handle = ctypes.c_void_p()
            if dll.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(handle)) != 0:
                return False
            self._dll, self._handle, self._lost_at = dll, handle, None
            return True
        except (OSError, AttributeError):
            return False

    def _drop(self):
        try:
            self._dll.nvmlShutdown()
        except (OSError, AttributeError):
            pass
        self._handle, self._lost_at = None, time.monotonic()

    def ready(self):
        with self._lock:
            return self._open()

    def read(self):
        import ctypes

        class Utilization(ctypes.Structure):
            _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]

        class Memory2(ctypes.Structure):   # nvmlMemory_v2_t: what nvidia-smi shows ("used" without the driver's reserve)
            _fields_ = [("version", ctypes.c_uint), ("total", ctypes.c_ulonglong), ("reserved", ctypes.c_ulonglong),
                        ("free", ctypes.c_ulonglong), ("used", ctypes.c_ulonglong)]

        with self._lock:
            if not self._open():
                return None
            util, mem, temp = Utilization(), Memory2(), ctypes.c_uint()
            # v1's "used" counts ~260 MB the driver reserves (measured 2026-11-22: 480 MB against nvidia-smi's 220), which
            # moved the 95% line; v2 matches nvidia-smi
            mem.version = ctypes.sizeof(Memory2) | (2 << 24)
            try:
                failed = (self._dll.nvmlDeviceGetUtilizationRates(self._handle, ctypes.byref(util))
                          or self._dll.nvmlDeviceGetMemoryInfo_v2(self._handle, ctypes.byref(mem))
                          or self._dll.nvmlDeviceGetTemperature(self._handle, 0, ctypes.byref(temp)))  # 0: the GPU's sensor
            except OSError:   # the access violation after a driver reset
                failed = True
            if failed:
                self._drop()
                return None
            return Reading(float(util.gpu), mem.used / 2 ** 20, mem.total / 2 ** 20, float(temp.value))


_nvml = _Nvml()


class _CounterValue(ctypes.Structure):     # PDH_FMT_COUNTERVALUE as a double
    _fields_ = [("CStatus", wintypes.DWORD), ("doubleValue", ctypes.c_double)]


class _CounterItem(ctypes.Structure):      # PDH_FMT_COUNTERVALUE_ITEM_W
    _fields_ = [("szName", ctypes.c_wchar_p), ("FmtValue", _CounterValue)]


class _Engines:
    """Each program's load on the NVIDIA card's engines, from Windows' "\\GPU Engine(*)\\Utilization Percentage" counters
    through PDH (in this process, ~2 ms a reading, measured 2026-12-04 with 645 engine instances). NVML's per-process
    numbers aren't there on a WDDM laptop. The card is the adapter (LUID) that has a CUDA engine: only NVIDIA's has one
    (the AMD iGPU drives the desktop). A rate needs two readings, so read it on every guard reading. Any failure: 0.0."""
    NAME = re.compile(r"pid_(\d+)_luid_(0x[0-9a-fA-F]+_0x[0-9a-fA-F]+)_phys_\d+_eng_\d+_engtype_(\w+)")
    PDH_MORE_DATA = 0x800007D2
    PDH_FMT_DOUBLE = 0x200

    def __init__(self):
        self._pdh = self._query = self._counter = None
        self._tried = False

    def _open(self):
        self._tried = True
        try:
            pdh = ctypes.WinDLL("pdh")
            query, counter = ctypes.c_void_p(), ctypes.c_void_p()
            if pdh.PdhOpenQueryW(None, 0, ctypes.byref(query)) == 0 and pdh.PdhAddEnglishCounterW(
                    query, "\\GPU Engine(*)\\Utilization Percentage", 0, ctypes.byref(counter)) == 0:
                self._pdh, self._query, self._counter = pdh, query, counter
        except (OSError, AttributeError):
            pass

    def _items(self):
        """[(pid, luid, engine type, %)] of the last two collections; [] the first time."""
        pdh = self._pdh
        if pdh.PdhCollectQueryData(self._query) != 0:
            return []
        size, count = wintypes.DWORD(0), wintypes.DWORD(0)
        rc = pdh.PdhGetFormattedCounterArrayW(self._counter, self.PDH_FMT_DOUBLE, ctypes.byref(size),
                                              ctypes.byref(count), None)
        if rc & 0xFFFFFFFF != self.PDH_MORE_DATA or not size.value:
            return []
        buf = ctypes.create_string_buffer(size.value)
        if pdh.PdhGetFormattedCounterArrayW(self._counter, self.PDH_FMT_DOUBLE, ctypes.byref(size),
                                            ctypes.byref(count), buf) != 0:
            return []
        items, out = ctypes.cast(buf, ctypes.POINTER(_CounterItem)), []
        for i in range(count.value):
            m = self.NAME.match(items[i].szName or "")
            if m and items[i].FmtValue.CStatus == 0:
                out.append((int(m.group(1)), m.group(2).lower(), m.group(3).lower(), items[i].FmtValue.doubleValue))
        return out

    def others_3d(self):
        """The busiest 3D engine share (%) of one program other than Umay's own processes on the NVIDIA card."""
        if not self._tried:
            self._open()
        if self._pdh is None:
            return 0.0
        try:
            items = self._items()
            cards = {luid for _, luid, engine, _ in items if engine == "cuda"}
            if not cards:   # no CUDA engine seen (no model of ours up): not needed, the load isn't ours then
                return 0.0
            per_pid = {}
            for pid, luid, engine, value in items:
                if engine == "3d" and luid in cards:
                    per_pid[pid] = per_pid.get(pid, 0.0) + value
            busy = {pid: value for pid, value in per_pid.items() if value >= 5}
            if busy:   # Umay's own process tree only looked up when someone draws on the card (it walks every process)
                ours = _own_pids()
                busy = {pid: value for pid, value in busy.items() if pid not in ours}
            return min(100.0, max(busy.values(), default=0.0))
        except (OSError, ValueError):
            return 0.0


OWN_PIDS_SECONDS = 30
_own = {"pids": set(), "at": None}


def _own_pids():
    """Umay's own processes: this one, its parent (the frozen exe's launcher) and their children (HUD, workers). Looked up
    again every OWN_PIDS_SECONDS: during a game it is asked every second and it walks every process."""
    now = time.monotonic()
    if _own["at"] is not None and now - _own["at"] < OWN_PIDS_SECONDS:
        return _own["pids"]
    try:
        me = psutil.Process()
        parent = me.parent()
        root = parent if parent and parent.name().lower() == me.name().lower() else me
        pids = {root.pid, *(c.pid for c in root.children(recursive=True))}
    except psutil.Error:
        pids = {os.getpid()}
    _own.update(pids=pids, at=now)
    return pids


_engines = _Engines()


def _read_gpu():
    if _nvml.ready():
        reading = _nvml.read()
        if reading is not None:
            return reading
    exe = shutil.which("nvidia-smi")
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "--query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu",
                              "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=10,
                             creationflags=subprocess.CREATE_NO_WINDOW).stdout
        util, used, total, temp = (float(v) for v in out.splitlines()[0].split(","))
        return Reading(util, used, total, temp)
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None


def _plugged():
    battery = psutil.sensors_battery()
    return battery is None or bool(battery.power_plugged)


def _rvc_on_gpu():
    return voice.voice_pack.loaded() and voice.voice_pack.device == "gpu"


def _make_room(reading):
    """VRAM full while the voice pack is on the GPU: it goes to the CPU first (frees ~2 GB at once,
    and it is the cheapest to bring back). Returns the reading to judge by."""
    if reading is None or reading.mem_used < memory_full() * reading.mem_total or not _rvc_on_gpu():
        return reading
    voice.voice_pack.off_the_gpu()
    _log(f"VRAM full: voice pack moved to the CPU for {voice.VoicePack.CPU_MINUTES} min ({reading})")
    return _read_gpu() or reading


def _voice_mb():
    """VRAM the voice models take: Whisper, Chatterbox and the voice pack on the GPU."""
    tts_mb = NEED_MB["tts"] if voice.local_tts.loaded() and voice.local_tts.on_gpu() else 0
    return (NEED_MB["stt"] if voice.local_stt.loaded() else 0) + tts_mb + (RVC_GPU_MB if _rvc_on_gpu() else 0)


def _ours_mb(llm_mb):
    return _voice_mb() + llm_mb


def _ours_busy():
    """The GPU's load is Umay's own right now. Team mode (2026-12-01): a team worker's request to the big model counts
    too (team_state.busy: its in-flight marker), else the guard called it a game and stopped the model."""
    return (voice.workers_busy() or (local_llm.on() and local_llm.busy()) or (local_llm.llama() and llama_server.busy())
            or (team_state.on() and team_state.busy()))


def _llm_mb():
    """VRAM the local model takes now: while the big model's server starts, what it is filling is ours already (its
    expected size), else the always-on Inkling's 7 GB coming up looked like another program's (OTHERS_GAME_MB)."""
    if not local_llm.on():
        return 0
    if local_llm.llama() and llama_server.starting():
        return llama_server.expected_vram_mb()
    return local_llm.vram_mb()


LLM_RETRY_SECONDS = 60  # after a failed load (Ollama not running): not every reading
_llm_loading = {"on": False, "retry_at": 0.0}


def _load_llm():
    """Loads the local model ahead (off the guard's thread; one load at a time)."""
    if _llm_loading["on"] or time.monotonic() < _llm_loading["retry_at"]:
        return
    _llm_loading["on"] = True

    def load():
        try:
            local_llm.load()
        except Exception:
            _llm_loading["retry_at"] = time.monotonic() + LLM_RETRY_SECONDS
            raise
        finally:
            _llm_loading["on"] = False
    _in_background(load)


def _log(text):
    try:
        with open(paths.voice_home() / "voice_guard.log", "a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {text}\n")
    except OSError:
        pass


def apply(mode, reading=None):
    """Puts the workers in line with `mode` (`reading`: the GPU reading it came from)."""
    voice.gaming["on"] = mode == "game"
    hud.game(mode == "game")   # the vitals panel says "GAME MODE"
    llama_server.hold["on"] = mode == "game"   # nothing may start the big model again mid-game (llama_server.ensure)
    team_state.set_game(mode == "game" and team_state.on())   # the team's workers stop with "a game took the GPU"
    if mode == "game" and coding_server.on_gpu():   # the coding model's server leaves the card, even mid-task: the game first
        coding_server.stop(force=True)               # (coding mode goes on from RAM alone: coding_server.ensure, -ngl 0)
        _log(f"game: the coding model's server is stopped on the card ({reading})")
    asleep = mode == "ready" and local_llm.on() and local_llm.dormant()
    keep = mode == "ready" and not asleep
    voice.local_tts.keep_loaded = keep
    voice.local_stt.keep_loaded = keep and not npu.asr_ready()  # only a stand-in while the NPU hears
    _memory_model_away(mode, mode != "game" and local_llm.dormant())  # on battery (idle) too: resting is resting
    if mode == "game":  # the voice models at once, even one still loading: the game comes first
        voice_mb = _voice_mb()
        voice.local_tts.stop(at_once=True)
        voice.local_stt.stop(at_once=True)
        voice.voice_pack.stop(at_once=True)
        if local_llm.llama():   # the big model goes whatever the VRAM says: it holds 11-19 GB of RAM too
            if llama_server.running() and not local_llm.busy():
                llm_mb = local_llm.vram_mb()
                local_llm.unload()
                _log(f"game: the big local model is stopped ({llm_mb:.0f} MB of VRAM and its RAM back, {reading}); "
                     f"replies move to the NPU")
            return
        llm_mb = local_llm.vram_mb() if local_llm.on() else 0
        moved = local_llm.picks() and npu.chat_ready()  # her replies come from the NPU's chat model in a game
        if llm_mb and not local_llm.busy() and (moved or llm_must_go(reading, voice_mb)):
            local_llm.unload()
            _log(f"game: {'replies move to the NPU' if moved else 'VRAM still over the limit without the voice models'}"
                 f": local model unloaded ({llm_mb:.0f} MB, {reading})")
    elif voice.voice_pack.stale():  # on the CPU after a full VRAM: it restarts on the GPU when needed
        voice.voice_pack.stop()
    elif asleep:
        _rest()
    elif mode == "ready" and coding_server.on_gpu():
        pass    # the card is the coding model's (6.7 GB): nothing is loaded ahead beside it; a reply stops an idle one
    elif mode == "ready":
        for worker, on in ((voice.local_stt, voice.stt_on() and not npu.asr_ready()),
                           (voice.local_tts, voice.tts_on())):
            if on and not worker.loaded() and not worker.busy():
                _in_background(worker.start)
        if local_llm.on() and not local_llm.busy() and not local_llm.vram_mb():
            _load_llm()


def _memory_model_away(mode, resting):
    """The memory's own model (local_llm.memory_model) has the GPU only while she rests: the owner back (a reply
    since) or a game, and it goes, once its request is done, so the talker or the game gets the VRAM."""
    memory = local_llm.memory_model()
    if not memory or resting or local_llm.busy():
        return
    memory_mb = local_llm.vram_mb(memory)
    if memory_mb:
        local_llm.unload(memory)
        _log(f"{'game' if mode == 'game' else 'the owner is back'}: memory model unloaded ({memory_mb:.0f} MB)")


def _rest():
    """Nobody was answered for local_llm.idle_minutes(): nothing is loaded ahead (the voice workers unload after
    their own idle time) and the local model goes now (~6 GB of VRAM and RAM). "Hey Umay" still works: the NPU
    hears it. The next reply loads the model again; memory work that loads it lets it go again afterwards."""
    llm_mb = local_llm.vram_mb()
    if (llm_mb or (local_llm.llama() and llama_server.running())) and not local_llm.busy():
        local_llm.unload()
        _log(f"no reply for {local_llm.idle_minutes():g} min: local model unloaded ({llm_mb:.0f} MB)")


def _in_background(load):
    """Loads a model off the guard's thread: a cold load takes up to minutes (2026-10-20, a game
    starting meanwhile: 2 min 20 s), and the guard must keep reading the GPU every few seconds."""
    def run():
        try:
            load()
        except Exception as e:  # stopped for a game, or broken: the next "ready" reading tries again
            _log(f"loading failed: {type(e).__name__}: {e}")
    threading.Thread(target=run, daemon=True).start()


_waiting = {"said": False}


def _say_waiting(mode, reading, ours, need):
    """Once a wait: the voice can't load for want of VRAM (other programs use it), in voice_guard.log."""
    room = MEMORY_ROOM * reading.mem_total - (reading.mem_used - ours) if reading is not None else None
    short = mode == "idle" and room is not None and room < need
    if short and not _waiting["said"]:
        _log(f"waiting for VRAM: {room:.0f} MB room for the {need:.0f} MB the voice and the local model need "
             f"({reading})")
    _waiting["said"] = short


def _loop():
    preload = os.environ.get("UMAY_VOICE_PRELOAD", "").strip().lower() != "off"
    while True:
        plugged = True
        try:
            before = _state.mode
            reading = _make_room(_read_gpu())
            plugged = _plugged()
            llm_mb = _llm_mb() + coding_server.vram_mb()   # the coding model is ours
            memory = local_llm.memory_model()
            ours = _ours_mb(llm_mb) + (local_llm.vram_mb(memory) if memory else 0)  # the memory's model is ours too
            # the big model not up: the room it needs is what it takes (7.2 GB for Inkling), not Ollama's 4 GB guess
            room_for = llm_mb or (llama_server.expected_vram_mb() if local_llm.llama() else 0)
            need = need_mb(voice.local_tts.on_gpu(), local_llm.on(), room_for, stt=not npu.asr_ready())
            share = big_model_room() if local_llm.llama() else MEMORY_ROOM
            others_3d = _engines.others_3d()   # every reading: a rate needs the one before
            mode = step(_state, reading, time.monotonic(), plugged, _ours_busy(), ours, preload, need, busy_hits(), share,
                        others_3d)
            if mode != before:
                _log(f"{before} -> {mode} ({reading}, another program's 3D load {others_3d:.0f}%)")
                notice = game_notice(before, mode, reading)
                for show in notices if notice else ():
                    show(*notice)
            _say_waiting(mode, reading, ours, need)
            apply(mode, reading)
            for listener in listeners:
                listener(mode, _state.hits > 0)
        except Exception as e:  # never let the guard die: the voice would stay as it is
            _log(f"error: {type(e).__name__}: {e}")
        time.sleep(check_seconds() if plugged else BATTERY_CHECK_SECONDS)


def start():
    """Starts guarding in the background (main.py). Does nothing twice."""
    if _started["on"]:
        return
    _started["on"] = True
    threading.Thread(target=_loop, daemon=True).start()
