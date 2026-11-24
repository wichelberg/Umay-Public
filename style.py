"""Umay's style list (plan item 38, the owner's go 2026-11-24): what the owner told her about how to talk or behave,
in their own words, becomes part of her prompt only once they approve it. Nothing changes on its own.

- Capture: each finished conversation log is read once (catch_up, from memory_cortex's learner loop; the first run
  reads all the old ones; a log that grew is read again). Each owner line that looks like feedback (GATE, a cheap
  regex: 40 of 3001 owner lines, 2026-11-24) is asked of the NPU's decision model: lasting feedback on how she talks
  or behaves, or a one-off request ("say hi to my friends")? (ASK_LASTING). A yes is worded as one short rule by the
  local memory model (never a cloud model: these are the owner's words) and kept as a candidate with the words it
  came from. Only the owner's own lines count (memory_cortex.owner_speaks): never Umay's.
- Traits (trait.py, "/kisilik <word>"): behaviours Umay worked out from reading about a personality word the owner gave
  are candidates too (source "trait:<word>", a strength 1-3). Web text reaches the prompt only through the owner's Keep,
  like everything here. They have their own weekly slot (TRAIT_PROPOSE, mildest first) and their own cap, so they never
  push out the owner's own rules, and while any is approved the two FIXED rules head their block.
- Proposal: once a week (companion._style, not in quiet hours or a game) up to PROPOSE candidates go to Telegram,
  each with Keep / No buttons; "/tarz öner" sends them now. A rejected rule is never proposed again, and a candidate that says
  the same as an approved or rejected one (EMBED_SAME) is dropped.
- Use: the approved rules (at most MAX_RULES) are a short block of her system prompt (layer(): ai_assistant's
  _system_prompt, so the companion's persona too). /tarz on Telegram lists them, "/tarz sil 2" or "/tarz sil hepsi"
  removes them. personality.md is never written: it is also the owner's Telegram persona for Claude.

File: %LOCALAPPDATA%\\Umay\\style.json. UMAY_STYLE=off: no capture, no proposal, no prompt block.
"""
import json
import os
import re
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

import numpy as np

import paths

PROPOSE = 3                 # candidates a week
PROPOSE_DAYS = 7
ASKED_DAYS = 2              # a proposal nobody answered comes again with the next ones after this
TRAIT_PROPOSE = 2           # trait behaviours a week, on top of PROPOSE
MAX_RULES = 8
MAX_TRAIT_RULES = 8
MAX_CHARS = 600             # of the prompt block
TRAIT_CHARS = 900           # of the trait block, the FIXED rules not counted
LINE_CHARS = 400            # a longer owner line is a task or a paste, not feedback
LASTING = 0.72              # d3's yes for ASK_LASTING: 2026-11-24, 40 gate hits: lasting feedback 0.73-0.95, one-offs 0.60 and under
EMBED_SAME = 0.82           # memory_cortex: reworded 0.81-0.92, related 0.65-0.71
SETTLED_SECONDS = 15 * 60   # like memory_cortex: a log unchanged this long is a finished conversation
_lock = threading.Lock()

# A line that may be feedback on how she talks: "you" with a talking word, "don't / stop ..." with one, "I liked the
# way you ...", "too long", or the Turkish ones. Wide on purpose: d3 decides.
GATE = re.compile(
    r"\b(?:you|your|you're|youre|umay)\b[^.?!]{0,60}\b(?:talk|talking|speak|speaking|say|saying|answer|answers|"
    r"answering|reply|replies|replying|respond|response|responses|sound|sounding|tone|voice|call me|calling me|"
    r"joke|joking|tease|teasing|emoji|emojis|long|longer|short|shorter|brief|formal|polite|rude|repeat|repeating|"
    r"apologi[sz]e|sorry|explain|ramble|rambling|wordy|verbose|robotic|cheesy|dramatic|enthusiastic)\b|"
    r"\b(?:don'?t|do not|stop|never|please)\b[^.?!]{0,30}\b(?:call me|calling me|say|saying|talk|talking|tease|"
    r"teasing|joke|joking|apologi[sz]ing|repeat|repeating|use emojis?)\b|"
    r"\bi (?:like|liked|love|loved|hate|hated|prefer|enjoy|don'?t like)\b[^.?!]{0,40}\b(?:how|when|the way) you\b|"
    r"\b(?:too|so|very) (?:long|wordy|formal|robotic|cheesy|dramatic|short)\b|"
    r"\bböyle (?:konuş|deme|yapma)|\bkısa (?:cevap|tut|konuş)|\buzun (?:cevap|konuşma)|\bsevdim\b|\bbeğendim\b|"
    r"\bhoşuma gitti\b|\bbana [^.?!]{0,20} deme\b",
    re.IGNORECASE)
ASK_LASTING = ("The state is a line the owner said to Umay, their desktop assistant, and what Umay had said just "
               "before it. Is the owner telling Umay how she should talk or behave from now on (a lasting "
               "preference about her replies: their length, tone, words, jokes, what to call them, when to stay "
               "quiet), and not asking her to do or say one thing now, nor asking a question?")
RULE_PROMPT = ("The owner said this to Umay, their desktop assistant, about how she talks or behaves.\n"
               "What Umay had said just before: {before}\nThe owner: {said}\n\n"
               "Write it as one short rule for Umay, in English, under 20 words, as the owner meant it from now on. "
               "It must make sense on its own months later: say when it applies, unless always (e.g. \"When the "
               "owner asks for news, give three headlines, no more.\"). The decision model already found it is about "
               "how she should talk or behave: read it that way. Give an empty rule only when it plainly asks for "
               "one thing now and nothing more.")
# 2026-11-24, the first wording ("starting with a verb") gave "Just say bye." for "you don't have to answer each time".
# "meaning" first: asked for the rule alone, the same line gave a different rule each run, once the wrong way round.
RULE_SCHEMA = {"type": "object", "properties": {
    "meaning": {"type": "string", "description": "What the owner wants from Umay from now on, in one plain sentence"},
    "rule": {"type": "string"}}, "required": ["meaning", "rule"]}
# Already a rule of the code: the English-only reply (ai_assistant.LANGUAGE_RULE). Feedback rules only: a trait
# behaviour such as "use precise, unemotional language" is not about which language.
ALREADY = re.compile(r"\benglish\b|\bturkish\b|\blanguage\b", re.IGNORECASE)
# The owner's choice (2026-11-24): whatever personality she takes on, she stays honest with them; the rest is the
# personality's. These head the trait block.
FIXED = ("Always tell the truth about what you did, found or can do; never make up a result.",
         "Never lie to or deceive the owner, whatever the personality.")
REMOVE_WORDS = ("sil", "remove", "delete")
PROPOSE_WORDS = ("öner", "oner", "propose", "suggest")


def enabled():
    return os.environ.get("UMAY_STYLE", "on").strip().lower() not in ("off", "0", "false", "no")


def _path():
    return paths.voice_home().parent / "style.json"


def load():
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(data):
    try:
        _path().parent.mkdir(parents=True, exist_ok=True)
        _path().write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass
    _cache["mtime"] = None   # two writes in one clock tick keep the same mtime: layer() would miss the second


def _rules(data):
    return data.setdefault("rules", [])


def is_trait(r):
    return str(r.get("source", "")).startswith("trait:")


# --- capture ----------------------------------------------------------------------------------------------------

def _owner(line):
    import memory_cortex
    return memory_cortex.owner_speaks(line)


def _words(line):
    """The owner's words without the speaker ("🎤: ", "Name (Telegram): ")."""
    return line.split(":", 1)[1].strip() if ":" in line else line.strip()


def feedback_lines(text):
    """[(the owner's words, what Umay said just before)] for each owner line through GATE."""
    out, before = [], ""
    for line in text.splitlines():
        if _owner(line):
            said = _words(line)
            if len(said) <= LINE_CHARS and GATE.search(said):
                out.append((said, before))
        elif line.startswith("Umay:"):
            before = _words(line)[:300]
    return out


def lasting(said, before, decide=None):
    """d3's P(yes) that the line is lasting feedback on how she talks (ASK_LASTING). Raises what npu raises."""
    if decide is None:
        import npu
        decide = npu.decide
    state = f"What Umay said just before: {before or '(nothing)'}\nThe owner: {said}"
    answer = decide(state, {"lasting": {"type": "noul", "instructions": ASK_LASTING}}).get("lasting") or {}
    p = answer.get("noul")
    return float(p) if isinstance(p, (int, float)) else 0.0


def _rule(said, before, ask):
    out = ask(RULE_PROMPT.format(said=said, before=before or "(nothing)"), RULE_SCHEMA) or {}
    rule = " ".join(str(out.get("rule") or "").split()).strip(" \"'")
    return rule[:160] if len(rule.split()) >= 2 else ""


def _same(vec, others):
    return any(o is not None and float(np.dot(vec, o)) >= EMBED_SAME for o in others)


def add(rule, said, source, embed=None, now=None, strength=None):
    """Keeps `rule` as a candidate; "seen" grows when the same one comes again. None when it is dropped (already a
    rule of the code, or the same as an approved or rejected one), else the candidate. `strength` (1 mild - 3
    strong) is a trait behaviour's."""
    if not rule or (ALREADY.search(rule) and not source.startswith("trait:")):
        return None
    with _lock:
        data = load()
        rules = _rules(data)
        low = rule.lower()
        same = [r for r in rules if r["rule"].lower() == low]
        if not same and embed is not None and rules:
            try:
                vecs = embed([rule] + [r["rule"] for r in rules])
                same = [r for r, v in zip(rules, vecs[1:]) if _same(vecs[0], [v])]
            except Exception:
                pass
        if same:
            first = same[0]
            if first["status"] in ("waiting", "asked"):
                first["seen"] = first.get("seen", 1) + 1
                first["said"] = said[:300]
                _save(data)
                return first
            return None
        item = {"id": uuid.uuid4().hex[:8], "rule": rule, "said": said[:300], "source": source,
                "at": datetime.fromtimestamp(now or time.time()).isoformat(timespec="minutes"),
                "status": "waiting", "seen": 1}
        if strength is not None:
            item["strength"] = strength
        rules.append(item)
        _save(data)
        return item


def learn(text, source, ask, decide=None, embed=None, log=print):
    """The candidates one conversation leaves. Raises when a model doesn't answer (2026-11-24: the busy server gave no
    "choices" twice): then nothing of this conversation is kept and catch_up reads it again later."""
    found = []
    for said, before in feedback_lines(text):
        p = lasting(said, before, decide)
        if p >= LASTING:
            found.append((said, p, _rule(said, before, ask)))
    kept = []
    for said, p, rule in found:
        item = add(rule, said, source, embed)
        log(f"style: {source}: {said[:80]!r} -> {rule!r} ({p:.2f}){'' if item else ', dropped'}")
        if item:
            kept.append(item)
    return kept


def catch_up(folder, ask, decide=None, embed=None, can_run=lambda: True, log=print, now=time.time):
    """Reads each conversation log not read yet, or grown since, once it has settled (SETTLED_SECONDS unchanged);
    the first run reads all the old ones (~1 min: only the GATE's lines cost a model call). memory_cortex's learner
    calls it every round. A model that doesn't answer stops it there: that log is read again next round. How many
    candidates it found (one heard again counts)."""
    if not enabled():
        return 0
    read = load().get("read") or {}
    n = 0
    for path in sorted(Path(folder).glob("*.txt")):
        if not can_run():
            break
        try:
            size, mtime = path.stat().st_size, path.stat().st_mtime
        except OSError:
            continue
        if read.get(path.name) == size or now() - mtime < SETTLED_SECONDS:
            continue
        try:
            n += len(learn(path.read_text(encoding="utf-8", errors="replace"), path.name, ask, decide, embed, log))
        except Exception as e:
            log(f"style: {path.name} waits for the next round: {type(e).__name__}: {str(e)[:120]}")
            break
        with _lock:
            data = load()
            data.setdefault("read", {})[path.name] = size
            _save(data)
    return n


# --- proposals --------------------------------------------------------------------------------------------------

def _asked_long_ago(r, now):
    try:
        return now - datetime.fromisoformat(r.get("asked_at", "")).timestamp() >= ASKED_DAYS * 86400
    except ValueError:
        return True


def to_propose(now=None, n=PROPOSE, everything=False, traits=TRAIT_PROPOSE):
    """The next candidates: up to `n` of the owner's feedback (heard most first) and up to `traits` trait behaviours
    (mildest first, so a personality comes on slowly). A proposal asked less than ASKED_DAYS ago waits, unless
    `everything` (/tarz öner: its buttons may be gone after a restart)."""
    now = now or time.time()
    rules = [r for r in _rules(load()) if r["status"] == "waiting"
             or (r["status"] == "asked" and (everything or _asked_long_ago(r, now)))]
    own = sorted((r for r in rules if not is_trait(r)), key=lambda r: (-r.get("seen", 1), r.get("at", "")))[:n]
    trait = sorted((r for r in rules if is_trait(r)), key=lambda r: (r.get("strength", 2), r.get("at", "")))[:traits]
    return own + trait


def due(now=None):
    """A week since the last proposals and something to propose."""
    if not enabled():
        return False
    now = now or time.time()
    last = load().get("last_proposed")
    try:
        long_ago = now - datetime.fromisoformat(last).timestamp() >= PROPOSE_DAYS * 86400 if last else True
    except ValueError:
        long_ago = True
    return long_ago and bool(to_propose(now))


def question(item):
    if is_trait(item):
        return (f"Umay: from my reading about \"{item['source'][6:]}\", should I take this on?\n\"{item['rule']}\"\n"
                f"(what I read: \"{item['said']}\")")
    return (f"Umay: should I keep this as a rule for how I talk to you?\n\"{item['rule']}\"\n"
            f"(from what you said: \"{item['said']}\")")


def mark_asked(ids, now=None):
    stamp = datetime.fromtimestamp(now or time.time()).isoformat(timespec="minutes")
    with _lock:
        data = load()
        for r in _rules(data):
            if r["id"] in ids:
                r.update(status="asked", asked_at=stamp)
        data["last_proposed"] = stamp
        _save(data)


def answer(rule_id, keep):
    """The owner's button: approved or rejected (a rejected one is never proposed again). The rule, or None."""
    with _lock:
        data = load()
        for r in _rules(data):
            if r["id"] == rule_id:
                r["status"] = "approved" if keep else "rejected"
                r["decided"] = datetime.now().isoformat(timespec="minutes")
                _save(data)
                return r
    return None


# --- use --------------------------------------------------------------------------------------------------------

_cache = {"mtime": None, "block": ""}


def approved(traits=False):
    """The approved feedback rules (the newest MAX_RULES), or with `traits` the approved trait behaviours."""
    kept = [r for r in _rules(load()) if r["status"] == "approved" and is_trait(r) == traits]
    return kept[-(MAX_TRAIT_RULES if traits else MAX_RULES):]


def _trait_block():
    lines = [f"- {r['rule']}" for r in approved(traits=True)]
    if not lines:
        return ""
    body = "\n".join(lines)
    if len(body) > TRAIT_CHARS:
        body = body[:TRAIT_CHARS].rsplit("\n", 1)[0]
    return ("A personality you are taking on (the owner approved each line). Honesty with the owner comes first and "
            "never gives way:\n"
            + "\n".join(f"- {f}" for f in FIXED) + "\nThe personality:\n" + body)


def layer():
    """The prompt block of the approved rules ("" when none or off), read again only when the file changed: it
    stays the same from one request to the next, so the server's prompt cache holds."""
    if not enabled():
        return ""
    try:
        mtime = _path().stat().st_mtime
    except OSError:
        return ""
    if mtime != _cache["mtime"]:
        lines = [f"- {r['rule']}" for r in approved()]
        block = ("How the owner asked you to talk (they approved each of these; keep to them):\n" + "\n".join(lines)
                 if lines else "")[:MAX_CHARS]
        _cache.update(mtime=mtime, block="\n\n".join(filter(None, [block, _trait_block()])))
    return _cache["block"]


def listing():
    rules = _rules(load())
    kept = [r for r in rules if r["status"] == "approved"]
    waiting = [r for r in rules if r["status"] in ("waiting", "asked")]
    if not kept and not waiting:
        return "My style list is empty: nothing you said about how I talk has come up yet."
    parts = []
    if kept:
        parts.append("How I talk (you approved these):\n" + "\n".join(
            f"{i}. {r['rule']}" + (f" (from {r['source'][6:]})" if is_trait(r) else "") for i, r in enumerate(kept, 1)))
    else:
        parts.append("No approved rules yet.")
    if waiting:
        parts.append(f"{len(waiting)} waiting to be proposed. /tarz öner sends them now.")
    parts.append("Remove one: /tarz sil 2 (or /tarz sil hepsi).")
    return "\n\n".join(parts)


def forget(which):
    """Removes approved rule number `which` (as /tarz lists them), or all; it becomes rejected, never proposed again."""
    with _lock:
        data = load()
        kept = [r for r in _rules(data) if r["status"] == "approved"]
        text = str(which or "").strip().lower()
        if text in ("all", "hepsi", "tümü", "tumu"):
            for r in kept:
                r["status"] = "rejected"
            _save(data)
            return f"Removed all {len(kept)}: I talk as before."
        if text.isdigit() and 1 <= int(text) <= len(kept):
            gone = kept[int(text) - 1]
            gone["status"] = "rejected"
            _save(data)
            return f"Removed: \"{gone['rule']}\"."
    return "Which one? Give its number from /tarz, or 'hepsi'."


def drop_source(source):
    """/kisilik sil: the candidates of `source` go, its approved ones become rejected. How many were approved."""
    with _lock:
        data = load()
        rules = _rules(data)
        n = 0
        for r in rules:
            if r.get("source") == source and r["status"] == "approved":
                r["status"] = "rejected"
                n += 1
        data["rules"] = [r for r in rules if not (r.get("source") == source and r["status"] in ("waiting", "asked"))]
        _save(data)
        return n


def command(text):
    """/tarz [sil N | öner]: (what to do, its argument), or None when `text` isn't the command."""
    words = (text or "").split()
    if not words or words[0].lower() not in ("/tarz", "/style"):
        return None
    if len(words) >= 2 and words[1].lower() in REMOVE_WORDS:
        return "remove", (words[2] if len(words) >= 3 else "")
    if len(words) >= 2 and words[1].lower() in PROPOSE_WORDS:
        return "propose", ""
    return "list", ""
