"""Team mode's command line, for the orchestrating Claude Code session (team_core.py does the work):

  python team.py scout --folder F "question"         a Scout reads F and answers (changes nothing)
  python team.py code  --folder F [--files a.py,b.py] "step"   a Coder makes the change; it stays pending; the report
                                                      ends with its diff; --keep-if-green runs the whole test suite
                                                      after it and keeps the change when the suite passes
  python team.py keep ID | undo ID                    settle a Coder's change (frees the folder)
  python team.py diff ID | log ID | report ID         what it changed, its live terminal, its answer again
  python team.py list                                 every task, newest last
  --worker coder2                                     the window row a task shows in (default: scout / coder1)

scout / code block until the worker ends and print its short report; the task text may come from --task-file (UTF-8)
instead, "-" = stdin (a quoted heredoc keeps the quotes in code that a command line would strip). The model URL is --url or UMAY_TEAM_URL (no default: Umay's live server is never used by accident); --think
(or UMAY_TEAM_THINK) is a thinking budget for each request, DEFAULT_THINK when neither is given. Exit code: 0
finished, 1 unfinished or refused, 2 bad use.
"""
import argparse
import os
import sys
from pathlib import Path

import team_core

DEFAULT_THINK = 256    # what coding mode sent Bonsai 2.5 when it scored 10/10 on coding_spike (UMAY_CODING_THINK_BUDGET)
DIFF_LINES = 150       # the receipt task's module + tests diff was ~140 lines


def _task_text(args):
    """The task: --task-file (a UTF-8 file, or "-" = stdin, read as UTF-8 whatever the console's code page), else
    the words after the options."""
    if args.task_file == "-":
        return sys.stdin.buffer.read().decode("utf-8", "replace")
    if args.task_file:
        return Path(args.task_file).read_text(encoding="utf-8")
    return " ".join(args.task or [])


def inline_diff(patch, task_id):
    """The Coder's diff in the same output (one call less for Claude, 2026-12-01 token comparison), cut at DIFF_LINES."""
    lines = patch.splitlines()
    shown = "\n".join(lines[:DIFF_LINES])
    more = f"\n... {len(lines) - DIFF_LINES} more lines: python team.py diff {task_id}" if len(lines) > DIFF_LINES else ""
    return f"--- diff {task_id} ---\n{shown}{more}"


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    parser = argparse.ArgumentParser(prog="team.py", description="Team mode: Claude orchestrates, Umay's model works.")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("scout", "code"):
        p = sub.add_parser(name)
        p.add_argument("--folder", required=True)
        p.add_argument("--url", default=os.environ.get("UMAY_TEAM_URL", ""))
        p.add_argument("--think", type=int, default=None)
        p.add_argument("--task-file")
        p.add_argument("--worker", default="", help="the window row: scout, coder1, coder2, ... (default by role)")
        if name == "code":
            p.add_argument("--files", default="", help="comma-separated: the only files this step may change")
            p.add_argument("--keep-if-green", action="store_true",
                           help="run the whole test suite after the Coder and keep its change when it passes")
        p.add_argument("task", nargs="*")
    for name in ("keep", "undo", "diff", "log", "report"):
        sub.add_parser(name).add_argument("id")
    sub.add_parser("list")
    args = parser.parse_args(argv)

    try:
        if args.command in ("scout", "code"):
            think = args.think
            if think is None:
                raw = os.environ.get("UMAY_TEAM_THINK", "").strip()
                think = int(raw) if raw.isdigit() else DEFAULT_THINK
            if not args.url:
                raise team_core.TeamError("No model URL: give --url or set UMAY_TEAM_URL.")
            files = [f.strip() for f in getattr(args, "files", "").split(",") if f.strip()]
            role = team_core.SCOUT if args.command == "scout" else team_core.CODER
            text = _task_text(args)
            dictated = team_core.dictated_lines(text) if role == team_core.CODER else 0
            if dictated > team_core.DICTATED_LIMIT:
                raise team_core.TeamError(
                    f"Refused: this step dictates the code ({dictated} lines look like code, the limit is "
                    f"{team_core.DICTATED_LIMIT}). Describe what to change and where (files, functions, behaviour, "
                    "exact names and messages, test cases as input -> expected output) and let the Coder write it. "
                    "If the owner told you to write it yourself, use your own edit tools instead of a step.")
            rep = team_core.run(role, args.folder, text, url=args.url, files=files, think=think, worker=args.worker)
            extra = []
            patch = team_core.diff(rep["id"]) if role == team_core.CODER and rep.get("settle") == "pending" else ""
            if patch and getattr(args, "keep_if_green", False) and rep["state"] == "finished":
                head = (team_core.check_tests(rep["id"]) or "").splitlines()[:1]
                head = head[0] if head else "no test run"
                extra.append(f"Whole test suite after the Coder: {head}")
                if head.startswith("Tests passed") and "only" not in head:
                    extra.append(team_core.keep(rep["id"]) + " (the suite is green). If the diff below is wrong, send a fix step.")
                    rep["settle"] = "kept"
            print(team_core.format_report(rep, diff_below=bool(patch)))
            for line in extra:
                print(line)
            if patch:
                print(inline_diff(patch, rep["id"]))
            return 0 if rep["state"] == "finished" else 1
        if args.command == "keep":
            print(team_core.keep(args.id))
        elif args.command == "undo":
            print(team_core.undo(args.id))
        elif args.command == "diff":
            print(team_core.diff(args.id) or "(no changes)")
        elif args.command == "log":
            path = team_core.task_dir(args.id) / "log.txt"
            print(path.read_text(encoding="utf-8") if path.is_file() else "(no log)")
        elif args.command == "report":
            print(team_core.format_report(team_core.report(args.id)))
        elif args.command == "list":
            for t in team_core.all_tasks():
                print(f"{t['id']}  {t['role']:<5}  {t['state']:<10}  {t['settle']:<7}  {Path(t['folder']).name}: "
                      f"{' '.join(t['task'].split())[:70]}")
        return 0
    except team_core.TeamError as e:
        print(f"team: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
