"""Transfers that finish (the owner, 2026-11-21: "watch the file transfer in RustDesk and tell me when it ends"):
a RustDesk transfer, a browser download, an Explorer copy, or any file / folder still growing. What finished goes
to watch_alerts.report (aloud at the PC; away, a WhatsApp call for what the owner asked about, night included).

RustDesk (always on, UMAY_RUSTDESK_WATCH=off stops it): a thread reads RustDesk's own log
(%APPDATA%\\RustDesk\\log\\rustdesk_rCURRENT.log) every POLL_SECONDS. It writes, per job,
  "New job 1, read C:\\...\\folder to remote /home/.../folder, 2 files"
and per file "id: 1, file_num: 0, digest message is sent ... file_size: 1737469952", but NOTHING when a job ends
(checked on the jobs of 2026-11-20 and 2026-11-21). So the end is measured: an upload's bytes are read from the disk
by rustdesk.exe as they are sent (measured 2026-11-21: ~1.2 MB/s of read bytes for the whole transfer, in step with
it), so a job seen starting is done once the process read its size since then and the reading stopped for
QUIET_SECONDS (two jobs at once: neither is done while the other still reads). A job that started before Umay did
has no starting count: done when the reading stopped for STALL_SECONDS ("looks finished"). A download (".. to local
..", not seen in a log yet) is done when its local copy reached the size and stopped growing. A job shorter than
MIN_SECONDS isn't told unless the owner asked; otherwise every RustDesk transfer is told (the owner asked for that).

Asked ("tell me when the download finishes", the watch_transfer tool or asked() before the model):
- "rustdesk": the running jobs (or the next one that starts within NEXT_JOB_MINUTES) count as asked.
- "downloads": the browser's partial files in Downloads (.crdownload, .part, ...) are gone for QUIET_SECONDS.
- "copy": Explorer's copy window (class OperationStatusWindow) is gone for 10 s.
- "file": a file or folder (inside the allowed folders) stopped growing for 30 s and its newest file is no
  longer open for writing.
Log: %LOCALAPPDATA%\\Umay\\transfers.log.
"""
import ctypes
import json
import os
import re
import threading
import time
from ctypes import wintypes
from datetime import datetime, timezone
from pathlib import Path

import paths

POLL_SECONDS = 3
QUIET_SECONDS = 20         # an upload that read its size: reading stopped this long = done
STALL_SECONDS = 120        # a job with no starting count: reading stopped this long = looks finished
MIN_SECONDS = 120          # an unasked transfer shorter than this isn't told
STILL_BYTES = 256 * 1024   # less read than this between two looks counts as "not reading"
NEXT_JOB_MINUTES = 15
OLD_JOB_HOURS = 6          # at start, jobs in the log older than this are history
MAX_TAIL = 2 * 1024 * 1024
FILE_STILL_SECONDS = 30
COPY_GONE_SECONDS = 10
GIVE_UP_HOURS = 12
MAX_TOLD = 300             # jobs remembered as told (transfers.json)
PARTIAL = (".crdownload", ".part", ".partial", ".opdownload", ".download")

NEW_JOB = re.compile(r"New job (\d+), (read|write) (.+?) to (remote|local) (.+), (\d+) files?\s*$")
DIGEST = re.compile(r"id: (\d+), file_num: (\d+), digest message is sent.*?file_size: (\d+)"
                    r"(?:, is_upload: \w+, is_identical: (\w+), transferred_size: (\d+))?")
GONE_POLLS = 5             # this many looks in a row with no rustdesk.exe: it is really gone (not one missed look)
STAMP = re.compile(r"^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)")
SESSION_END = "TransferSerde {"

_lock = threading.Lock()
_asked = {"rustdesk_until": 0.0}
_threads = []


def _home():
    return paths.voice_home().parent  # %LOCALAPPDATA%\Umay


def _log(text):
    try:
        with open(_home() / "transfers.log", "a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {text}\n")
    except OSError:
        pass


def size_text(n):
    for unit, step in (("GB", 1e9), ("MB", 1e6), ("KB", 1e3)):
        if n >= step:
            return f"{n / step:.1f} {unit}"
    return f"{n} bytes"


def took_text(seconds):
    m = int(seconds // 60)
    return f"{m // 60} h {m % 60} min" if m >= 60 else f"{m} min" if m else f"{int(seconds)} s"


def _name(path):
    return re.split(r"[\\/]", path.rstrip("\\/"))[-1] or path


def tree_size(path):
    """Bytes in a file or a folder (all of it); 0 when it isn't there."""
    p = Path(path)
    try:
        if p.is_file():
            return p.stat().st_size
        return sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
    except OSError:
        return 0


# --- RustDesk ---------------------------------------------------------------------------------------------------

def rustdesk_log():
    return Path(os.environ.get("APPDATA", "")) / "RustDesk" / "log" / "rustdesk_rCURRENT.log"


def rustdesk_read_bytes():
    """Bytes the RustDesk processes we can see have read from the disk so far (None: none running)."""
    import psutil
    total, seen = 0, False
    for p in psutil.process_iter(["name"]):
        if (p.info["name"] or "").lower() == "rustdesk.exe":
            try:
                total += p.io_counters().read_bytes
                seen = True
            except (psutil.Error, OSError):
                pass
    return total if seen else None


class RustDesk:
    """The jobs of RustDesk's log and when each one ends (pure: lines, times and read counts come in)."""

    def __init__(self):
        self.jobs = {}          # (session, id) -> job
        self.session = 0
        self.last_read = None
        self.last_change = 0.0
        self.missing = 0        # looks in a row without rustdesk.exe

    def feed(self, line, now, read, live=True):
        """One log line. live: seen as it was written; `read` is then the job's starting count: the caller gives
        the count of the look BEFORE the one that saw the line (by this look RustDesk has read up to POLL_SECONDS
        of the file already: 2026-11-21, ~55 MB within seconds, so a count taken now never reached the size)."""
        if SESSION_END in line:
            for job in self.pending():
                job["ended"] = now
            self.session += 1
            return
        m = NEW_JOB.search(line)
        if m:
            jid, how, src, where, dst, files = m.groups()
            local = src if where == "remote" else dst
            self.jobs[(self.session, jid)] = {
                "id": jid, "upload": where == "remote", "src": src.strip(), "dst": dst.strip(), "local": local.strip(),
                "files": int(files), "sizes": {}, "to_read": {}, "start": now, "base": read if live else None, "done": False,
                "ended": None, "asked": live and time.time() < _asked["rustdesk_until"], "stamp": _stamp(line)}
            if live and time.time() < _asked["rustdesk_until"]:
                _asked["rustdesk_until"] = 0.0
            return
        m = DIGEST.search(line)
        if m and (self.session, m.group(1)) in self.jobs:
            job = self.jobs[(self.session, m.group(1))]
            job["sizes"][m.group(2)] = int(m.group(3))
            # what is left to read: a file the other side has already (identical) is not read, a resumed one
            # only from where it stopped
            left = 0 if m.group(4) == "true" else int(m.group(3)) - int(m.group(5) or 0)
            job["to_read"][m.group(2)] = max(0, left)

    def pending(self):
        return [j for j in self.jobs.values() if not j["done"]]

    def tick(self, now, read):
        """[(job, how)] that ended now: how is "done", "looks done" (no starting count) or "stopped" (the session
        closed before the size was read)."""
        self.missing = 0 if read is not None else self.missing + 1
        if read is not None:
            if self.last_read is None or read < self.last_read:  # a new RustDesk process: counts start again
                if self.last_read is not None:
                    for job in self.pending():
                        job["base"] = None
                self.last_read, self.last_change = read, now
            elif read - self.last_read > STILL_BYTES:
                self.last_read, self.last_change = read, now
        elif self.missing >= GONE_POLLS:  # RustDesk isn't running any more: what was going ended with it
            for job in self.pending():
                job["ended"] = job["ended"] or now
        still = now - self.last_change
        out = []
        for job in self.pending():
            total = sum(job["sizes"].values())
            if job["upload"]:
                need = sum(job["to_read"].values())
                reached = (job["base"] is not None and len(job["sizes"]) and read is not None
                           and read - job["base"] >= need * 0.995)
                if reached and still >= QUIET_SECONDS:
                    how = "done"
                elif job["base"] is None and still >= STALL_SECONDS and now - job["start"] >= STALL_SECONDS:
                    how = "looks done"
                elif job["ended"] is not None:
                    how = "done" if reached else "stopped"
                else:
                    continue
            else:
                have = tree_size(job["local"])
                grew = have != job.get("have")
                job["have"] = have
                if grew:
                    job["grew_at"] = now
                if total and have >= total and now - job.get("grew_at", now) >= QUIET_SECONDS:
                    how = "done"
                elif job["ended"] is not None:
                    how = "done" if total and have >= total else "stopped"
                else:
                    continue
            job["done"] = True
            out.append((job, how))
        return out


def _stamp(line):
    m = STAMP.match(line)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def rustdesk_fact(job, how, now):
    total = sum(job["sizes"].values())
    what = f"{_name(job['src'])} ({size_text(total)}" + (f", {job['files']} files)" if job["files"] > 1 else ")")
    way = "to the remote PC" if job["upload"] else "from the remote PC to this PC"
    took = f" in {took_text(now - job['start'])}" if job["base"] is not None else ""
    if how == "done":
        return f"The RustDesk transfer of {what} {way} has finished{took}."
    if how == "looks done":
        return f"The RustDesk transfer of {what} {way} looks finished: RustDesk stopped reading it a while ago."
    return f"The RustDesk transfer of {what} {way} stopped before it finished: the RustDesk session was closed."


def should_tell(job, how, now):
    """An asked job always, except "stopped" for a job with no starting count (found at start-up: whether it ended
    long ago can't be known); else a job that ran at least MIN_SECONDS (a job with no start count: it did)."""
    if how == "stopped" and job["base"] is None:
        return False
    if job["asked"]:
        return True
    return job["base"] is None or now - job["start"] >= MIN_SECONDS or how == "stopped"


class _Tail:
    """New lines of RustDesk's current log (a new RustDesk run starts a new file: read from its start)."""

    def __init__(self, path):
        self.path, self.pos = path, 0

    def first(self):
        """The log as it is (its last MAX_TAIL bytes) and the position after it."""
        try:
            size = self.path.stat().st_size
        except OSError:
            return []
        start = max(0, size - MAX_TAIL)
        lines = self._read(start)
        if start:
            lines = lines[1:]  # cut in the middle of a line
        return lines

    def new(self):
        try:
            size = self.path.stat().st_size
        except OSError:
            return []
        if size < self.pos:
            self.pos = 0
        return self._read(self.pos) if size > self.pos else []

    def _read(self, start):
        with open(self.path, "rb") as f:
            f.seek(start)
            data = f.read()
        end = data.rfind(b"\n") + 1  # a line still being written waits for the next look
        self.pos = start + end
        return data[:end].decode("utf-8", "replace").splitlines()


def job_key(job):
    """A job's lasting name: its log line's time, number and file (the same after Umay restarts)."""
    return f"{job['stamp']}|{job['id']}|{job['src']}"


def _told_path():
    return _home() / "transfers.json"


def load_told():
    try:
        return set(json.loads(_told_path().read_text(encoding="utf-8")).get("told", []))
    except (OSError, ValueError, AttributeError):
        return set()


def save_told(told):
    try:
        _told_path().write_text(json.dumps({"told": sorted(told)[-MAX_TOLD:]}), encoding="utf-8")
    except OSError:
        pass


def skip_known(rd, told, now):
    """At start: the log's jobs that are history (old, ended, or already told by an earlier Umay) are done. A
    RustDesk session stays open after its transfer, so without `told` every restart of Umay found the same finished
    job "running" and called the owner about it again (2026-11-21: 12:41, again 13:00)."""
    for job in rd.jobs.values():
        if (job["stamp"] is None or now - job["stamp"] > OLD_JOB_HOURS * 3600 or job["ended"] is not None
                or job_key(job) in told):
            job["done"] = True


def _watch_rustdesk(report):
    rd, tail = RustDesk(), _Tail(rustdesk_log())
    now = time.time()
    read = rustdesk_read_bytes()
    told = load_told()
    for line in tail.first():  # what was going before Umay started: no starting counts
        rd.feed(line, now, read, live=False)
    skip_known(rd, told, now)
    for job in rd.pending():
        _log(f"rustdesk: job {job['id']} ({_name(job['src'])}) was running before Umay started")
    before = read
    while True:
        time.sleep(POLL_SECONDS)
        try:
            now, read = time.time(), rustdesk_read_bytes()
            for line in tail.new():
                rd.feed(line, now, before if before is not None and read is not None and before <= read else read)
                if NEW_JOB.search(line):
                    _log(f"rustdesk: {line.split('] ', 2)[-1][:300]}")
            with _lock:
                if _asked.pop("rustdesk_now", False):
                    for job in rd.pending():
                        job["asked"] = True
                _asked["rustdesk_pending"] = len(rd.pending())
            for job, how in rd.tick(now, read):
                fact = rustdesk_fact(job, how, now)
                _log(f"rustdesk: job {job['id']} {how} (read {read}, base {job['base']}): {fact}")
                told.add(job_key(job))
                save_told(told)
                if should_tell(job, how, now):
                    report(fact, asked=True)  # every RustDesk transfer is one the owner asked to hear about
            before = read
        except Exception as e:  # a log or process that can't be read now: the next look tries again
            _log(f"rustdesk: {type(e).__name__}: {e}")


# --- asked watches ----------------------------------------------------------------------------------------------

def _open_for_writing(path):
    """True while some program holds the file open so that nobody else may write to it (a copy in progress)."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = wintypes.HANDLE
    handle = kernel32.CreateFileW(str(path), 0x40000000, 0x1, None, 3, 0x80, None)  # GENERIC_WRITE, share read
    if handle == wintypes.HANDLE(-1).value or handle is None:
        return ctypes.get_last_error() == 32  # ERROR_SHARING_VIOLATION
    kernel32.CloseHandle(handle)
    return False


def _newest_file(path):
    p = Path(path)
    if p.is_file():
        return p
    try:
        return max((f for f in p.rglob("*") if f.is_file()), key=lambda f: f.stat().st_mtime, default=None)
    except OSError:
        return None


def partial_downloads(folder):
    try:
        return sorted(f.name for f in Path(folder).iterdir() if f.suffix.lower() in PARTIAL)
    except OSError:
        return []


def copy_windows():
    """Explorer's copy / move progress windows that are showing (hwnds)."""
    user32 = ctypes.windll.user32
    found = []
    buf = ctypes.create_unicode_buffer(64)

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def each(hwnd, _):
        if user32.IsWindowVisible(hwnd):
            user32.GetClassNameW(hwnd, buf, 64)
            if buf.value == "OperationStatusWindow":
                found.append(hwnd)
        return True

    user32.EnumWindows(each, 0)
    return found


def _until(done, fact, report, label):
    """Runs `done()` every POLL_SECONDS on a thread of its own until it is true, then reports `fact()`."""
    def run():
        began = time.time()
        while time.time() - began < GIVE_UP_HOURS * 3600:
            time.sleep(POLL_SECONDS)
            try:
                if done():
                    text = fact(time.time() - began)
                    _log(f"{label}: {text}")
                    report(text, asked=True)
                    return
            except Exception as e:
                _log(f"{label}: {type(e).__name__}: {e}")
        _log(f"{label}: gave up after {GIVE_UP_HOURS} h")
    t = threading.Thread(target=run, name=f"transfer-{label}", daemon=True)
    t.start()
    _threads.append(t)


def _still(measure, seconds):
    """done() for _until: true once measure() hasn't changed for `seconds` (and isn't None)."""
    state = {"value": object(), "since": time.time()}

    def check():
        value = measure()
        if value != state["value"]:
            state["value"], state["since"] = value, time.time()
            return False
        return value is not None and time.time() - state["since"] >= seconds
    return check


def watch_downloads(report, folder=None):
    folder = Path(folder or Path.home() / "Downloads")
    now = partial_downloads(folder)
    if not now:
        return "I don't see a download in progress in your Downloads folder, so there's nothing to watch."
    names = ", ".join(n.rsplit(".", 1)[0] for n in now[:3])
    _until(_still(lambda: None if partial_downloads(folder) else "none", QUIET_SECONDS),
           lambda took: f"Your download has finished: {names} (in {took_text(took)}).", report, "downloads")
    return f"Watching the download ({names}). I'll tell you when it's finished."


def watch_copy(report):
    if not copy_windows():
        return "I don't see an Explorer copy window right now, so there's nothing to watch."
    _until(_still(lambda: None if copy_windows() else "gone", COPY_GONE_SECONDS),
           lambda took: f"The file copy has finished: Explorer's copy window closed after {took_text(took)}.",
           report, "copy")
    return "Watching the copy. I'll tell you when Explorer's copy window closes."


def watch_path(report, path):
    import pc_tools
    p = pc_tools._resolve(path)
    if not p.exists():
        return f"{p} isn't there yet, so I can't watch it."

    def measure():
        newest = _newest_file(p)
        return None if newest is not None and _open_for_writing(newest) else tree_size(p)

    _until(_still(measure, FILE_STILL_SECONDS),
           lambda took: f"{p.name} has stopped growing: {size_text(tree_size(p))}, done after {took_text(took)}.",
           report, "file")
    return f"Watching {p.name} ({size_text(tree_size(p))} so far). I'll tell you when it stops growing."


def watch_rustdesk():
    with _lock:
        running = _asked.get("rustdesk_pending", 0)
        if running:
            _asked["rustdesk_now"] = True
            return f"Watching the RustDesk transfer{'s' if running > 1 else ''} in progress. I'll tell you when it's done."
        _asked["rustdesk_until"] = time.time() + NEXT_JOB_MINUTES * 60
    return (f"No RustDesk transfer is running right now. I'll watch the next one that starts in the next "
            f"{NEXT_JOB_MINUTES} minutes and tell you when it's done.")


def _report(text, asked=True):
    import watch_alerts
    watch_alerts.report(text, "transfer", asked=asked)


def watch_transfer(what: str, path: str = "") -> str:
    import pc_tools
    what = (what or "").strip().lower()
    if what == "rustdesk":
        return watch_rustdesk()
    if what in ("download", "downloads"):
        return pc_tools._run(lambda: watch_downloads(_report))
    if what == "copy":
        return pc_tools._run(lambda: watch_copy(_report))
    if what in ("file", "folder", "path"):
        if not path:
            return "Which file or folder? Give its full path."
        return pc_tools._run(lambda: watch_path(_report, path))
    return "Unknown kind. Use rustdesk, downloads, copy or file."


# --- before the model -------------------------------------------------------------------------------------------

WHEN_DONE = re.compile(r"\b(?:bit(?:ince|tiğinde|tigi(?:nde)?|tiği\s+zaman|ti[ğg]i\s+an|erse)|tamamlan(?:ınca|inca|dığında|diginda)|"
                       r"in(?:ince|diğinde|diginde)|(?:is|it's|gets?|are)\s+(?:done|finished|complete)|finish(?:es|ed)?|"
                       r"complete[sd]?|ends?)\b", re.IGNORECASE)
TELL = re.compile(r"\b(?:haber\s+ver|söyle|soyle|ara\b|bildir|uyar|tell\s+me|let\s+me\s+know|notify|call\s+me|ping\s+me|"
                  r"alert\s+me)", re.IGNORECASE)
KINDS = (("rustdesk", re.compile(r"\brust\s*desk", re.IGNORECASE)),
         ("downloads", re.compile(r"\b(?:indir(?!im)\w*|download\w*)", re.IGNORECASE)),  # not "indirim" (a sale)
         ("copy", re.compile(r"\b(?:kopyala\w*|kopya\w*|copy\w*|copies|taşı(?!n)\w*|tasi(?!n)\w*)", re.IGNORECASE)))
PATH = re.compile(r"[A-Za-z]:\\[^\s\"'<>|?*]+")
TRANSFER = re.compile(r"\b(?:aktarım\w*|aktarim\w*|transfer\w*)", re.IGNORECASE)


def asked(text):
    """(what, path) when the owner plainly asks to be told when a transfer ends; None otherwise."""
    text = text or ""
    if not (WHEN_DONE.search(text) and TELL.search(text)):
        return None
    m = PATH.search(text)
    if m:
        return "file", m.group(0).rstrip(".,;:")
    for what, pattern in KINDS:
        if pattern.search(text):
            return what, ""
    if TRANSFER.search(text) and _asked.get("rustdesk_pending"):
        return "rustdesk", ""
    return None


def shortcut(found):
    return watch_transfer(*found)


def start():
    """The RustDesk watch, in the background (main.py)."""
    if os.environ.get("UMAY_RUSTDESK_WATCH", "on").strip().lower() in ("off", "0", "false", "no"):
        return
    if not rustdesk_log().parent.is_dir():
        _log("rustdesk: no log folder, not watching")
        return
    threading.Thread(target=_watch_rustdesk, args=(_report,), name="rustdesk-watch", daemon=True).start()


TOOLS = [{
    "type": "function",
    "function": {
        "name": "watch_transfer",
        "description": (
            "Tells the user when a file transfer finishes: a RustDesk transfer, a browser download, an Explorer "
            "copy, or a given file / folder that is still growing. Use when they ask to be told when it is done "
            "(aloud at the PC, a call when they're away). RustDesk transfers are told anyway."),
        "parameters": {"type": "object", "properties": {
            "what": {"type": "string", "enum": ["rustdesk", "downloads", "copy", "file"]},
            "path": {"type": "string", "description": "For 'file': the full path of the file or folder."},
        }, "required": ["what"]},
    },
}]
TOOL_FUNCTIONS = {"watch_transfer": watch_transfer}
