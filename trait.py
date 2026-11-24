"""Personality words (the owner's idea, 2026-11-24): "/kisilik <word>" (say "/kisilik Stoic") makes Umay read up on how
such a person talks, thinks and reacts, slowly, while the owner is away, and turn what she read into concrete behaviours
the owner approves one by one. Nothing reaches her prompt without their Keep.

1. Reading: one research round a day (study_next, from memory_cortex's learner loop, only when the owner is away, never in
   a game, never next to another research job), each round one ANGLE of the word: research.py's quiet local job (gpt-oss on
   the CPU and the keyless search, claims kept only with a quote found in the page; source "trait", stops when the owner
   comes back). Its findings come back to learn_round, not into the memory.
2. Behaviours: the same local model turns a round's findings into at most PER_ROUND short rules for Umay, each with a
   strength (1 mild - 3 strong). No code filter on what a behaviour says (the owner, 2026-11-24: an uncensored model
   with a word filter makes no sense; their Keep is the filter). The one line kept: she stays honest with the owner,
   and style.FIXED states it in the prompt whatever the personality.
3. Proposal and use: the behaviours are style.py candidates (source "trait:<word>"), proposed with Keep / No on Telegram,
   up to style.TRAIT_PROPOSE a week, mildest first; only approved ones join her prompt, under the two fixed rules.

Commands: /kisilik (or /kişilik, /trait): what she is studying and what was approved; /kisilik <word>: a new word;
/kisilik sil [word]: forgets one word (or all) with everything it brought, and stops its reading; /kisilik öner: the
proposals now. Data: the "traits" list in style.json. UMAY_TRAITS=off: no reading (approved behaviours stay until removed).
"""
import os
import time
from datetime import datetime

import style

ANGLES = ("How does a person with a {w} personality talk: tone, word choice, how direct, humour?",
          "How does a person with a {w} personality think, decide and give advice?",
          "How does a person with a {w} personality react to praise, criticism, setbacks and conflict?")
ROUND_GAP = 20 * 3600         # a round a day, roughly
TRY_GAP = 30 * 60             # a round that could not start (planner busy) is not tried again at once
PER_ROUND = 4
MAX_WORD = 40
BEHAVIOUR_SCHEMA = {"type": "object", "required": ["behaviours"], "properties": {"behaviours": {
    "type": "array", "maxItems": PER_ROUND, "items": {
        "type": "object", "required": ["based_on", "behaviour", "strength"], "properties": {
            "based_on": {"type": "string"},
            "behaviour": {"type": "string"},
            "strength": {"type": "integer", "enum": [1, 2, 3]}}}}}}
BEHAVIOUR_SYSTEM = (
    "You help a desktop assistant called Umay take on a personality trait the owner chose, little by little. From the "
    "research findings given, write up to 4 behaviours Umay can show when she talks to the owner. Each is one instruction "
    "to Umay, under 20 words, concrete enough to follow in a reply: her tone, words, views, how she reacts, or the advice "
    "she gives the owner for dealing with other people. Write the trait as it really is, dark sides too; do not soften "
    "it. based_on: the finding it comes from, copied. strength: 1 a mild touch, 2 clear, 3 strong. The one limit: she "
    "never lies to or deceives the owner. If the findings say nothing about how such a person behaves, give none.")
REMOVE_WORDS = ("sil", "remove", "delete", "forget")
PROPOSE_WORDS = ("öner", "oner", "propose", "suggest")
NAMES = ("/kisilik", "/kişilik", "/trait", "/personality")


def enabled():
    return os.environ.get("UMAY_TRAITS", "on").strip().lower() not in ("off", "0", "false", "no")


def _log(text):
    import memory_cortex
    memory_cortex._log(f"trait: {text}")


def traits(data=None):
    return (data if data is not None else style.load()).setdefault("traits", [])


def _find(data, word):
    return next((t for t in traits(data) if t["word"].lower() == word.lower()), None)


def _stamp(now=None):
    return datetime.fromtimestamp(now or time.time()).isoformat(timespec="minutes")


def _ago(stamp, now):
    try:
        return now - datetime.fromisoformat(stamp).timestamp()
    except (TypeError, ValueError, OSError):
        return float("inf")


# --- the commands -----------------------------------------------------------------------------------------------

def add(word, now=None):
    word = " ".join(str(word or "").split()).strip(" \"'.")
    if not word or len(word) > MAX_WORD or len(word.split()) > 4:
        return "Give me one personality word or a short phrase, dear: /kisilik Stoic"
    with style._lock:
        data = style.load()
        if _find(data, word):
            return f"I'm already on \"{word}\". /kisilik shows how far I got."
        traits(data).append({"word": word, "added": _stamp(now), "rounds": [], "status": "learning"})
        style._save(data)
    return (f"All right: I'll read up on \"{word}\" while you're away, one round a day ({len(ANGLES)} in all: how such a "
            f"person talks, thinks and reacts). Then I'll propose what I'd take on, up to {style.TRAIT_PROPOSE} a week, "
            f"mildest first, with Keep / No: nothing changes without your yes. One thing never changes: I stay honest "
            f"with you.")


def remove(word=""):
    """Forgets one word (or all) with every behaviour it brought, and stops its reading if it runs."""
    import research
    word = str(word or "").strip(" \"'")
    with style._lock:
        data = style.load()
        every = traits(data)
        gone = every if word.lower() in ("", "all", "hepsi", "tümü", "tumu") else [t for t in every if
                                                                                 t["word"].lower() == word.lower()]
        if not gone:
            return f"I'm not studying \"{word}\". /kisilik lists the words."
        data["traits"] = [t for t in every if t not in gone]
        style._save(data)
    approved = sum(style.drop_source(f"trait:{t['word']}") for t in gone)
    if research._job.get("source") == "trait" and research.topic_running():
        research.stop()
    names = ", ".join(f"\"{t['word']}\"" for t in gone)
    return f"Forgot {names}" + (f" and the {approved} behaviour(s) you had kept." if approved else ".")


def listing():
    data = style.load()
    every = traits(data)
    if not every:
        return "I'm not taking on any personality now. Give me one: /kisilik <word>"
    rules = style._rules(data)
    parts = []
    for t in every:
        source = f"trait:{t['word']}"
        kept = [r for r in rules if r.get("source") == source and r["status"] == "approved"]
        waiting = sum(1 for r in rules if r.get("source") == source and r["status"] in ("waiting", "asked"))
        done = len(t["rounds"])
        head = (f"\"{t['word']}\": read {done} of {len(ANGLES)} rounds" if done < len(ANGLES)
                else f"\"{t['word']}\": reading done")
        lines = [f"{head}, {len(kept)} kept, {waiting} waiting to be proposed."]
        lines += [f"- {r['rule']}" for r in kept]
        parts.append("\n".join(lines))
    parts.append("Always, whatever the personality: I stay honest with you.\n"
                 "/kisilik öner sends proposals now; /kisilik sil <word> forgets one (/tarz sil N removes one behaviour).")
    return "\n\n".join(parts)


def command(text):
    """The reply to /kisilik [sil [word] | öner | <word>], or None when `text` isn't the command."""
    words = (text or "").split()
    if not words or words[0].lower() not in NAMES:
        return None
    if len(words) == 1:
        return listing()
    if words[1].lower() in REMOVE_WORDS:
        return remove(" ".join(words[2:]))
    if words[1].lower() in PROPOSE_WORDS:
        import companion
        return companion.propose_style()
    return add(" ".join(words[1:]))


# --- reading ----------------------------------------------------------------------------------------------------

def next_round(now=None, data=None):
    """(the word, the angle's number) to read next, or None: the oldest word that has a round left, a day after its last."""
    now = now or time.time()
    for t in traits(data):
        if t.get("status") != "learning" or len(t["rounds"]) >= len(ANGLES):
            continue
        last = t["rounds"][-1]["at"] if t["rounds"] else None
        if last is None or _ago(last, now) >= ROUND_GAP:
            return t["word"], len(t["rounds"])
    return None


def study_next(away, now=None, start=None, ready=None):
    """Starts the next round's quiet research when the owner is away and nothing else is being researched. The word, or
    None. `start` and `ready` are research.start and "the local planner can answer" (tests give their own)."""
    if not enabled() or not away:
        return None
    import research
    import llama_server
    import planner_server
    ready = ready or (lambda: planner_server.available() and not llama_server.hold["on"])
    now = now or time.time()
    data = style.load()
    if research.status() or _ago(data.get("trait_try_at"), now) < TRY_GAP:
        return None
    found = next_round(now, data)
    if not found or not ready():
        return None
    word, angle = found
    with style._lock:
        data = style.load()
        data["trait_try_at"] = _stamp(now)
        style._save(data)
    (start or research.start)(ANGLES[angle].format(w=word), source="trait", extra={"trait": word, "angle": angle})
    _log(f"started round {angle + 1} of {word!r}")
    return word


def _findings_text(findings):
    lines = []
    for item in findings:
        for g in item.get("groups") or []:
            lines.append(f"- {g['claim']}")
    return "\n".join(lines)[:6000]


def behaviours(word, findings, ask=None):
    """[(behaviour, strength, based_on)] from one round's findings. Raises what the planner raises."""
    text = _findings_text(findings)
    if not text:
        return []
    if ask is None:
        import planner_server
        ask = lambda prompt: planner_server.ask_json(prompt, BEHAVIOUR_SCHEMA, system=BEHAVIOUR_SYSTEM, max_tokens=1500,
                                                     timeout=300)
    answer = ask(f"The trait: {word}\n\nFindings:\n{text}\n\nWrite the behaviours now.") or {}
    out = []
    for item in (answer.get("behaviours") or [])[:PER_ROUND]:
        rule = " ".join(str(item.get("behaviour") or "").split()).strip(" \"'")
        based = " ".join(str(item.get("based_on") or "").split())[:200]
        strength = item.get("strength") if item.get("strength") in (1, 2, 3) else 2
        if len(rule.split()) < 3 or len(rule) > 200:
            continue
        out.append((rule, strength, based))
    return out


def learn_round(job, findings, ask=None, embed=None, now=None):
    """research.py's call when a trait round is done: its behaviours become style candidates and the round is noted.
    How many candidates were kept."""
    word, angle = job.get("trait"), job.get("angle")
    with style._lock:
        if not word or not _find(style.load(), word):
            return 0         # forgotten (/kisilik sil) while it was read
    if embed is None:
        import memory_cortex
        embed = memory_cortex.embed
    found = behaviours(word, findings, ask)
    kept = [item for rule, strength, based in found
            if (item := style.add(rule, based or f"reading about {word}", f"trait:{word}", embed, now, strength))]
    with style._lock:
        data = style.load()
        t = _find(data, word)
        if t is None:
            return len(kept)
        t["rounds"].append({"angle": angle, "at": _stamp(now), "found": len(found), "kept": len(kept),
                            "report": job.get("report", "")})
        finished = len(t["rounds"]) >= len(ANGLES)
        if finished:
            t["status"] = "done"
        style._save(data)
    _log(f"{word}: round {len(t['rounds'])} gave {len(found)} behaviour(s), {len(kept)} new")
    if finished:
        waiting = sum(1 for r in style._rules(style.load()) if r.get("source") == f"trait:{word}"
                      and r["status"] in ("waiting", "asked"))
        _tell(f"I finished reading about \"{word}\": {waiting} behaviour(s) to propose, mildest first, up to "
              f"{style.TRAIT_PROPOSE} a week. /kisilik öner sends them now.")
    return len(kept)


def _tell(text):
    try:
        import research
        research._tell(text)
    except Exception:
        pass
