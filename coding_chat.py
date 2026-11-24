"""Coding mode's conversation (the owner, 2026-11-24): every task and the coding model's answer, kept per project folder
so the owner can scroll back in the window and the next task knows what was said before, instead of starting from zero.
Pure Python, no UI; coding_mode.py owns one Chat for the folder in use and the window only shows `view()`.

- On the disk: %LOCALAPPDATA%\\Umay\\coding\\chats\\<folder hash>.json, one file per folder. "New chat" clears it (the last
  one stays as <hash>.prev.json). A turn is the task, the model's finish message (or why it ended), the files it changed
  and what the owner did with them (waiting / kept / undone). The per-round tool traffic is not kept: it never fits.
- To the model: `context()` goes inside the task's user message (coding_agent), never as a message of its own, so the
  system prompt the server has cached stays the same. It is the summary of older turns plus the newer turns whole, and it
  never passes BUDGET_TOKENS (the window is 12k tokens and a task needs most of it): the oldest turns drop out of the
  prompt (not out of the view) when they would.
- Summary, like Claude Code's: after a task ends (never during one), when the turns not yet summarized pass the budget,
  the older ones are folded into the summary by the coding model itself (`summarize`, local only: the owner's privacy
  rule keeps memory-like text off the cloud) and the last KEEP_TURNS stay whole. If the model can't (a game, an error),
  nothing is lost on the disk: the prompt just drops the oldest turns as above. The view keeps every turn and marks
  where the summary ends.
"""
import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path

import coding_workspace as cw

BUDGET_TOKENS = 2000        # the conversation's share of the 12k window (system ~600, a task's rounds need the rest)
KEEP_TURNS = 3              # the newest turns stay whole when older ones are summarized
SUMMARY_TOKENS = 800        # the summary's answer (~450) plus coding's thinking budget (256)
TURN_CHARS = 1600           # one answer's cut in the prompt (the view has it whole)
VIEW_TURNS = 150            # the newest turns the window gets
MAX_TURNS = 500             # the oldest go from the disk beyond this
CHARS_PER_TOKEN = 3.2
THINK = re.compile(r"<think>.*?</think>", re.S)

SUMMARY_SYSTEM = """You keep the memory of a coding conversation between the owner and a coding agent in one project folder.
Write a short summary (at most 12 lines) of the conversation you are given: what the owner asked, what was answered, what was changed in which files and whether the owner kept or undid it, decisions and open points. Keep file, function and class names exact. Write in the language the owner used. No preamble: only the summary."""

_lock = threading.RLock()


def tokens(text):
    return int(len(text) / CHARS_PER_TOKEN)


def chats_dir():
    return cw.home() / "chats"


def _key(folder):
    return hashlib.sha1(os.path.normcase(os.path.realpath(str(folder))).encode("utf-8")).hexdigest()[:16]


def _turn_text(t, cut=TURN_CHARS):
    answer = (t.get("answer") or "").strip()
    if len(answer) > cut:
        answer = answer[:cut] + " ...(cut)"
    line = f"Owner: {t.get('task', '').strip()}\nYou: {answer or '(no answer: the task was still running)'}"
    files = t.get("files") or []
    if files:
        what = {"kept": "the owner kept it", "undone": "the owner UNDID it, the files are back as before",
                "waiting": "the owner has not kept or undone it yet"}.get(t.get("outcome"), "")
        line += f"\n[changed: {', '.join(files)}" + (f"; {what}" if what else "") + "]"
    return line


class Chat:
    def __init__(self, folder):
        self.folder = str(folder)
        self.file = chats_dir() / f"{_key(folder)}.json"

    # --- the file ----------------------------------------------------------------------------------------------

    def load(self):
        with _lock:
            try:
                data = json.loads(self.file.read_text(encoding="utf-8"))
                if isinstance(data.get("turns"), list):
                    data.setdefault("summary", "")
                    data.setdefault("summarized", 0)
                    return data
            except (OSError, ValueError, AttributeError):
                pass
            return {"folder": self.folder, "summary": "", "summarized": 0, "turns": []}

    def _save(self, data):
        extra = len(data["turns"]) - MAX_TURNS
        if extra > 0:
            data["turns"] = data["turns"][extra:]
            data["summarized"] = max(0, data["summarized"] - extra)
        cw._write_json(self.file, data)

    # --- turns -------------------------------------------------------------------------------------------------

    def add(self, task):
        """A task starts: its turn is shown at once, with no answer yet."""
        with _lock:
            data = self.load()
            data["turns"].append({"task": task, "answer": "", "files": [], "outcome": "", "running": True,
                                  "at": time.strftime("%Y-%m-%d %H:%M")})
            self._save(data)

    def finish(self, answer, files=()):
        """The task ended: its answer, and the files it changed (then waiting for the owner's tick or cross)."""
        with _lock:
            data = self.load()
            if not data["turns"]:
                return
            t = data["turns"][-1]
            t.update(answer=(answer or "").strip(), files=list(files), running=False,
                     outcome="waiting" if files else "")
            self._save(data)

    def settle(self, outcome):
        """The owner's tick ("kept") or cross ("undone") on the last turn that changed files."""
        with _lock:
            data = self.load()
            for t in reversed(data["turns"]):
                if t.get("outcome") == "waiting":
                    t["outcome"] = outcome
                    self._save(data)
                    return

    def interrupted(self):
        """Umay ended mid-task: the turn still running says so."""
        with _lock:
            data = self.load()
            if data["turns"] and data["turns"][-1].get("running"):
                data["turns"][-1].update(running=False, answer="(interrupted: Umay ended before the task finished)")
                self._save(data)

    def clear(self):
        """New chat. The last conversation stays once as <hash>.prev.json."""
        with _lock:
            if self.file.is_file():
                try:
                    os.replace(self.file, self.file.with_suffix(".prev.json"))
                except OSError:
                    self.file.unlink(missing_ok=True)

    # --- to the model ------------------------------------------------------------------------------------------

    def context(self, budget=BUDGET_TOKENS):
        """The conversation so far for the next task's message ("" when there is none), never over `budget` tokens."""
        data = self.load()
        turns = [t for t in data["turns"][data["summarized"]:] if not t.get("running")]
        head = "Earlier in this conversation (the files may have changed since: read before you edit):"
        summary = f"Summary of the older part: {data['summary'].strip()}" if data["summary"].strip() else ""
        parts = [_turn_text(t) for t in turns]
        while parts and tokens("\n\n".join([head, summary, *parts])) > budget:
            parts.pop(0)                         # the oldest leave the prompt first (the view keeps them)
        if not parts and not summary:
            return ""
        return "\n\n".join(p for p in [head, summary, *parts] if p)

    def needs_summary(self, budget=BUDGET_TOKENS):
        data = self.load()
        turns = [t for t in data["turns"][data["summarized"]:] if not t.get("running")]
        if len(turns) <= KEEP_TURNS:
            return False
        text = "\n\n".join([data["summary"], *(_turn_text(t) for t in turns)])
        return tokens(text) > budget

    def compact(self, summarize):
        """Folds the older turns into the summary with summarize(text) -> str. Returns True when it did. A failure
        (summarize raises or gives nothing) leaves the file as it was; context() still keeps to the budget."""
        if not self.needs_summary():
            return False
        data = self.load()
        upto = len(data["turns"]) - KEEP_TURNS
        older = data["turns"][data["summarized"]:upto]
        text = ((f"Summary so far:\n{data['summary'].strip()}\n\n" if data["summary"].strip() else "")
                + "Newer turns:\n\n" + "\n\n".join(_turn_text(t, cut=2400) for t in older))
        try:
            summary = (summarize(text) or "").strip()
        except Exception as e:  # noqa: BLE001 - the prompt falls back to dropping the oldest turns
            print(f"Coding chat: summary failed: {type(e).__name__}: {e}")
            return False
        if not summary:
            return False
        with _lock:
            fresh = self.load()
            fresh["summary"] = summary[:3000]
            fresh["summarized"] = max(fresh["summarized"], upto)
            self._save(fresh)
        return True

    # --- to the window -----------------------------------------------------------------------------------------

    def view(self):
        """{"turns": the newest VIEW_TURNS, "summarized": how many of them the summary covers (a marker goes after
        them), "hidden": older turns not sent}."""
        data = self.load()
        turns = data["turns"]
        hidden = max(0, len(turns) - VIEW_TURNS)
        return {"turns": turns[hidden:], "summarized": max(0, data["summarized"] - hidden), "hidden": hidden,
                "summary": data["summary"]}


def summarize_with_model(text):
    """The coding model writes the summary (coding_server: local; never the cloud planner)."""
    import coding_server
    r = coding_server.post_chat({"messages": [{"role": "system", "content": SUMMARY_SYSTEM},
                                              {"role": "user", "content": text}],
                                 "max_tokens": SUMMARY_TOKENS, "temperature": 0.2}, timeout=300)
    r.raise_for_status()
    content = r.json()["choices"][0]["message"].get("content") or ""
    return THINK.sub("", content).strip()
