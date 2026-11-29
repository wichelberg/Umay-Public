"""Tool choice by the NPU's decision model (npu.py, d3:mini): the tools nearest to the message by embedding,
then one choice among them and "none", with a probability.

SHADOW ONLY for now: nothing is run on its word. After the model has answered a message, shadow() asks d3 what
it would have called first and writes that next to what the model really called, to
%LOCALAPPDATA%\\Umay\\tool_shadow.jsonl. `python tool_pick.py review` sums it up. UMAY_TOOL_SHADOW=off stops it.

Why: on the test set (development/model_tests, 2026-11-10) d3:mini named the right first tool for 96% of the
commands (the 4b 86%) in ~2 s with 15 candidates, and its probability tells a doubtful choice from a sure one
(median 0.91 when right, 0.48 when wrong). The set's labels are one person's, so real messages are logged first.
A d3 model can't write a tool's arguments: those stay the talking model's job.

Since 2026-11-11 it also runs for real when UMAY_TOOL_CHOICE=npu (ai_assistant._picked_loop): choose() names the
next tool of a turn, first from the message alone, then from the message and what the tools called so far
answered, until it says none. Each of those choices is a line in tool_picks.jsonl (`python tool_pick.py picks`).
"""
import json
import os
import re
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import numpy as np

import npu
import task_plan

LOG_NAME = "tool_shadow.jsonl"
TOP = 15                # candidates d3 chooses among: all 71 took 5.6 s, 15 take 1.9 s, and lose nothing measured
DESCRIPTION_CHARS = 220
NONE = "none"
NONE_MEANS = ("No tool: the message is thanks, a goodbye, a remark, something the user tells about themselves, or a "
              "question the assistant can answer from what it knows.")
# Don't add to it: with "Not for the weather, the news, a price ...: those need a search." the weather question was
# still none (0.97) and two chat lines of 24 got a tool ("What are you talking about?" -> search_memory), 2026-11-11.
PICKS_NAME = "tool_picks.jsonl"
SHORT_WORDS = 5         # a message shorter than this ("yes please") is shortlisted with the line before it
QUERY_BEFORE = 300
RESULT_CHARS = 400      # of a tool's answer, in what d3 reads (d3:mini: 1.3 s at 1k tokens, 5.3 s at 4k)
ARGS_CHARS = 160
DONE_SHOWN = 4
# d3 calls a question about the world "none" ("What's the weather in <a city> tomorrow?": none at 0.97) and the model
# then makes the answer up. So a first "none" for a message that asks something gets one more yes/no (0.7 s).
# 2026-11-11: 0.64-0.98 for nine questions that need a search, 0.50 at most for 24 chat lines, 8 questions about the
# owner and 4 a model knows ("What is the capital of Australia?" 0.04).
SEARCH = "web_search"
LOOKUP = 0.6
ASK_LOOKUP = ("The state is a message a user sent to their desktop assistant. To answer it truthfully, does the "
              "assistant have to look something up on the web first: today's weather, the news, a price, a score, a "
              "release, what a person or company did lately, or another fact about the world it can't be sure of?")
# A polite request is a question too, wherever it stands: "Umay could you search ..." and "Shaun of the dead sounds
# solid. Could you find it online ..." missed the lookup question (2026-11-19, 2026-11-23).
ASKS = re.compile(r"\?|^\W*(?:umay\W+)?(?:what|why|who|whom|whose|when|where|which|how|is|are|was|were|do|does|did|"
                  r"has|have|can|could|will|would|should|tell me|explain|ne|neden|niye|kim|nerede|nas[ıi]l|ka[cç]|"
                  r"hangi)\b|\b(?:can|could|would|will)\s+you\b|\bm[ıiuü]\b", re.IGNORECASE)
# A message that plainly asks for a web search is one, whatever d3 says: "I want a free private link dear. Search the
# net for it." got none at 0.56 and the talker said it had no search tool (2026-11-23). 4 of 26 such messages in five
# days got none. Only for a first "none": a search of the files, the mail, YouTube or Spotify is d3's to name, and
# "let me look it up" is the owner doing it.
SEARCH_ASKED = re.compile(
    r"\b(?:search|google)\b(?!\s+(?:results?|history|bar|engine)\b)|\blook\s+(?:(?:it|this|that|them|these|those)\s+)?up\b|"
    r"\b(?:find|get|check|see)\b[^.?!]{0,40}\b(?:online|on\s+the\s+(?:net|web|internet))\b|"
    r"\b(?:on|in)\s+(?:the\s+)?(?:net|web|internet|reddit)\b|ara[sş]t[ıi]r|\binternet(?:te|ten)\b|\bgoogle'?la",
    re.IGNORECASE)
SEARCH_SELF = re.compile(r"\b(?:let me|i'?ll|i will|i'?m going to|i am going to)\s+(?:\w+\s+){0,2}"
                         r"(?:look|search|google|find|check)\b", re.IGNORECASE)
SEARCH_ELSEWHERE = re.compile(r"\b(?:inbox|gmail|outlook|memory|youtube|spotify)\b|\b(?:my|in|on|through|from|the)\s+"
                              r"(?:the\s+|my\s+|this\s+)?(?:files?|folders?|documents?|downloads|desktop|drive|pc|"
                              r"computer|e-?mails?|mails?|tabs?|playlists?)\b", re.IGNORECASE)


# "Could you do it again": d3 reads it alone, sees no action in it and says none (0.61, 2026-11-24 13:26, after a write_file
# the owner had missed while away); the talker then said "Done, dear. The file is on your desktop" with nothing written.
# Only doing words: "say that again" / "tekrar söyle" is a question for the talker.
AGAIN = re.compile(r"\b(?:do|try|run|make|redo)\b[^.?!]{0,20}\bagain\b|\bretry\b|\bredo\b|\bone more (?:time|try)\b|"
                   r"\b(?:tekrar|yeniden|bir\s+daha)\s+(?:dene|yap|et|olu[sş]tur|yaz|çalıştır)\w*", re.IGNORECASE)


def asks_again(text):
    """The owner's own message asks to do the last thing again (AGAIN); never a plan step's prompt."""
    return not text.startswith(task_plan.STEP_START) and bool(AGAIN.search(text))


# A question of fact gets a web search even when d3 says none (the owner, 2026-11-28: "where is Timbuktu?" was
# answered "Niger" from the model's head, it is in Mali; "I'd rather wait a little than learn something
# wrong"). d3 sends news and people to search but "general knowledge" straight to the model (22 searched / 90 not, to
# 2026-11-28). Not: questions about the owner, Umay or the PC, the time, chat, opinions, follow-ups to what was shown.
FACT_ASKED = re.compile(
    r"^\W*(?:(?:hey\s+)?umay\W+)?(?:who|what|when|where|which|whose|why|how\s+(?:many|much|long|far|old|big|tall|"
    r"high|deep|fast|often|large))\b|"
    r"^\W*(?:(?:hey\s+)?umay\W+)?(?:is|are|was|were|does|did|do|has|have|had)\b[^?]{3,}\?|"
    r"\b(?:kim|kimin|nerede|nereye|nereden|ne\s+zaman|hangi|kaç|neden|niye|niçin)\b|"
    r"\b(?:doğru|gerçek)\s+m[ıiuü]\b", re.IGNORECASE)
FACT_NOT = re.compile(
    r"\b(?:i|me|my|mine|myself|we|us|our|you|your|yours|yourself|ben|beni|bana|benim|biz|bizim|sen|seni|sana|senin|"
    r"kendin)\b|"
    r"\b(?:time|clock|date|today|tonight|tomorrow|yesterday|screen|window|tab|tabs|file|files|folder|desktop|pc|computer|"
    r"app|apps|spotify|youtube|video|music|song|playlist|mail|mails|e-?mail|inbox|reminder|alarm|calendar|plan|volume|"
    r"battery|wi-?fi|vs\s*code|opera|chrome|discord|steam|saat|ekran|dosya|klasör|uygulama|şarkı|hatırlat\w*|takvim|"
    r"bugün|yarın)\b|"
    r"\b(?:what|how)\s+about\b|\bwhat\s+else\b|\bwhich\s+one\b|\bwhat\s+do\s+you\s+(?:think|mean)\b",
    re.IGNORECASE)
# "What is this?", "When is that meeting?", "Why just overwrite it?": about what is on the screen or was just said
FACT_POINTING = re.compile(
    r"^\W*(?:(?:hey\s+)?umay\W+)?(?:what|who|when|where|which)(?:'s|\s+is|\s+was|\s+are|\s+were)?\s+"
    r"(?:this|that|it|these|those)\b|^\W*what\s+it\s+is\b|^\W*why\b(?=.*\b(?:it|that|this|not)\b)|^\W*why\W*$",
    re.IGNORECASE)
FACT_MIN_WORDS = 3     # different words: "What? What? What?" is no question


# Asking about someone the memory knows is the memory's to answer, not the web's (the owner, 2026-11-28: "Who is Ayşe
# Nur Kaya?" went to a web search, d3 chose it at 0.83; Whisper's "Nur" matched nothing). The memory keeps names
# as single words: two of them (first + last name), or nothing but memory names ("Who is Ayşe?"), count; "Ayşe
# Arman" (one memory word with another name) doesn't. An explicit "search the web for it" still searches.
NAME_WORDS = re.compile(r"\b(?:who's|whose|who|is|was|are|the|a|an|kimdir|kimin|kim|umay|hey|tell|me|about|do|you|know|"
                        r"bu|şu|o|hakkında)\b|[^\w\s]", re.IGNORECASE)


def memory_person_asked(text):
    """The message names a person the memory knows (memory_cortex.private_in's people) by first and last name, or by
    memory names alone; False when the memory isn't there."""
    try:
        import memory_cortex
        found = memory_cortex.private_in(text)
    except Exception:
        return False
    if len(found) >= 2:
        return True
    if not found:
        return False
    rest = [w for w in re.findall(r"\w+", NAME_WORDS.sub(" ", text))
            if len(w) > 1 and w.lower() not in {f.lower() for f in found}]
    return not rest


def asks_fact(text):
    """The owner's message is a question of fact about the world (FACT_ASKED, none of FACT_NOT / FACT_POINTING, no one
    the memory knows: memory_person_asked): it gets a search, whatever d3 chose; never a plan step's prompt."""
    if (text.startswith(task_plan.STEP_START) or len({w.lower() for w in re.findall(r"\w+", text)}) < FACT_MIN_WORDS
            or not FACT_ASKED.search(text) or FACT_NOT.search(text) or FACT_POINTING.search(text)):
        return False
    return not memory_person_asked(text)


# After an answer written with no tool (the owner's idea, 2026-11-28: a fact check for what the model says from its own
# head): d3 says how likely the answer states facts about the world worth checking; at FACT_CHECK or more it is searched
# and written again. Measured on 60 real tool-less answers: a town's county / Israel's prime minister / the capital of
# France / "Iran can use long-range drones" 0.51-0.93, chat / thanks / feelings 0.00-0.13 (the family answers, 0.69-0.91,
# are kept out by memory names, "What time is it?" 0.88 by FACT_NOT).
ASK_FACTS = ("The state is a message the user sent to their desktop assistant and the assistant's answer, written from "
             "its own knowledge with no search. Does the answer state specific facts about the world that could be "
             "wrong and should be checked online: where a place is, who someone is, a date, a number, an event, a fact "
             "about a product, a person, a country or science (yes)? Or is it chat, a feeling, an opinion, advice, a "
             "thank-you, something about the user or the assistant itself, or only repeating the user's words (no)?")
FACT_CHECK = 0.5


def states_facts(said, answer):
    """d3's yes (0-1) for "this tool-less answer states facts about the world worth checking"; None when it can't say."""
    try:
        got = npu.decide(f"Message: {said[:600]}\nAnswer: {answer[:800]}",
                         {"facts": {"type": "noul", "instructions": ASK_FACTS}}).get("facts") or {}
        p = got.get("noul")
        return float(p) if isinstance(p, (int, float)) else None
    except Exception:  # the NPU is down: no check, the answer stays
        return None


def asks_search(text):
    """The owner's own message asks for a web search in words (SEARCH_ASKED); never a plan step's prompt."""
    return (not text.startswith(task_plan.STEP_START) and bool(SEARCH_ASKED.search(text))
            and not SEARCH_SELF.search(text) and not SEARCH_ELSEWHERE.search(text))
# Under this a first choice is no choice: the model just answers. Of d3's 99 tool choices on the test set none was
# under 0.35 (3 of the 5 under 0.45 were right); "What was the task? I couldn't hear you." got call_owner at 0.32.
DOUBT = 0.35
# Asked before every choice after the first. 14 hand-written states, 2026-11-11: 0.93-1.00 for the 8 finished ones
# (0.63 for a tool that failed for good), 0.11-0.30 for the 6 with a step left ("Close the music app." after
# list_open_apps).
# 2026-11-20: "open some articles in Opera GX" after a web_search was judged done (0.71): nothing was opened and the
# talker said it was. Measured on the real d3 (18 states, the real turn included): this wording 17/18, the one before 15/18.
ASK_DONE = ("The state is a message a user sent to their desktop assistant and what the assistant already did for "
            "it. Is everything the message asks for now done or answered (yes), or is another action still needed "
            "(no)? A search, a list or a lookup only finds things: it never opens, plays, clicks, closes, sends or "
            "saves anything. When the message asks for one of those, it is not done (no) until a tool that really "
            "does it (an open, play, close, send or save tool) has run and its answer says it worked.")
ASK_NEXT = ("The state is a message the user sent to Umay, their desktop assistant, and what Umay has already done "
            "for it. Choose the one tool Umay should call next to finish what the message asks, or none when it is "
            "done or the answers already hold what the user asked for.")
NONE_NEXT = ("Nothing more to call: what the message asks is done, or the answers above already hold what was asked, "
             "or it failed in a way another call won't fix. Never call the same tool again for the same thing.")
ASK = ("The state is a message the user sent to Umay, their desktop assistant. Choose the one tool Umay should call "
       "first to do what the message asks, or none.")

_vectors = {"names": None, "matrix": None}
_lock = threading.Lock()


def _describe(tool):
    fn = tool["function"]
    params = ", ".join((fn.get("parameters") or {}).get("properties", {}))
    return f"({params}) {task_plan._first_sentence(fn.get('description', ''), DESCRIPTION_CHARS)}"


def _tool_vectors(tools):
    """One unit vector per tool, made once for a tool list (its names)."""
    names = tuple(t["function"]["name"] for t in tools)
    with _lock:
        if _vectors["names"] != names:
            _vectors["matrix"] = npu.embed([f"{n}: {_describe(t)}" for n, t in zip(names, tools)])
            _vectors["names"] = names
        return _vectors["matrix"]


# Words that name a hand on the mouse or keyboard: the screen tools are on the shortlist whatever the embedding says
# (2026-11-21 23:45: "Click the Cloud chat box on the VS Code and write Continue" - Whisper's "Cloud" for Claude -
# got a shortlist without click and type_text, d3 chose none and the talker said "Done").
HANDS = re.compile(r"\b(?:click\w*|double-click\w*|type|typing|write|press\w*|scroll\w*|tıkla\w*|tikla\w*|bas\b|basın|"
                   r"yaz\b|yazsana|yazar\s*m[ıi]s[ıi]n|kaydır\w*)\b", re.IGNORECASE)
HAND_TOOLS = ("look_at_screen", "click", "type_text", "press_keys", "scroll")


def _shortlist(query, tools, top, called=()):
    """Indexes of the tools d3 chooses among: all of a short list, else the `top` nearest to `query` by
    embedding plus the group mates (task_plan.GROUPS) of what this turn already called: after list_open_apps the
    next tool is close_app, whatever the message's words are near to; and the screen tools when the message asks
    for a click, typing, a key or a scroll (HANDS)."""
    names = [t["function"]["name"] for t in tools]
    if len(tools) <= top:
        return list(range(len(tools)))
    near = [int(i) for i in np.argsort(-(_tool_vectors(tools) @ npu.embed([query])[0]))[:top]]
    mates = set().union(*[g for g in task_plan.GROUPS if g & set(called)] or [set()])
    if HANDS.search(query or ""):
        mates |= set(HAND_TOOLS)
    return sorted(set(near) | {i for i, n in enumerate(names) if n in mates or n in called})


def _state(text, done, before):
    """What d3 reads: the message alone (what the test set measured), or with the lines before it and what was
    already done for it."""
    if not done and not before:
        return text
    parts = [f"Earlier in the conversation (already handled, context only):\n{before}"] if before else []
    parts.append(f"The user's message now: {text}")
    if done:
        shown = [f"{n}. {name}({json.dumps(args, ensure_ascii=False)[:ARGS_CHARS]}) answered: "
                 f"{' '.join(str(result).split())[:RESULT_CHARS]}"
                 for n, (name, args, result) in enumerate(done, 1)][-DONE_SHOWN:]
        parts.append("Umay already did this for it:\n" + "\n".join(shown))
    return "\n\n".join(parts)


def choose(text, tools, done=(), before="", top=TOP):
    """(the tool to call now or None, how likely d3 finds that, the candidates' names). `done`: this turn's calls
    so far, [(name, args, result)]: with them the question is what to call NEXT, and none means finished.
    `before`: the last lines of the conversation, for a message like "yes please" (they also name the shortlist
    when the message is under SHORT_WORDS words). Raises what npu raises when the server doesn't answer."""
    names = [t["function"]["name"] for t in tools]
    state = _state(text, done, before)
    if done:  # a yes/no first: 0.7 s where the choice among 15 takes 2.2 s, and most turns end after one tool
        over = (npu.decide(state, {"done": {"type": "noul", "instructions": ASK_DONE}}).get("done") or {}).get("noul")
        if isinstance(over, (int, float)) and over >= 0.5:
            return None, over, []
    query = f"{before[-QUERY_BEFORE:]} {text}" if before and len(text.split()) < SHORT_WORDS else text
    criteria = {names[i]: _describe(tools[i]) for i in _shortlist(query, tools, top, [d[0] for d in done])}
    criteria[NONE] = NONE_NEXT if done else NONE_MEANS
    answer = npu.decide(state, {"tool": {
        "type": "choice", "instructions": ASK_NEXT if done else ASK, "criteria": criteria}}).get("tool") or {}
    choice = answer.get("choice")
    if choice not in criteria:
        raise ValueError(f"no choice: {answer}")
    likely = (answer.get("probabilities") or {}).get(choice, answer.get("confidence"))
    if choice != NONE and not done and isinstance(likely, (int, float)) and likely < DOUBT:
        return None, likely, [n for n in criteria if n != NONE]
    if choice == SEARCH and not done and memory_person_asked(text) and not asks_search(text):
        return None, likely, [n for n in criteria if n != NONE]     # someone the memory knows: the memory answers
    if choice == NONE and not done and SEARCH in names and (asks_search(text) or asks_fact(text)):
        return SEARCH, None, [n for n in criteria if n != NONE]
    if choice == NONE and not done and SEARCH in names and ASKS.search(text):
        needed = (npu.decide(text, {"lookup": {"type": "noul", "instructions": ASK_LOOKUP}}).get("lookup") or {}).get("noul")
        if isinstance(needed, (int, float)) and needed >= LOOKUP:
            return SEARCH, needed, [n for n in criteria if n != NONE]
    return (None if choice == NONE else choice), likely, [n for n in criteria if n != NONE]


def warm(tools):
    """Embeds the tool list ahead (main.py, once the NPU's server answers): the first choice of a session took
    17 s with it, 2 s without (2026-11-11). Quiet when the server isn't there."""
    try:
        if npu.ready() and npu.embed_model() and len(tools) > TOP:
            _tool_vectors(tools)
    except Exception:
        pass


def pick(text, tools, top=TOP):
    """choose() for a message alone: what d3 would call first (the shadow's question)."""
    return choose(text, tools, top=top)


def note_pick(**fields):
    """A line of tool_picks.jsonl: one real choice (ai_assistant._picked_loop). Never raises."""
    try:
        path = log_path().with_name(PICKS_NAME)
        path.parent.mkdir(parents=True, exist_ok=True)
        with _lock, open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"at": datetime.now().isoformat(timespec="seconds"), **fields},
                               ensure_ascii=False, default=str) + "\n")
    except OSError:
        pass


def log_path():
    return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Umay" / LOG_NAME


def shadow(text, source, called, tools, wait=False):
    """After a message the model handled: what d3 would have called first, next to the model's own calls
    (`called`: [(name, args), ...]). In a thread of its own, so it never holds an answer up; silent when the NPU
    isn't there or fails."""
    if os.environ.get("UMAY_TOOL_SHADOW", "").strip().lower() == "off" or not text or not npu.ready():
        return None

    def work():
        started = time.monotonic()
        try:
            name, likely, candidates = pick(text, tools)
        except Exception as e:  # the shadow must never touch Umay's answers
            name, likely, candidates = f"{type(e).__name__}: {e}"[:120], None, []
        record = {"at": datetime.now().isoformat(timespec="seconds"), "source": source, "text": text[:400],
                  "d3": name, "p": None if likely is None else round(float(likely), 3),
                  "model": [c[0] for c in called], "in_candidates": bool(called) and called[0][0] in candidates,
                  "seconds": round(time.monotonic() - started, 2)}
        try:
            path = log_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            with _lock, open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError:
            pass
    thread = threading.Thread(target=work, name="tool-shadow", daemon=True)
    thread.start()
    if wait:
        thread.join()
    return thread


def review(path=None):
    """What the log says, as text: how often d3 and the model named the same first tool, and where they differ."""
    path = Path(path or log_path())
    if not path.is_file():
        return f"No log yet: {path}"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    rows = [r for r in rows if r.get("p") is not None]
    if not rows:
        return "No answered rows yet."
    first = lambda r: r["model"][0] if r["model"] else None  # noqa: E731
    same = [r for r in rows if r["d3"] == first(r)]
    lines = [f"{len(rows)} messages; d3 and the model agree on the first tool (or on none) in {len(same)} "
             f"({100 * len(same) / len(rows):.0f}%)",
             f"d3 median {sorted(r['seconds'] for r in rows)[len(rows) // 2]:.1f} s"]
    differ = [r for r in rows if r not in same]
    for label, part in (("the model called a tool, d3 none", [r for r in differ if first(r) and not r["d3"]]),
                        ("d3 a tool, the model none", [r for r in differ if r["d3"] and not first(r)]),
                        ("different tools", [r for r in differ if r["d3"] and first(r)])):
        lines.append(f"\n{label}: {len(part)}")
        lines += [f"  {r['text'][:70]!r}: model {first(r)}, d3 {r['d3']} ({r['p']:.2f})" for r in part[-15:]]
    return "\n".join(lines)


def picks(path=None, last=40):
    """The last real choices, as text: a turn's message, then each round's tool with d3's probability."""
    path = Path(path or log_path().with_name(PICKS_NAME))
    if not path.is_file():
        return f"No log yet: {path}"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()][-int(last):]
    lines = []
    for r in rows:
        if r.get("round") == 1:
            lines.append(f"\n{r['at']} {r.get('text', '')[:90]!r}")
        p = "" if r.get("p") is None else f" ({r['p']:.2f})"
        lines.append(f"  {r.get('round')}. {r.get('error') or r.get('tool') or 'none'}{p}  {r.get('seconds', 0):.1f} s"
                     + (f"  args {r['args_seconds']:.1f} s" if r.get("args_seconds") else ""))
    return "\n".join(lines).strip() or "No rows."


if __name__ == "__main__":
    if sys.argv[1:2] == ["review"]:
        print(review(*sys.argv[2:3]))
    elif sys.argv[1:2] == ["picks"]:
        print(picks(*sys.argv[2:4]))
