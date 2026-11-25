"""What the watchers saw reaches the owner (the owner, 2026-11-21): a transfer that finished (transfer_watch.py),
later a notification, a mail or a page that changed. One way in for all of them: report(fact, source, asked).

How important it is decides how it goes out, through the companion (companion.tell, kind "watch"):
- "urgent": at the PC aloud (or written), away a WhatsApp call, at night too (the owner: "waking me is good, so I
  miss nothing"). A missed call is tried once more after companion.RETRY_MINUTES, then it goes to Telegram.
  /sessiz on Telegram (companion.mute) turns the calls into Telegram messages until the morning.
- "important": at the PC aloud, away Telegram.
- "notable": at the PC aloud, away dropped (the companion's rule since 2026-11-04).

What the owner asked for ("tell me when it's done") is always urgent. Anything else is judged by a local model:
the NPU's decision model gives P(the owner wants to be called for it) (UMAY_WATCH_CALL_GATE, 0.8: urgent;
UMAY_WATCH_GATE, 0.5: important; below: notable); without the NPU the local model picks one of the three levels
(memory_cortex.ask). Never a cloud model: the owner's rule for these watchers is that nothing leaves the PC, so this
module imports no heavy_model and the text it judges goes nowhere else. A judge that fails: "important" (Telegram
when away, never a call made on a guess).

With the companion off, everything goes to Telegram (pc_tools.fallback_notify). Every event, its level and why is a
line of %LOCALAPPDATA%\\Umay\\watch.log (the owner can look up in the morning why she called).
"""
import json
import os
import re
import threading
import time
from datetime import datetime

import paths

LEVELS = ("notable", "important", "urgent")
CALL_GATE = 0.8
TELL_GATE = 0.5
WATCH_ASK = ("Something happened on the owner's PC or in their accounts while they may be away (the text). Is it "
             "important enough to phone them about right now, even at night, so they don't miss it? Yes for what "
             "needs them soon or that they would hate to learn late (a deadline, a security alert, money, an "
             "answer someone is waiting for, a job they started that finished or failed). No for routine "
             "updates, newsletters, ads and anything that can wait until they look.")
LEVEL_PROMPT = (WATCH_ASK + "\n\nText: {text}\n\nPick one:\n- call: phone them now\n- telegram: a message they "
                "read later\n- skip: not worth telling")
LEVEL_SCHEMA = {"type": "object", "properties": {"level": {"type": "string", "enum": ["call", "telegram", "skip"]}},
                "required": ["level"]}


def _log(text):
    try:
        with open(paths.voice_home().parent / "watch.log", "a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {text}\n")
    except OSError:
        pass


def _gate(name, default):
    try:
        return float(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


def _npu_judge(text):
    """P(yes) from the NPU's decision model; raises when it isn't there."""
    import npu
    if not npu.ready():
        raise RuntimeError("the NPU isn't up")
    answer = npu.decide(text, {"call": {"type": "noul", "instructions": WATCH_ASK}}, timeout=180).get("call") or {}
    if not isinstance(answer.get("noul"), (int, float)):
        raise ValueError(f"no answer: {answer}")
    return float(answer["noul"])


def _local_judge(text):
    """The level from the local model (memory_cortex.ask: a choice, the NPU first, else the local model)."""
    import memory_cortex
    return {"call": "urgent", "telegram": "important", "skip": "notable"}[
        memory_cortex.ask(LEVEL_PROMPT.format(text=text[:1500]), LEVEL_SCHEMA, timeout=120)["level"]]


def level_of(text, asked=False, npu_judge=None, local_judge=None):
    """(level, why) for an event's text. npu_judge(text) -> P(yes), local_judge(text) -> level (tests give theirs)."""
    if asked:
        return "urgent", "the owner asked to be told"
    try:
        p = (npu_judge or _npu_judge)(text)
        level = ("urgent" if p >= _gate("UMAY_WATCH_CALL_GATE", CALL_GATE)
                 else "important" if p >= _gate("UMAY_WATCH_GATE", TELL_GATE) else "notable")
        return level, f"decision model P={p:.2f}"
    except Exception as e:
        first = f"{type(e).__name__}: {str(e)[:80]}"
    try:
        level = (local_judge or _local_judge)(text)
        return (level if level in LEVELS else "important"), f"local model (decision model: {first})"
    except Exception as e:
        return "important", f"no judge ({first}; local: {type(e).__name__}: {str(e)[:80]})"


def report(fact, source, asked=False, tell=None, fallback=None, judge=None, skip_notable=False, away=None, ref=None):
    """Tells the owner `fact` (one plain English sentence) the way its importance says. Returns the level.
    skip_notable: a "notable" one isn't told at all, at the PC either (a mail: not every newsletter aloud).
    A "notable" one while the owner is away goes into the away digest (told in one go when they are back) instead
    of being dropped; an "important" one there is counted ("2 more I sent you on Telegram").
    ref: what the fact is about (a mail's UID), kept with a digest item so "open it" works once the digest is told.
    tell(fact, level, kind) / fallback(text) / judge(text, asked) -> (level, why) / away() -> bool: tests give theirs."""
    level, why = (judge or level_of)(fact, asked)
    is_away = (away or _away)()
    kept = level == "notable" and is_away
    _log(f"{source}: {level} ({why}){' kept for the digest' if kept else ' not told' if skip_notable and level == 'notable' else ''}: "
         f"{fact if source != 'gmail' else fact[:80] + '...'}")
    if kept:
        keep(fact, source, ref=ref)
        return level
    if level == "important" and is_away:
        keep(fact, source, told=True, ref=ref)
    if skip_notable and level == "notable":
        return level
    if tell is None:
        import companion
        tell = lambda f, lv, kind: companion.tell(f, level=lv, kind=kind)
    if not tell(fact, level, "watch"):
        if fallback is None:
            import pc_tools
            fallback = pc_tools.fallback_notify
        fallback(f"Umay: {fact}")
    return level


# --- the away digest (the owner, 2026-11-21: "do it") --------------------------------------------------------------
# While the owner is away, what the judge called "notable" used to be dropped. It is kept here and told once, short,
# when they are back at the PC: "While you were away: 3 mails (...), 5 Discord notifications, a watched page changed".
# The text is written by code from the facts (the companion then says it in her words, on the local model).

DIGEST_FILE = "away_digest.json"
DIGEST_HOURS = 24      # older items are left out
DIGEST_EXAMPLES = 3    # per kind
WATCH_SECONDS = 30
SOURCES = {"gmail": ("mail", "mails"), "notification": ("notification", "notifications"),
           "page": ("watched page change", "watched page changes"), "transfer": ("transfer", "transfers")}
_digest_lock = threading.Lock()


def _away():
    try:
        import companion
        import system_tools
        return system_tools.idle_seconds() >= companion.away_seconds()
    except Exception:
        return False


def _digest_path():
    return paths.voice_home().parent / DIGEST_FILE


def _load_digest():
    try:
        return json.loads(_digest_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def keep(fact, source, told=False, now=None, ref=None):
    """Into the away digest (a file: a restart doesn't lose it). told: it went to Telegram already (only counted)."""
    with _digest_lock:
        items = _load_digest()
        item = {"at": now or time.time(), "source": source, "fact": fact[:300], "told": told}
        if ref is not None:
            item["ref"] = ref
        items.append(item)
        try:
            _digest_path().write_text(json.dumps(items[-200:], ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass


def take(now=None):
    """The digest's items of the last DIGEST_HOURS, and the file emptied."""
    now = now or time.time()
    with _digest_lock:
        items = [i for i in _load_digest() if now - i.get("at", 0) < DIGEST_HOURS * 3600]
        try:
            _digest_path().unlink()
        except OSError:
            pass
    return items


def _short(fact):
    fact = re.sub(r"^(?:A new notification from |New mail from |\d+ new notifications from |The page )", "", fact)
    return fact if len(fact) <= 110 else fact[:110].rsplit(" ", 1)[0] + "..."


def digest_text(items):
    """One plain paragraph of what happened while the owner was away; "" when nothing."""
    quiet = [i for i in items if not i.get("told")]
    told = len(items) - len(quiet)
    if not quiet and not told:
        return ""
    parts = []
    for source in list(SOURCES) + sorted({i["source"] for i in quiet} - set(SOURCES)):
        group = [i for i in quiet if i["source"] == source]
        if not group:
            continue
        one, many = SOURCES.get(source, (source, source + "s"))
        examples = "; ".join(_short(i["fact"]) for i in group[:DIGEST_EXAMPLES])
        more = f"; and {len(group) - DIGEST_EXAMPLES} more" if len(group) > DIGEST_EXAMPLES else ""
        parts.append(f"{len(group)} {one if len(group) == 1 else many} ({examples}{more})")
    text = ("While you were away: " + ", ".join(parts) + ".") if parts else ""
    if told:
        text += f" {'Besides that, ' if parts else 'While you were away, '}{told} important " \
                f"{'one' if told == 1 else 'ones'} I sent you on Telegram."
    return text.strip()


def told_mail(items, remember=None):
    """The one mail a digest names becomes "it" from now on (gmail_tools' LAST_MINUTES start when it is told, not when
    it came: 2026-11-25 a mail kept at 20:57 and told at 21:37 was too old for "open the mail", and Umay looped on
    "let me list the mails first"). Two or more named mails: none, "it" would be a guess. Returns the UID or None."""
    refs = [i["ref"] for i in items if i.get("source") == "gmail" and not i.get("told") and i.get("ref") is not None]
    if len(refs) != 1:
        return None
    if remember is None:
        import gmail_tools
        remember = gmail_tools._remember
    remember(refs[0])
    return refs[0]


def _watch_return(tell=None, away=None, sleep=time.sleep, remember=None):
    """Tells the digest once the owner is back (away -> at the PC)."""
    was_away = (away or _away)()
    while True:
        sleep(WATCH_SECONDS)
        try:
            now_away = (away or _away)()
            if was_away and not now_away:
                items = take()
                text = digest_text(items)
                if text:
                    try:
                        told_mail(items, remember)
                    except Exception as e:
                        _log(f"digest mail ref: {type(e).__name__}: {e}")
                    _log(f"digest told: {text[:200]}")
                    if tell is None:
                        import companion
                        if not companion.tell(text, level="notable", kind="digest"):
                            import pc_tools
                            pc_tools.fallback_notify(f"Umay: {text}")
                    else:
                        tell(text)
            was_away = now_away
        except Exception as e:
            _log(f"digest: {type(e).__name__}: {e}")


def start():
    """The away digest's watch (main.py)."""
    threading.Thread(target=_watch_return, name="away-digest", daemon=True).start()
