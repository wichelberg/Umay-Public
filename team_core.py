"""Team mode's back end (the owner's design, 2026-11-30): a Claude Code session is the orchestrator and Umay's local model
does the work, as a Scout (answers a question about a folder by reading it; never writes) or a Coder (makes one step's
change, which Claude wrote out). Claude starts them with team.py (the CLI) and reads only their short reports; the
owner talks to Claude alone. The window of the owner's design (one row per worker: its answer and its live terminal)
comes later and only reads the files below.

- File-based, no server of its own: a task is a folder under home() (UMAY_TEAM_HOME, else %LOCALAPPDATA%\\UmayTeam\\tasks\\<id>)
  holding task.json (what, where, state), log.txt (the worker's live terminal: every thought and action, timestamped),
  report.json (the answer to Claude), diff.patch and journal/ (coding_workspace.Journal: keep or undo).
- The worker is coding_agent.Agent with this module's system prompt / action schema. The Scout's grammar allows only
  list_dir, read_file, search and finish (pitfall "Free strings for tool names": the grammar, not a refusal, keeps it
  read-only; TeamWorkspace refuses writes too). The Coder keeps coding mode's prompt (the server's cached prefix) with
  TEAM_NOTE in front of the task, and no "ask": nobody waits for its questions; they come back in the report.
- One writing task per folder at a time (locks/), held until Claude keeps or undoes it: run_tests adopts the files a
  run makes into the running task's journal, so two Coders in one folder would undo each other's files. Scouts run
  beside anything. Several Coders work in parallel only in different folders.
- The model is reached only at the URL given (team.py --url / UMAY_TEAM_URL): no default, and nothing here starts,
  stops or cleans a llama-server (a standalone process that did killed Umay's live one, 2026-11-24). Step 3 (the team
  mode switch) will hand in a `post` that goes through the running app.
- Folders (the owner left it to Claude, 2026-12-01): Umay's source is open, but never the running app, her data under
  %LOCALAPPDATA%\\Umay, ~/.claude, the claude_comm folder or this module's own home (closed_list), nor what in her
  source holds the owner's own data (PRIVATE_IN_UMAY: chat logs, the development plan, config, ...). Logs and databases
  are private everywhere. A Scout's answer goes to Claude, a cloud model: her memory must never reach it.
- A test run gets this process's environment without UMAY_* (a suite run with them stopped the live model,
  2026-11-24), and in Umay's source its own LOCALAPPDATA, so her tests can't touch her real data.
"""
import copy
import hashlib
import json
import os
import re
import shutil
import sys
import time
import traceback
import uuid
from pathlib import Path

import requests

import coding_agent
import coding_workspace as cw
import team_state

SCOUT, CODER = "scout", "coder"
SCOUT_ACTIONS = ["list_dir", "read_file", "search", "finish"]
CODER_ACTIONS = [a for a in coding_agent.ACTIONS if a != "ask"]
PRIVATE_IN_UMAY = {"chat_logs", "run_logs", "calendar", "developmentplanlogs", "development", "config.json", "i18n.py",
                   "voice_reading_tr.txt", "voice_sentences_tr.txt"}     # first parts of a path in Umay's source
PRIVATE_PREFIXES = ("whatsapp_uia_dump",)
PRIVATE_SUFFIXES = (".log", ".jsonl", ".db", ".sqlite", ".sqlite3", ".bak")
REPORT_CHARS = 4000        # a worker's answer as Claude reads it
GAME_STOPPED = ("A game took the GPU (Umay's game mode stopped the model): the team stopped, as the owner chose. "
                "What was already changed is pending; try again after the game.")

SCOUT_SYSTEM = """You are the Scout of a small coding team. The orchestrator (Claude) asks you a question about one project folder. You find the answer by reading; you never change anything. One action per reply, as JSON.
Fields: thought (one short sentence), action, path (relative to the folder), start_line, end_line, query, old, new, message. Fill the fields an action does not use with "" or 0; old and new are always "".
Actions:
- list_dir: path = a folder ("." for the top).
- read_file: path, start_line, end_line (at most 200 lines; 0 = from the start).
- search: query (text, or /regex/), path = where ("." = everywhere).
- finish: message = your answer.
Paths are relative to the project root, which is "." (a path like "src/a.py", never starting with the folder's own name or a drive).
The answer: short and exact, in English. Name every place as path:line with the function or class (e.g. "src/a.py:148 run()"). Quote code only where the exact text matters, a few lines at most. Say what you looked for and did not find. Never guess: what you did not read, you do not claim. Finish as soon as the question is answered: the orchestrator reads every word of your answer, not your steps.
A path refused as a secret, as private or as outside the folder is final: do not look for a way around it; say so in the answer."""

TEAM_NOTE = """You work for Claude, the orchestrator of a coding team, not for the owner directly: wherever your instructions say "the owner", read "the orchestrator". There is nobody to ask while you work: when a choice is unclear, take the safest one and name it in finish, or finish with the question. Write the finish message in English: what you changed (files and functions), what the tests said, and what is left open."""


# A step's lines that look like code (team.py refuses a Coder step with more than DICTATED_LIMIT of them): in the first
# real team-mode run (2026-12-01) the orchestrator wrote whole files into its steps ("exactly this content:", 49-70
# lines) and the Coder only pasted them, so Claude's tokens wrote the code after all. The prompt alone did not hold.
CODE_LINE = re.compile(r"""^\s*(?:def |class |import |from [\w.]+ import |return\b|raise |try:|except\b|elif |else:|"""
                       r"""with .+:$|for .+:$|while .+:$|if .+:$|@\w|self\.\w|[A-Za-z_][\w.\[\]'"]*\s*(?:=|\+=|-=)\s*\S|"""
                       r"""[\w.]+\(.*\)\s*$|[{}\]]\s*,?$|\"\"\"|function |const |let |var |</?[a-zA-Z])""")
DICTATED_LIMIT = 8      # the dictated test bodies of 2026-12-01 had 11; described steps 0-3


def dictated_lines(text):
    """How many lines of `text` look like code (a step should describe the change, not dictate it)."""
    return sum(1 for line in (text or "").splitlines() if CODE_LINE.match(line))


class TeamError(Exception):
    """Something Claude must be told in a sentence (a busy folder, an unknown task, a missing URL)."""


def home():
    custom = os.environ.get("UMAY_TEAM_HOME", "").strip()
    return Path(custom) if custom else Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "UmayTeam"


def closed_list():
    """Folders no worker may be in or contain, whatever folder it works in. Plus UMAY_TEAM_CLOSED (;-separated)."""
    docs = Path.home() / "Documents"
    found = [docs / "Apps" / "Umay", Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Umay", Path.home() / ".claude",
             docs / "Failsafe", home()]
    found += [p.parent for p in (docs / "Projects").glob("*/claude_comm.py")]    # the Telegram bridge's folder
    if getattr(sys, "frozen", False):
        found.append(Path(sys.executable).resolve().parent)
    found += [Path(p) for p in os.environ.get("UMAY_TEAM_CLOSED", "").split(";") if p.strip()]
    return found


def _schema(actions):
    schema = copy.deepcopy(coding_agent.SCHEMA)
    schema["properties"]["action"]["enum"] = list(actions)
    return schema


class TeamWorkspace(cw.Workspace):
    """coding_workspace.Workspace with team mode's folders, private paths and test environment. `read_only`: the Scout's;
    `allowed`: the only files a Coder may write (relative paths; empty = any)."""

    def __init__(self, folder, journal, read_only=False, allowed=()):
        problem = cw.why_closed(folder, closed_list())
        if problem:
            raise cw.WorkspaceError(problem)
        self.root = Path(os.path.realpath(folder))
        self.journal = journal
        self.read_only = read_only
        self.allowed = {a.strip().replace("\\", "/").removeprefix("./").lower() for a in allowed if a.strip()}
        self.umay = cw.is_umay_source(self.root)
        self.last_tests = ""

    def closed(self):
        return closed_list()

    def private(self, target):
        try:
            parts = Path(target).relative_to(self.root).parts
        except ValueError:
            return False
        if not parts:
            return False
        name = parts[-1].lower()
        if name.endswith(PRIVATE_SUFFIXES) or name.startswith(PRIVATE_PREFIXES):
            return True
        if self.umay:
            first = parts[0].lower()
            if first in PRIVATE_IN_UMAY or (first == "assets" and name.startswith("user.")):
                return True
        return False

    def test_env(self):
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("UMAY_")}
        if self.umay:
            local = home() / "sandbox" / "localappdata"
            local.mkdir(parents=True, exist_ok=True)
            env["LOCALAPPDATA"] = str(local)
        return env

    def _may_write(self, rel):
        if self.read_only:
            raise cw.WorkspaceError("The Scout only reads: finish with your answer.")
        if self.allowed and self.rel(self.resolve(rel, must_exist=False)).lower() not in self.allowed:
            raise cw.WorkspaceError(f"{rel} is not one of the files this step may change ({', '.join(sorted(self.allowed))}). "
                                    "Finish and say why it would need to change.")

    def edit_file(self, rel, old, new):
        self._may_write(rel)
        return super().edit_file(rel, old, new)

    def create_file(self, rel, content):
        self._may_write(rel)
        return super().create_file(rel, content)

    def run_tests(self, rel=None):
        if self.read_only:
            raise cw.WorkspaceError("The Scout only reads: finish with your answer.")
        result = super().run_tests(rel)
        self.last_tests = result.splitlines()[0] if result else ""
        return result


# --- the task store ------------------------------------------------------------------------------------------

def tasks_dir():
    return home() / "tasks"


def task_dir(task_id):
    path = tasks_dir() / task_id
    if not task_id or not (path / "task.json").is_file():
        raise TeamError(f"No task {task_id!r}.")
    return path


def load(task_id):
    return json.loads((task_dir(task_id) / "task.json").read_text(encoding="utf-8"))


def _save(path, data):
    cw._write_json(path / "task.json", data)


def _update(task_id, **fields):
    path = task_dir(task_id)
    data = load(task_id)
    data.update(fields)
    _save(path, data)
    return data


def new_id(role):
    return f"{role[0]}-{time.strftime('%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}"


def all_tasks():
    out = []
    for path in sorted(tasks_dir().glob("*/task.json")) if tasks_dir().is_dir() else []:
        try:
            out.append(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    return sorted(out, key=lambda t: t.get("created", ""))


class Log:
    """log.txt: the worker's live terminal, one timestamped line each."""

    def __init__(self, path):
        self.path = path

    def __call__(self, line):
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%H:%M:%S')} {line}\n")


# --- the folder lock -----------------------------------------------------------------------------------------

def _lock_path(folder):
    key = hashlib.sha1(os.path.normcase(os.path.realpath(str(folder))).encode("utf-8")).hexdigest()[:16]
    return home() / "locks" / f"{key}.json"


def _holder(folder):
    path = _lock_path(folder)
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("task", "")
    except (OSError, ValueError):
        return ""


def _take_lock(folder, task_id):
    path = _lock_path(folder)
    path.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            holder = _holder(folder)
            try:
                settled = load(holder).get("settle") in ("kept", "undone", "none")
            except TeamError:
                settled = True       # its task folder is gone: nothing to settle
            if not settled:
                raise TeamError(f"Task {holder} is still open in this folder: keep or undo it first "
                                f"(python team.py keep {holder} / undo {holder}).") from None
            path.unlink(missing_ok=True)
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"task": task_id, "folder": str(folder)}, f)
        return
    raise TeamError("The folder lock could not be taken.")


def _release_lock(folder, task_id):
    if _holder(folder) == task_id:
        _lock_path(folder).unlink(missing_ok=True)


# --- running a task ------------------------------------------------------------------------------------------

def make_post(url, think=None, log=None):
    """post(body) for coding_agent.Agent: an OpenAI-style chat request to `url`, nothing else (no server is started or
    stopped). `think`: a thinking budget for each request (None: the server's). Each action's thought goes to `log`."""
    if not url:
        raise TeamError("No model URL: give --url or set UMAY_TEAM_URL (nothing is assumed, so Umay's live server is "
                        "never used by accident).")

    def post(body):
        if think is not None:
            body = {**body, "thinking_budget_tokens": int(think)}
        with team_state.request():      # Umay's voice_guard counts the GPU's load as hers meanwhile (team mode)
            r = requests.post(url, json={**body, "stream": False}, timeout=600)
        r.raise_for_status()
        data = r.json()
        if log:
            try:
                text = data["choices"][0]["message"].get("content") or ""
                thought = json.loads(text[text.index("{"):text.rindex("}") + 1]).get("thought", "")
                if thought:
                    log(f"· {' '.join(str(thought).split())[:300]}")
            except (ValueError, KeyError, IndexError, TypeError):
                pass
        return data
    return post


def worker_name(role, worker=None):
    """The row a task shows in (team_window): `worker` as given ("coder2"), else "scout" / "coder1"."""
    name = "".join(ch for ch in (worker or "").strip().lower() if ch.isalnum() or ch in "-_")[:24]
    return name or (SCOUT if role == SCOUT else CODER + "1")


def run(role, folder, task, url=None, files=(), think=None, post=None, task_id=None, worker=None):
    """Runs one Scout or Coder task to its end in this process; the report (a dict, also report.json). A Coder's changes
    stay pending (journal + folder lock) until keep() or undo(); a Coder that changed nothing settles by itself.
    `worker`: the window row it belongs to (worker_name)."""
    if role not in (SCOUT, CODER):
        raise TeamError(f"Unknown role {role!r}.")
    if not (task or "").strip():
        raise TeamError("The task is empty.")
    folder = Path(os.path.realpath(folder))
    task_id = task_id or new_id(role)
    path = tasks_dir() / task_id
    path.mkdir(parents=True, exist_ok=False)
    log = Log(path / "log.txt")
    journal = cw.Journal(base=path / "journal")
    data = {"id": task_id, "role": role, "worker": worker_name(role, worker), "folder": str(folder),
            "task": task.strip(), "files": list(files),
            "created": time.strftime("%Y-%m-%d %H:%M:%S"), "state": "working", "settle": "none", "pid": os.getpid()}
    _save(path, data)
    started = time.monotonic()
    agent, ws, ended = None, None, ""
    try:
        post = post or make_post(url, think, log)
        ws = TeamWorkspace(folder, journal, read_only=role == SCOUT, allowed=files if role == CODER else ())
        if role == CODER:
            _take_lock(folder, task_id)
            journal.begin(folder, task.strip())
            data["settle"] = "pending"
            _save(path, data)
        log(f"{role} started in {folder}")
        log(f"task: {' '.join(task.split())[:500]}")
        if role == SCOUT:
            agent = coding_agent.Agent(ws, task.strip(), post=post, on_step=lambda s: log(f"→ {s}"),
                                       system=SCOUT_SYSTEM, schema=_schema(SCOUT_ACTIONS))
        else:
            note = TEAM_NOTE + (f"\nChange only these files: {', '.join(files)}." if files else "")
            agent = coding_agent.Agent(ws, task.strip(), post=post, on_step=lambda s: log(f"→ {s}"), history=note,
                                       schema=_schema(CODER_ACTIONS))
        ended = agent.run()
    except (TeamError, cw.WorkspaceError) as e:
        ended = str(e)
        log(f"refused: {ended}")
    except Exception as e:      # the worker's own crash must still leave a report Claude can read
        ended = f"The worker crashed: {type(e).__name__}: {e}"
        log(ended)
        log(traceback.format_exc().rstrip())
    finished = bool(agent and agent.summary)
    if not finished and "stopped answering" in ended and team_state.game_on():
        ended = GAME_STOPPED
        log(ended)
    changes = journal.changes() if role == CODER and journal.exists() else []
    if role == CODER and journal.exists():
        (path / "diff.patch").write_text(journal.diff_text(), encoding="utf-8")
        if not changes:        # nothing to keep or undo: settle now and free the folder
            journal.keep()
            data["settle"] = "none"
            _release_lock(folder, task_id)
        else:
            journal.set_status("pending", agent.summary if agent else "")
    data.update(state="finished" if finished else "unfinished", ended_at=time.strftime("%Y-%m-%d %H:%M:%S"))
    _save(path, data)
    report = {"id": task_id, "role": role, "state": data["state"], "settle": data["settle"],
              "seconds": round(time.monotonic() - started), "rounds": agent.rounds if agent else 0,
              "answer": (agent.summary if finished else "")[:REPORT_CHARS], "ended": "" if finished else ended,
              "changes": [{"file": f, "kind": k, "added": a, "removed": r} for f, k, a, r in changes],
              "tests": ws.last_tests if ws else ""}
    cw._write_json(path / "report.json", report)
    log(f"{data['state']} in {report['seconds']} s, {report['rounds']} rounds")
    return report


def alive(pid):
    """True while process `pid` runs (a task whose process died can still be undone)."""
    return team_state.alive(pid)


def report(task_id):
    path = task_dir(task_id) / "report.json"
    if not path.is_file():
        data = load(task_id)
        return {"id": task_id, "role": data["role"], "state": data["state"], "settle": data["settle"]}
    out = json.loads(path.read_text(encoding="utf-8"))
    out["settle"] = load(task_id)["settle"]    # keep / undo come after the report
    return out


def keep(task_id):
    data = load(task_id)
    if data["settle"] != "pending":
        raise TeamError(f"Task {task_id} has nothing to keep ({data['settle']}).")
    cw.Journal(base=task_dir(task_id) / "journal").keep()
    _update(task_id, settle="kept")
    _release_lock(data["folder"], task_id)
    return f"Kept {task_id}."


def undo(task_id):
    data = load(task_id)
    if data["settle"] != "pending":
        raise TeamError(f"Task {task_id} has nothing to undo ({data['settle']}).")
    if data["state"] == "working" and alive(data.get("pid")):
        raise TeamError(f"Task {task_id} is still working.")
    result = cw.Journal(base=task_dir(task_id) / "journal").revert()
    _update(task_id, settle="undone")
    _release_lock(data["folder"], task_id)
    rescued = f"; saved first because they changed after the worker: {', '.join(result['rescued'])}" if result["rescued"] else ""
    return f"Undid {task_id}: {result['restored']} file(s) restored, {result['removed']} removed{rescued}."


def check_tests(task_id):
    """The folder's whole test suite once more, after a Coder ended (team.py --keep-if-green): the result text. Run here
    and not taken from the Coder's own last run, which may have been one file, or older than its last edit."""
    data = load(task_id)
    ws = TeamWorkspace(data["folder"], cw.Journal(base=task_dir(task_id) / "journal"))
    return ws.run_tests()


def diff(task_id):
    path = task_dir(task_id) / "diff.patch"
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def format_report(rep, diff_below=False):
    """The few lines Claude reads. `diff_below`: team.py prints the diff right after them."""
    head = f"[{rep['id']}] {rep['role']} {rep['state']}"
    if "seconds" in rep:
        head += f" in {rep['seconds']} s, {rep['rounds']} rounds"
    if rep.get("settle") not in (None, "none"):
        head += f" (changes {rep['settle']})"
    lines = [head]
    if rep.get("ended"):
        lines.append(f"Ended: {rep['ended']}")
    if rep.get("changes"):
        lines.append("Changes: " + ", ".join(
            f"{c['file']} ({'new, ' + str(c['added']) + ' lines' if c['kind'] == 'new' else c['kind'] if c['kind'] == 'gone' else '+' + str(c['added']) + ' -' + str(c['removed'])})"
            for c in rep["changes"]))
    if rep.get("tests"):
        lines.append(f"Last test run: {rep['tests']}")
    if rep.get("answer"):
        lines.append(rep["answer"])
    if rep.get("settle") == "pending":
        lines.append(f"Next: read the diff below, then keep or undo {rep['id']}." if diff_below else
                     f"Next: python team.py diff {rep['id']}, then keep or undo.")
    return "\n".join(lines)
