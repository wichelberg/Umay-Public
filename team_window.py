"""Team mode's window (the owner's design, 2026-12-01), start and logic. The Qt view is team_window_qt.py; this module
holds what can be tested without a screen and starts the view with a clean environment.

  python team_window.py [--folder F] [--coders N] [--url U] [--no-telegram] [--command "..."] [--snapshot out.png]

The owner's sketch, black throughout:
- Left: Claude's terminal, a real Claude Code session (claude.exe in a pseudo-terminal, xterm.js on screen; an
  interactive session, not `claude -p` or the SDK). It is started in `--folder` with ORCHESTRATOR_PROMPT appended
  (--append-system-prompt-file), so it knows how to use team.py.
- Middle and right: one cell per worker (scout, coder1..N, and any other worker a task names), each cell = the answer
  the worker gave Claude (its report) beside its live terminal (log.txt). One column up to three cells, two above that.
  A click on a pane opens it over the whole window; Esc closes it.
- Bottom: a plain cmd terminal in the project folder (not admin). Its buttons open an admin PowerShell / cmd: a pane
  that floats or snaps to a window edge if the window runs as admin, else a separate admin window (UAC) tied to the Team window (moves with it). No sudo.

It only reads team_core's task folders: it starts no model server and touches no port. Until team mode's switch
(step 3) a team run needs Umay closed and a server of its own (docs/pitfalls.md, the voice_guard row).
Environment: the window and Claude get this one without PyInstaller's leftovers (_PYI_*, TCL/TK_LIBRARY, PATH entries
inside an _MEI folder: a shell Umay started has them, and Qt would load her bundled DLLs); Claude also gets no UMAY_*
(a test suite run from it would reach the live model), and UMAY_TEAM_URL only when --url gives one.
"""
import argparse
import codecs
import json
import os
import shlex
import shutil
import sys
from pathlib import Path

import team_core

HERE = Path(__file__).resolve().parent
UI_DIR = HERE / "team_ui"
PASTE_START, PASTE_END = "\x1b[200~", "\x1b[201~"
MAX_TASKS = 300            # newest task.json files read per refresh
# Not inherited by Claude's terminal: Umay's settings, and the markers of a Claude Code session the window may have
# been started from (CLAUDE_CODE_CHILD_SESSION made the first real run say "Transcript saving is off", 2026-12-01).
CHILD_DROP = ("UMAY_", "CLAUDECODE", "CLAUDE_CODE_", "CLAUDE_AGENT_SDK", "CLAUDE_PID", "CLAUDE_EFFORT")

ORCHESTRATOR_PROMPT = """# Team mode: you are the orchestrator

You run inside the owner's Team window. The owner talks only to you, by typing in your terminal. Umay's local model works for you; you plan, hand out steps, review, and keep or undo. The point is to spend as few of your own tokens as possible: let the workers read and write, read their short reports.

Commands (run from any folder; TEAM is `python "{team}"`):
- Scout: `TEAM scout --folder <project> "question"`: it reads the project and answers with path:line. Ask the Scout first; do not cat or read the project's files yourself. Read a file yourself only to check a Scout's claim or a diff.
- Coder: `TEAM code --folder <project> --files a.py,b.py --keep-if-green --task-file - <<'EOF'` ... `EOF`: it makes one change. With --keep-if-green the whole test suite runs after it and a green change is kept for you; a red or unfinished one stays pending. The report ends with the diff: read it there. Always pass a step on stdin like this (a quoted heredoc): on the command line the shell strips the quotes inside text ("apple" arrived as apple).
- How to write a step: say WHAT and WHERE, never the code. Name the files, the functions or classes, the behaviour wanted, signatures, names and messages that must be exact, edge cases, and test cases as input -> expected output (the worker cannot run Python to work values out; it can only read, search, edit and run the tests), and which test to run. Do NOT write the implementation or whole test bodies: the Coder writes the code, that is the point of the team. A step that dictates more than a few lines of code is refused by team.py. A good step is usually under 15 lines of plain text. One step at a time.
- A Scout question can also go on stdin (`--task-file -`) when it holds quotes.
- After a Coder: read its report and the diff under it (`TEAM diff ID` only when the diff was cut). Kept but wrong: send a fix step. Pending: `TEAM keep ID` or `TEAM undo ID` (and send a corrected step); you can chain it with the next step in one command. Only one writing task per folder at a time: settle it before the next.
- Every call of yours re-reads your whole context, so use few calls: one step per feature, tests included, when it fits in about 15 lines; do not run the tests yourself (the suite's result is in the report); do not re-read files the diff already showed you.
- `TEAM list`, `TEAM log ID`, `TEAM report ID` show what ran.
- Parallel Coders (`--worker coder2`, ...) only in different folders.

Rules:
- If a step fails twice, split it into smaller steps (still described, not dictated). Write code yourself only when the owner tells you to, and then with your own edit tools, not inside a step.
- {server}
- The window shows every worker's report and live terminal to the owner, so do not paste them back; say what you decided.
- {telegram}
- Keep your replies to the owner short.
- Say who did the work. The owner watches whether you write code yourself, so name the worker for what it did: "the Coder added item_count()", "the Scout found it in cart.py:40". Use "I" only for your own part: the plan, the steps, reading the diff, keep or undo. Never "I added / wrote / fixed" for a worker's change. End your final reply with one line in this form: "Who did what: Coder: <what>. Scout: <what>. Me: <what>."
"""


def worker_of(task):
    return task.get("worker") or team_core.worker_name(task.get("role", ""), None)


def cells(tasks, coders=1):
    """[(worker, newest task or None)] for the window: scout, coder1..N, then any other worker the tasks name, in the
    order they first appear. `tasks` oldest first (team_core.all_tasks)."""
    names = [team_core.SCOUT] + [f"{team_core.CODER}{i}" for i in range(1, max(1, coders) + 1)]
    newest = {}
    for task in tasks:
        name = worker_of(task)
        if name not in names:
            names.append(name)
        newest[name] = task
    return [(name, newest.get(name)) for name in names]


def columns(count):
    return 1 if count <= 3 else 2


def header_text(worker, task):
    if task is None:
        return f"{worker} · idle"
    state = {"working": "working", "finished": "done", "unfinished": "stopped"}.get(task.get("state"), task.get("state", ""))
    settle = task.get("settle")
    tail = f" · changes {settle}" if settle in ("pending", "kept", "undone") else ""
    return f"{worker} · {state}{tail} · {task.get('id', '')}"


def answer_text(task, report=None):
    """The left pane of a cell: what the worker gave Claude."""
    if task is None:
        return "(no task yet)"
    asked = f"Task:\n{task.get('task', '')}"
    if task.get("state") == "working" or not report:
        return f"Working...\n\n{asked}"
    return f"{team_core.format_report(report)}\n\n{asked}"


def read_report(task):
    try:
        return team_core.report(task["id"])
    except (team_core.TeamError, OSError, ValueError, KeyError):
        return None


class LogTail:
    """The new text of a worker's log.txt since the last read; starts over when the worker moves to another task."""

    def __init__(self):
        self.path, self.offset = None, 0
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")   # a letter cut between two reads stays whole

    def read(self, path):
        """(text, reset): reset is True when this is a different file than last time (the pane is cleared first)."""
        reset = path != self.path
        if reset:
            self.path, self.offset = path, 0
            self.decoder.reset()
        if path is None:
            return "", reset
        try:
            with open(path, "rb") as f:
                f.seek(self.offset)
                data = f.read()
        except OSError:
            return "", reset
        self.offset += len(data)
        return self.decoder.decode(data), reset


def log_path(task):
    return None if task is None else team_core.tasks_dir() / task["id"] / "log.txt"


def paste(text):
    """The owner's text as a bracketed paste (Claude Code takes it as typed text, new lines included; the Enter that
    sends it goes separately, after it)."""
    return PASTE_START + text.replace("\r\n", "\n").replace(PASTE_END, "") + PASTE_END


def clean_env(base, child=False, url=None):
    """`base` without PyInstaller's leftovers; `child` (Claude's terminal): without UMAY_* too, UMAY_TEAM_URL = url."""
    env = {k: v for k, v in base.items()
           if not k.upper().startswith("_PYI_") and k.upper() not in ("TCL_LIBRARY", "TK_LIBRARY")}
    for key in [k for k in env if k.upper() == "PATH"]:
        env[key] = os.pathsep.join(p for p in env[key].split(os.pathsep) if "_MEI" not in p)
    if child:
        env = {k: v for k, v in env.items() if not k.upper().startswith(CHILD_DROP)}
        if url:
            env["UMAY_TEAM_URL"] = url
    return env


def claude_exe():
    found = shutil.which("claude")
    if found:
        return found
    local = Path.home() / ".local" / "bin" / "claude.exe"
    return str(local) if local.is_file() else ""


SERVER_ALONE = ("The model's address is UMAY_TEAM_URL. If it is empty, tell the owner the team's model is not running; "
                "never guess one, and never use port 52627 while Umay runs (her game guard stops that server).")
SERVER_LENT = ("The model's address is UMAY_TEAM_URL: Umay's own big model, lent to the team while team mode is on (her "
               "replies come from the NPU meanwhile). Use only that address. If a worker reports that a game took the "
               "GPU, tell the owner and wait: the game comes first, by the owner's choice.")


# The orchestrator's Telegram line. On by default (the owner's choice, 2026-12-01: team mode is how they open every
# project now, so its Claude must reach them on Telegram); --no-telegram when another session already waits on the bot.
TELEGRAM_ON = ("Telegram: when the owner is away, reach them through claude_comm as the global CLAUDE.md says (ask / wait in "
               "the background), and ask the same question in this window too. Only one session may wait on the bot at a "
               "time: two listeners lose the owner's messages.")
TELEGRAM_OFF = ("Telegram: this window is your channel. Do not start claude_comm ask / wait / send in this session (it is a "
                "denied tool here, the window was started with --no-telegram): another session owns the Telegram bot, and "
                "two listeners on one bot lose the owner's messages.")


def prompt_file(umay=False, telegram=True):
    """ORCHESTRATOR_PROMPT on the disk (team home), with this team.py's path filled in. `umay`: the window was opened
    by Umay's team mode (team_mode.py), so the server in UMAY_TEAM_URL is hers, lent to the team. `telegram`: whether
    the session may use the Telegram bridge (claude_command denies it otherwise)."""
    path = team_core.home() / "orchestrator_prompt.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    text = (ORCHESTRATOR_PROMPT.replace("{team}", str(HERE / "team.py"))
            .replace("{server}", SERVER_LENT if umay else SERVER_ALONE)
            .replace("{telegram}", TELEGRAM_ON if telegram else TELEGRAM_OFF))
    path.write_text(text, encoding="utf-8")
    return path


# The orchestrator's session is slim (owner's choice after the token comparison of 2026-12-01,
# development/model_tests/TEAM_TOKEN_COMPARISON.md): every call re-reads the session's base context, 48k tokens with the
# default tools and the owner's MCP servers, 12k with these. Edit / Write stay for when the owner tells it to write code.
SLIM_FLAGS = ("--tools", "Bash,Read,Edit,Write", "--strict-mcp-config")
# No advisor in the orchestrator (the owner's choice): one advisor call re-sends the whole conversation to a second Opus,
# ~52k uncached tokens. A file, not inline JSON: Windows' quoting broke the JSON on claude's command line.
SETTINGS = {"advisorModel": ""}


def settings_file():
    path = team_core.home() / "orchestrator_settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(SETTINGS), encoding="utf-8")
    return path


def comm_scripts():
    """The Telegram bridge (claude_comm.py) wherever it is in Documents\\Projects (no folder name in the code)."""
    return sorted((Path.home() / "Documents" / "Projects").glob("*/claude_comm.py"))


def claude_command(telegram=True, umay=False):
    """claude.exe with the orchestrator's role: one short line pointing at prompt_file() (an inline flag; the -file
    form is not in claude's own option list, so it is not relied on). The Telegram bridge is open by default (TELEGRAM_ON);
    with `telegram` False it is a denied tool in this session, for when another session already listens on the bot."""
    exe = claude_exe()
    if not exe:
        raise SystemExit("claude.exe was not found (PATH or ~/.local/bin).")
    prompt = prompt_file(umay, telegram)
    role = (f"You are the orchestrator of the owner's Team window. Before anything else, read {prompt.as_posix()} "
            "and follow it for the whole session.")
    command = [exe, "--append-system-prompt", role, *SLIM_FLAGS, "--settings", str(settings_file())]
    if not telegram:
        for script in comm_scripts():
            command += ["--disallowed-tools", f"Bash(python {script.as_posix()}:*)", f"Bash(python {script.as_posix()} *)"]
    return command


def recent_tasks():
    return team_core.all_tasks()[-MAX_TASKS:]


def main(argv=None):
    parser = argparse.ArgumentParser(prog="team_window.py", description="Team mode's window.")
    parser.add_argument("--folder", default=os.getcwd(), help="where Claude's session starts")
    parser.add_argument("--coders", type=int, default=1)
    parser.add_argument("--url", default="", help="the team's model, given to Claude as UMAY_TEAM_URL")
    parser.add_argument("--command", default="", help="run this in the left terminal instead of Claude (tests)")
    parser.add_argument("--snapshot", default="", help="save the window as a PNG after a few seconds and quit")
    parser.add_argument("--type", default="", help="send this to Claude's terminal as if typed, once Claude is up (tests)")
    parser.add_argument("--no-telegram", dest="telegram", action="store_false",
                        help="deny this Claude the Telegram bridge (when another session already listens on the bot)")
    parser.add_argument("--umay", action="store_true", help="opened by Umay's team mode: --url is her server, lent")
    args = parser.parse_args(argv)
    env = clean_env(dict(os.environ))
    os.environ.clear()
    os.environ.update(env)
    command = ([p.strip('"') for p in shlex.split(args.command, posix=False)] if args.command
               else claude_command(args.telegram, args.umay))
    import team_window_qt       # Qt only now, with the clean PATH
    return team_window_qt.run(command, folder=args.folder, coders=args.coders,
                              child_env=clean_env(env, child=True, url=args.url), snapshot=args.snapshot,
                              type_text=args.type.replace("\\n", "\n"))


if __name__ == "__main__":
    sys.exit(main())
