"""Coding mode, Umay's side: "Activate coding mode" (spoken or written) or Ctrl+F7 opens a window
(coding_window.py, its own Qt process) where the owner gives the local coding model (coding_server.py: TwIL-8B Heretic) a
coding task in a folder; it works on it (coding_agent.py, in coding_workspace.py's sandbox) and the owner keeps the
result (tick) or undoes it (cross). Opening the window starts the model's server; closing it (or 10 idle minutes) stops it.

- State lives here, the window is only a view: every change is sent to it as one snapshot ({"state": {...}}), and
  what it sends back are events (task, folder, keep, revert, stop, voice, closed). Closing the window does not stop a
  task; opening it again shows where it is.
- The folder: the window's pick, else the VS Code window's folder (VS Code's storage.json), else the last one used.
  Umay's own folders are closed (coding_workspace.why_closed); the window then says so and waits for another pick.
- One task at a time, and none until the last one is ticked or crossed. The journal is on the disk
  (coding_workspace.Journal): a task pending at a restart is pending when the window opens again.
- Voice (the window's button, off whenever the window opens): while it is on, what the owner says in a spoken
  conversation (voice_turn, the voice session's answer callable) is a task for the coding model and never reaches the normal
  Umay; off, voice is the normal Umay and the window is for typing. Telegram, the text box and calls never start a
  task (Telegram only answers its questions and decides its result, below).
  The voice session stays open meanwhile (voice_session.stay_open) so a long task does not end the conversation.
  A Whisper made-up "Thank you." or a one- or two-word scrap is not a task (looks_like_noise).
- The coding model's own words are never the report: the window shows what the journal says changed, with a diff.
- The conversation (coding_chat, 2026-11-24): one per folder, on the disk; every task and its answer are in the
  window's Chat, and the next task gets the earlier ones (summarized by the model after a task when they pass the
  budget). "New chat" clears it. A task may carry a place the owner pointed at in the window's file view (`ref`).
- Telegram (2026-11-24, the owner's wish: "like a Claude Code session, she should write and report to me"; they chose
  "only while I'm away"): tasks still start only in the window or by voice. A question the model asks (coding_agent's
  "ask") shows in the window, where the task box takes the answer, and goes to Telegram once the owner is away
  (`away`: no input for companion.away_seconds() and no spoken conversation with it), with "Decide yourself" / "Stop
  the task" buttons; a reply to that message (any message that reaches Umay) meanwhile is the answer (telegram_listener → `telegram_answer`: the shared bot's router doesn't say what a
  message replies to). It waits ask_minutes() at most, letting go of the card meanwhile (`_Hold`). A task that ends
  while the owner is away (or that asked on Telegram) is reported there: the journal's changed files, the model's
  report, the diff as a file, and ✔ Keep / ✖ Undo buttons; the window's tick or cross takes those buttons off. A
  button from before a restart does nothing (telegram_listener says so).
"""
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path

import coding_agent
import coding_chat
import coding_server
import coding_workspace as cw
import local_llm
import paths

ASK_EN = re.compile(r"\b(?:activate|start|open|enable|turn on|launch)\s+(?:the\s+)?coding\s+mode\b", re.I)
ASK_TR = re.compile(r"\bkodlama\s+mod\w*\s*(?:u\s*)?(?:aç|ac|başlat|baslat|aktif)|\bcoding\s+mod\w*\s*(?:aç|ac|başlat)", re.I)
NOISE_WORDS = {"thank you", "thanks", "thanks for watching", "you", "bye", "okay", "ok", "yes", "no", "hmm", "uh", "um"}
MIN_WORDS = 3
LOG_LINES = 300

ASK_MINUTES = 30            # a question waits this long for the owner (UMAY_CODING_ASK_MINUTES)
ASK_POLL_SECONDS = 5
DECIDE = "decide yourself: take the safest choice and name it in the finish message"
STOP_ANSWER = "stop here: finish now and say what you did and what is left"

_s = {"proc": None, "folder": None, "voice_on": False, "busy": False, "log": [], "notice": "", "task": "",
      "stop": False, "closing": False, "via_voice": False, "folding": False,
      "question": None,     # the model's open question {"text", "answer", "event", "phone"}
      "phone": None,        # the Telegram Keep / Undo buttons of the pending task (telegram_listener.send_alert)
      "told_phone": False}  # this task asked on Telegram: its end is reported there too
_lock = threading.Lock()


def asked(text):
    """"activate coding mode" (the spoken hint at the end of a voice message is not part of it)."""
    import voice
    text = (text or "").split(voice.SPOKEN_HINT.strip()[:20])[0]
    return bool(ASK_EN.search(text) or ASK_TR.search(text))


def journal():
    return cw.Journal()


def chat():
    """The conversation of the folder in use, or None without a folder."""
    return coding_chat.Chat(_s["folder"]) if _s["folder"] else None


EMPTY_CHAT = {"turns": [], "summarized": 0, "hidden": 0, "summary": ""}
FOLDING = "One moment: I'm summarizing the earlier conversation."


# --- the folder ----------------------------------------------------------------------------------------------

def _last_file():
    return cw.home() / "last_folder.json"


def vscode_folder():
    """The folder VS Code's last active window has open (its storage.json), or None."""
    path = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming") / "Code" / "User" / "globalStorage" / "storage.json"
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        uri = state["windowsState"]["lastActiveWindow"]["folder"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not uri.startswith("file:///"):
        return None
    folder = Path(urllib.parse.unquote(uri[len("file:///"):]))
    return folder if folder.is_dir() else None


def remembered_folder():
    try:
        folder = Path(json.loads(_last_file().read_text(encoding="utf-8"))["folder"])
        return folder if folder.is_dir() else None
    except (OSError, ValueError, KeyError):
        return None


def choose_folder(folder):
    """The owner's pick (or the default). Returns "" when accepted, else the sentence saying why not."""
    problem = cw.why_closed(folder)
    if problem:
        return problem
    with _lock:
        if _s["busy"] or journal().exists():
            return "Not while a task is running or waiting for your tick or cross."
        if _s.get("folding"):
            return FOLDING
        _s["folder"] = str(folder)
    try:
        cw.home().mkdir(parents=True, exist_ok=True)
        _last_file().write_text(json.dumps({"folder": str(folder)}), encoding="utf-8")
    except OSError:
        pass
    return ""


def default_folder():
    """VS Code's folder when it can be the workspace; else the last one; else None. Says why in the notice."""
    pending = journal().load()
    if pending:
        return Path(pending["folder"]), ""
    code = vscode_folder()
    if code is not None:
        problem = cw.why_closed(code)
        if not problem:
            return code, ""
        notice = f"VS Code has {code.name} open. {problem} Pick another folder."
    else:
        notice = "Pick a folder to work in."
    last = remembered_folder()
    if last is not None and not cw.why_closed(last):
        return last, notice
    return None, notice


# --- the window ----------------------------------------------------------------------------------------------

def _command():
    if getattr(sys, "frozen", False):
        return [sys.executable, "--coding", str(os.getpid())]
    return [sys.executable, "-X", "utf8", str(paths.resource_dir() / "coding_window.py"), str(os.getpid())]


def window_open():
    proc = _s["proc"]
    return proc is not None and proc.poll() is None


def _send(obj):
    proc = _s["proc"]
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.stdin.write(json.dumps(obj) + "\n")
        proc.stdin.flush()
    except (OSError, ValueError):
        pass


def snapshot():
    j = journal()
    data = j.load()
    if data and data["status"] == "working" and not _s["busy"]:   # Umay ended mid-task: what was written is pending
        j.set_status("pending", "The task was interrupted (Umay ended before it finished).")
        data = j.load()
    pending = bool(data) and data["status"] == "pending"
    c = chat()
    if c is not None and not _s["busy"]:
        c.interrupted()                   # a turn left "running" by a restart says so
    question = _s.get("question")
    return {"folder": _s["folder"] or "", "busy": _s["busy"], "pending": pending, "voice_on": _s["voice_on"],
            "question": question["text"] if question else "",
            "chat": c.view() if c is not None else EMPTY_CHAT, "folding": bool(_s.get("folding")),
            "log": _s["log"][-LOG_LINES:], "notice": _s["notice"], "task": (data or {}).get("task", _s["task"]),
            "summary": (data or {}).get("summary", "") if pending else "",
            "changes": [list(c) for c in j.changes()] if pending else [],
            "diff": j.diff_text() if pending else "", "llama": _llama_ok(), "loading": coding_server.warming()}


def _llama_ok():
    """The coding model (UMAY_CODING_MODEL) and its llama-server.exe are there."""
    return coding_server.available()


def publish():
    _send({"state": snapshot()})


def _log(line):
    _s["log"].append(line)
    del _s["log"][:-LOG_LINES * 2]
    _send({"log": line})


def open_window(via="other"):
    """Opens the window (or brings the open one forward). Returns the sentence Umay says. Thread-safe."""
    with _lock:
        if not window_open():
            _s["voice_on"] = False
            try:
                log = paths.voice_home().parent / "coding_window.log"
                log.parent.mkdir(parents=True, exist_ok=True)
                with open(log, "a", encoding="utf-8") as err:
                    _s["proc"] = subprocess.Popen(_command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err,
                                                  text=True, encoding="utf-8", cwd=str(paths.resource_dir()),
                                                  env=paths.own_child_env(), creationflags=subprocess.CREATE_NO_WINDOW)
            except OSError as e:
                return f"The coding window could not start: {e}"
            threading.Thread(target=_read, args=(_s["proc"],), daemon=True).start()
        else:
            _send({"front": True})
    if not _s["busy"]:
        folder, notice = default_folder()
        _s["notice"] = notice
        if folder is not None and not _s["folder"]:
            _s["folder"] = str(folder)
    if coding_server.in_game():
        _s["notice"] = coding_server.GAME_REFUSAL
    elif not _llama_ok():
        _s["notice"] = "The coding model is not set up (UMAY_CODING_MODEL / UMAY_CODING_EXE): nothing can be written."
    else:   # start its server and read the prompt start now, so the first task does not wait for it
        coding_server.warm(prime=coding_agent.prime, done=publish)
    publish()
    waiting = " The last task is waiting for your tick or cross." if journal().exists() and not _s["busy"] else ""
    return "Coding mode is open, dear. Press the voice button when you want me to listen there." + waiting


def toggle_window():
    """Ctrl+F7: opens the window, or closes it when it is open."""
    if window_open():
        close_window()
    else:
        open_window()


def close_window():
    _s["voice_on"] = False
    proc = _s["proc"]
    if proc is not None and proc.poll() is None:
        _send({"close": True})
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
    _s["proc"] = None
    _release()


def _release():
    """The window is gone: the coding model's server goes with it unless a task is still running (it then ends by its
    idle time after the task)."""
    if not _s["busy"] and not _s.get("folding"):
        coding_server.stop()


def _read(proc):
    for line in proc.stdout:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        try:
            handle(event)
        except Exception as e:  # a bad event never takes the reader down
            print(f"Coding window event {event.get('event')} failed: {type(e).__name__}: {e}")
    proc.stdout.close()
    proc.wait()
    if _s["proc"] is proc:
        _s["proc"] = None
        _s["voice_on"] = False
        _release()


def handle(event):
    name = event.get("event")
    if name == "ready":
        publish()
    elif name == "task" and _s.get("question"):     # the task box answers the model's question meanwhile
        answer(str(event.get("text") or ""), "window")
    elif name == "task":
        problem = submit(str(event.get("text") or ""), ref=event.get("ref"))
        if problem:
            _s["notice"] = problem
            publish()
    elif name == "new_chat":
        new_chat()
    elif name == "folder":
        _s["notice"] = choose_folder(event.get("folder") or "")
        publish()
    elif name == "keep":
        keep()
    elif name == "revert":
        revert()
    elif name == "stop":
        _s["stop"] = True
        question = _s.get("question")
        if question:
            question["event"].set()       # a wait for the owner's answer ends at once
    elif name == "voice":
        _s["voice_on"] = bool(event.get("on"))
        publish()


# --- tasks ---------------------------------------------------------------------------------------------------

def with_ref(text, ref):
    """The task with the place the owner pointed at in the window ({"path", "start", "end", "name"}, path relative to
    the folder) in front of it; (task, "") or (None, why not)."""
    if not isinstance(ref, dict) or not str(ref.get("path") or "").strip():
        return text, ""
    path = str(ref["path"]).replace("\\", "/").strip().lstrip("/")
    if cw.secret(path):
        return None, f"{path} is a secrets file: the coding model never reads it."
    try:
        start, end = int(ref.get("start") or 0), int(ref.get("end") or 0)
    except (TypeError, ValueError):
        start = end = 0
    where = f"Look at {path}"
    if start > 0:
        where += f", line {start}" if end <= start else f", lines {start}-{end}"
    name = str(ref.get("name") or "").strip()
    if name:
        where += f" ({name[:120]})"
    return f"{where}:\n{text}", ""


def new_chat():
    """The window's New chat: the folder's conversation starts again (not while a task runs)."""
    c = chat()
    if _s["busy"] or _s.get("folding"):
        _s["notice"] = "Not while a task is running." if _s["busy"] else FOLDING
    elif c is not None:
        c.clear()
        _s["notice"] = "New chat: the coding model no longer sees the earlier conversation."
    publish()


def submit(text, voice=False, ref=None):
    """Starts a task. Returns "" when it started, else the sentence saying why not."""
    text = (text or "").strip()
    if not text:
        return "Type the task first."
    text, problem = with_ref(text, ref)
    if problem:
        return problem
    with _lock:
        if _s["busy"]:
            return "I am still working on the last task."
        if _s.get("folding"):
            return FOLDING
        if journal().exists():
            return "The last task is waiting for your tick or cross."
        if not _s["folder"]:
            return "Pick a folder first."
        if coding_server.in_game():    # the owner, 2026-11-22: no coding in a game, the model is off
            return coding_server.GAME_REFUSAL
        if not _llama_ok():
            return "The coding model is not set up (UMAY_CODING_MODEL / UMAY_CODING_EXE)."
        problem = cw.why_closed(_s["folder"])
        if problem:
            return problem
        _s.update(busy=True, stop=False, task=text, notice="", log=[], via_voice=voice, question=None, told_phone=False)
    publish()
    threading.Thread(target=_run, args=(text,), daemon=True).start()
    return ""


def _run(task):
    j = journal()
    summary = ""
    talk = chat()
    history = talk.context() if talk is not None else ""
    if talk is not None:
        talk.add(task)
        publish()
    try:
        ws = cw.Workspace(_s["folder"], j)
        j.begin(ws.root, task)
        _log(f"Task: {task}")
        hold = _Hold()
        agent = coding_agent.Agent(ws, task, on_step=_log, stopped=lambda: _s["stop"], history=history,
                                   ask=lambda question: ask_owner(question, hold))
        hold.on()      # the whole task, not each request: no "rest" between two rounds; not a reply, so it doesn't stop
        try:           # its own server (local_llm.working(background=False) makes an idle coding server give way)
            summary = agent.run()
        finally:
            hold.off()
        data = j.load() or {"files": {}}
        if not data["files"]:
            j.keep()                       # nothing was written: nothing to decide (the answer is in the chat)
            _s["notice"] = "" if talk is not None and summary else (summary or "Nothing was changed.")
        else:
            j.set_status("pending", summary)
    except cw.WorkspaceError as e:
        summary = str(e)
        _s["notice"] = summary
        if j.exists() and not (j.load() or {}).get("files"):
            j.keep()
    except Exception as e:  # noqa: BLE001 - whatever was written stays in the journal
        summary = f"The task broke off: {type(e).__name__}: {e}"
        _s["notice"] = summary
        if j.exists():
            j.set_status("pending", summary)
    finally:
        if talk is not None:
            changed = [c[0] for c in j.changes()] if j.exists() else []
            talk.finish(summary, changed)
        fold = _wants_fold(talk)
        _s["folding"] = fold          # set before busy goes: no new task slips in between
        _s["busy"] = False
        if not window_open():       # the window was closed while it worked: the model's server goes now (off outside coding mode)
            coding_server.stop()
        publish()
        _tell_by_voice(summary)
        _tell_by_telegram(task, summary)
    if fold:                        # after the task has ended: Keep / Undo work meanwhile, a new task waits
        _fold(talk)


def _wants_fold(talk):
    """The conversation passed its budget and the model may write the summary now: the window is open (a closed one
    took the model's server with it: off outside coding mode) and no game holds the machine."""
    try:
        return talk is not None and window_open() and not coding_server.in_game() and talk.needs_summary()
    except Exception:  # noqa: BLE001 - the prompt keeps to the budget without it
        return False


def _fold(talk):
    """After a task: the older turns go into the summary (the coding model writes it, local). Any failure only leaves
    the oldest turns out of the next prompt. `folding` keeps new tasks, New chat and a new folder out meanwhile."""
    try:
        _log("Summarizing the earlier conversation...")
        with local_llm.working(background=True):
            done = talk.compact(coding_chat.summarize_with_model)
        _log("Earlier conversation summarized." if done else "Couldn't summarize; the oldest turns are left out instead.")
    except Exception as e:  # noqa: BLE001 - never takes the task's ending down
        print(f"Coding chat: fold failed: {type(e).__name__}: {e}")
    finally:
        _s["folding"] = False
        if not window_open():       # closed while it summarized
            coding_server.stop()
        publish()


def _tell_by_voice(summary):
    if not _s["via_voice"] or not _s["voice_on"]:
        return
    changed = journal().changes() if journal().exists() else []
    _say(f"Done, dear: {len(changed)} file{'s' if len(changed) != 1 else ''} changed. Tick or cross in the window."
         if changed else (summary or "Done, dear, but I changed nothing."))   # a question: the answer itself


def _say(text):
    import voice_session
    session = voice_session._session["it"]
    try:
        if session is not None and session.active():
            session.say(text)
        else:
            voice_session.open_with(text)
    except Exception as e:  # noqa: BLE001 - the window shows it anyway
        print(f"Coding mode: couldn't say it aloud: {e!r}")


def keep():
    """The tick."""
    if _s["busy"]:
        return
    _retire_phone("Decided in the window: kept.")
    journal().keep()
    if chat() is not None:
        chat().settle("kept")
    _s["notice"] = "Kept."
    _s["log"] = []
    publish()


def revert():
    """The cross."""
    if _s["busy"]:
        return
    _retire_phone("Decided in the window: undone.")
    result = journal().revert()
    if chat() is not None:
        chat().settle("undone")
    note =f"Undone: {result['restored']} file(s) restored, {result['removed']} removed."
    if result["rescued"]:
        note += f" You had changed {', '.join(result['rescued'])} meanwhile; your version is in {cw.home() / 'rescued'}."
    _s["notice"] = note
    _s["log"] = []
    publish()


# --- the owner away: questions and reports on Telegram -------------------------------------------------------

class _Hold:
    """local_llm.working(background=True) around a task, let go while it waits for the owner's answer: a wait of
    half an hour must not keep voice_guard's rest off the card."""
    def __init__(self):
        self._cm = None

    def on(self):
        if self._cm is None:
            self._cm = local_llm.working(background=True)
            self._cm.__enter__()

    def off(self):
        cm, self._cm = self._cm, None
        if cm is not None:
            cm.__exit__(None, None, None)


def away():
    """No keyboard or mouse for companion.away_seconds(), and no spoken conversation with coding mode (talking to it
    is no input, yet the owner is at the desk): only then coding mode writes on Telegram."""
    try:
        if voice_wanted():
            import voice_session
            session = voice_session._session["it"]
            if session is not None and session.active():
                return False
        import companion
        import system_tools
        return system_tools.idle_seconds() >= companion.away_seconds()
    except Exception:  # noqa: BLE001 - unknown: the window is enough
        return False


def ask_minutes():
    try:
        return max(1, int(os.environ.get("UMAY_CODING_ASK_MINUTES") or ASK_MINUTES))
    except ValueError:
        return ASK_MINUTES


def _telegram():
    import telegram_listener
    return telegram_listener


def _folder_name():
    return Path(_s["folder"]).name if _s["folder"] else "?"


def ask_owner(question, hold=None):
    """The agent's ask: the question in the window (spoken too when the task came by voice), on Telegram once the
    owner is away; waits for the answer (window, voice or Telegram), the task's Stop or ask_minutes(). The answer, or
    "" when none came."""
    q = {"text": question, "answer": None, "event": threading.Event(), "phone": None, "how": ""}
    _s["question"] = q
    _log(f"Question for you: {question}")
    publish()
    if _s["via_voice"] and _s["voice_on"]:
        _say(f"A question, dear: {question}")
    if hold is not None:
        hold.off()
    deadline = time.monotonic() + ask_minutes() * 60
    try:
        while True:
            if q["phone"] is None and away():
                q["phone"] = _send_question(q) or False      # False: Telegram isn't there, don't try every round
            phone = q["phone"]
            if phone and phone["event"].is_set():            # a button
                q.update(answer=DECIDE if phone["ok"] else STOP_ANSWER, how="Telegram")
                break
            if q["event"].is_set() or _s["stop"] or time.monotonic() > deadline:
                break
            q["event"].wait(ASK_POLL_SECONDS)
    finally:
        _s["question"] = None
        if hold is not None:
            hold.on()
        if q["phone"]:
            note = ("Answered." if q["answer"] else "The task was stopped." if _s["stop"]
                    else f"No answer in {ask_minutes()} minutes: the coding model went on without it.")
            try:
                _telegram().retire_alert(q["phone"], note)
            except Exception as e:  # noqa: BLE001
                print(f"Coding mode: couldn't update the question on Telegram: {e!r}")
        publish()
    _log(f"Answer ({q['how']}): {q['answer']}" if q["answer"] else "No answer: it goes on without one.")
    return q["answer"] or ""


def _send_question(q):
    tg = _telegram()
    pending = tg.send_alert(f"Coding mode ({_folder_name()}) asks you:\n{q['text']}\n\n"
                            f"Reply to this message with your answer, or tap:", "Decide yourself", "Stop the task")
    if pending:
        _s["told_phone"] = True
    return pending


def answer(text, how="window"):
    """The owner's answer to the open question. True when there was one waiting."""
    q = _s.get("question")
    text = (text or "").strip()
    if not q or not text or q["event"].is_set():
        return False
    q.update(answer=text, how=how)
    q["event"].set()
    return True


def telegram_answer(text):
    """telegram_listener: a plain message while the model's question waits on Telegram is the answer. Umay's reply,
    or None when no question waits there."""
    q = _s.get("question")
    if not q or not q["phone"] or (text or "").strip().startswith("/"):
        return None
    if not answer(text, "Telegram"):
        return None
    return "Passed to the coding model as your answer to its question."


def _tell_by_telegram(task, summary):
    """A task that ended while the owner is away (or that asked them on Telegram) is reported there; with Keep / Undo
    buttons when files changed."""
    if not (_s.get("told_phone") or away()):
        return
    try:
        tg = _telegram()
        j = journal()
        data = j.load()
        head = f"Coding mode ({_folder_name()}) is done with: {task[:200]}"
        if not data or data.get("status") != "pending":
            tg.send(f"{head}\n\n{(summary or 'Nothing was changed.')[:3000]}")
            return
        rows = j.changes()
        files = "\n".join(f"- {path}: {kind} (+{plus} -{minus})" for path, kind, plus, minus in rows) or "(no file differs now)"
        diff = j.diff_text()
        if diff:
            tg.send_document(diff.encode("utf-8"), "changes.diff", caption=f"Coding mode ({_folder_name()}): the diff")
        pending = tg.send_alert(f"{head}\n\nWhat changed (from the files):\n{files}\n\nIts report: {(summary or '-')[:1500]}"
                                f"\n\nKeep the change, or undo it all?", "✔ Keep", "✖ Undo")
        if pending:
            _s["phone"] = pending
            threading.Thread(target=_wait_keep, args=(pending, data.get("task")), daemon=True).start()
    except Exception as e:  # noqa: BLE001 - the window shows it anyway
        print(f"Coding mode: couldn't report on Telegram: {e!r}")


def _wait_keep(pending, task):
    """Waits for the Telegram Keep / Undo (until the window decides first) and does it."""
    while _s.get("phone") is pending and not pending["event"].wait(30):
        pass
    if _s.get("phone") is not pending:            # the window decided: retire_alert took the buttons off
        return
    _s["phone"] = None
    tg = _telegram()
    data = journal().load()
    if _s["busy"] or not data or data.get("status") != "pending" or data.get("task") != task:
        tg.send("That change was already decided in the window; the button did nothing.")
        return
    keep() if pending["ok"] else revert()
    tg.send(_s["notice"] or "Done.")


def _retire_phone(note):
    """The window's tick or cross: the Telegram buttons of the same change go."""
    pending, _s["phone"] = _s.get("phone"), None
    if pending:
        try:
            _telegram().retire_alert(pending, note)
        except Exception as e:  # noqa: BLE001
            print(f"Coding mode: couldn't update the Telegram buttons: {e!r}")


# --- voice ---------------------------------------------------------------------------------------------------

def voice_wanted():
    """The voice session should stay open and its words go here: the window is open and its voice button is on."""
    return bool(_s["voice_on"]) and window_open()


def looks_like_noise(text):
    plain = re.sub(r"[^\w\s']", "", text.lower()).strip()
    import voice
    return voice.looped(text) or plain in NOISE_WORDS or len(plain.split()) < MIN_WORDS


def voice_turn(chat, text):
    """The voice session's answer, first: None = not for coding mode (the normal Umay answers); "" = heard, nothing to
    say (noise); else the short sentence she speaks."""
    if not voice_wanted():
        return None
    import voice
    task = text.replace(voice.SPOKEN_HINT, "").strip()
    if _s.get("question"):      # a short "yes" / "no" is an answer here: only Whisper's made-up phrases are noise
        plain = re.sub(r"[^\w\s']", "", task.lower()).strip()
        if voice.looped(task) or plain in ("thank you", "thanks for watching", "you", ""):
            return ""
        return "Thank you, dear, I passed it on." if answer(task, "voice") else ""
    if looks_like_noise(task):
        return ""
    problem = submit(task, voice=True)
    if problem:
        _s["notice"] = problem
        publish()
        return problem
    return "On it, dear."
