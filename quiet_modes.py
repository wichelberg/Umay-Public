"""Quiet modes: two owner modes that keep the PC cool while Umay works.

- "library": no background work that heats the PC (Umay keeps the library open, nothing else runs).
- "exam": Umay closes everything and only the exam runs.

Both are stored in a single JSON file (modes.json) in the Umay home, so a missing or broken file
means both are off. No imports of Umay's modules, so anything may import it.
"""
import json
import os
from pathlib import Path


def home():
    custom = os.environ.get("UMAY_MODES_HOME", "").strip()
    return Path(custom) if custom else Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Umay"


def state_file():
    return home() / "modes.json"


def _read():
    """The stored {"library": bool, "exam": bool}, or {} when the file is missing or broken."""
    try:
        data = json.loads(state_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def library():
    return bool(_read().get("library"))


def exam():
    return bool(_read().get("exam"))


def _write(key, value):
    data = _read()
    data[key] = bool(value)
    try:
        state_file().parent.mkdir(parents=True, exist_ok=True)
        state_file().write_text(json.dumps(data), encoding="utf-8")
    except OSError:
        pass


def set_library(value):
    _write("library", value)


def set_exam(value):
    _write("exam", value)


# --- the voice commands ---------------------------------------------------------------------------------------

# A command word and the words that turn the mode on / off.
_COMMANDS = {
    "/library": "library", "/kutuphane": "library", "/kütüphane": "library",
    "/exam": "exam", "/sinav": "exam",
}
_ON = {"on", "aç", "ac"}
_OFF = {"off", "kapat", "kapa"}
# Phrases (words already i-folded by _norm): a mode word, then a "mode" word, plus an on- or off-word.
_MODE_WORDS = {"library": "library", "kutuphane": "library", "kütüphane": "library", "exam": "exam", "sinav": "exam"}
_MODE = {"mode", "modu", "modunu", "moduna", "modundan"}
_PHRASE_ON = _ON | {"activate", "enable", "geç", "gec", "aktif", "aktive", "başlat", "baslat", "open", "start"}
_PHRASE_OFF = _OFF | {"deactivate", "disable", "çik", "cik", "bitir", "close", "stop"}


def _norm(text):
    """Lowercase and strip, folding all I/İ/ı to plain "i".

    Maps "İ" -> "i" and "I" -> "i" before lowercasing, then folds the dotless
    "ı" -> "i" so every word is compared in its i form. Drops the characters
    . , ! ? ; : anywhere, and cuts a Telegram bot suffix from the first word
    ("/library@UmayBot" -> "/library").
    """
    # Turkish: "İ" (dotted capital I) -> "i", "I" (plain capital I) -> "i".
    text = text.replace("İ", "i").replace("I", "i")
    text = text.lower()
    # Fold the dotless "ı" -> "i" so comparisons are always in the i form.
    text = text.replace("ı", "i")
    # Drop punctuation characters anywhere.
    for ch in ".,!?;:":
        text = text.replace(ch, "")
    # Cut a Telegram bot suffix from the first word: "/library@UmayBot" -> "/library".
    words = text.split()
    if words and "@" in words[0]:
        words[0] = words[0].split("@", 1)[0]
    return " ".join(words).strip()


def asked(text):
    """Parse a voice command into (mode, value) or None.

    value is True (on), False (off) or None (toggle). Case-insensitive, Turkish letters too,
    surrounding spaces ignored.
    """
    if not text:
        return None
    words = _norm(text).split()
    if not words:
        return None
    first = words[0]
    if first in _COMMANDS:
        mode = _COMMANDS[first]
        if len(words) == 1:
            return (mode, None)
        second = words[1]
        if second in _ON:
            return (mode, True)
        if second in _OFF:
            return (mode, False)
        return None
    # Phrases: "activate library mode", "kütüphane moduna geç", "exam mode off", "turn on exam mode" ...
    # A mode word right before a "mode" word, and an on- or off-word somewhere; short texts only, so a
    # sentence that merely mentions the mode ("why does exam mode close everything") is not a command.
    if len(words) > 6:
        return None
    for i, word in enumerate(words[:-1]):
        mode = _MODE_WORDS.get(word)
        if mode and words[i + 1] in _MODE:
            rest = set(words[:i] + words[i + 2:])
            on, off = bool(rest & _PHRASE_ON), bool(rest & _PHRASE_OFF)
            if not rest:
                return (mode, None)
            if on != off:
                return (mode, on)
            return None
    return None


def resolve(mode, value):
    """The mode's new state: None means the opposite of the current state."""
    current = library() if mode == "library" else exam()
    if value is None:
        return not current
    return bool(value)

# --- the command's answer ---------------------------------------------------------------------------------------

_LIBRARY_TEXT = {
    ("tr", True): "Kütüphane modu açık: kendiliğimden hiçbir iş yapmıyorum, sesli konuşmuyorum, aramıyorum. "
                  "Sen bir şey isteyince buradayım. Kapatmak için /library.",
    ("tr", False): "Kütüphane modu kapalı: her şey eskisi gibi.",
    ("en", True): "Library mode on: I do no work of my own, I don't speak up or call. "
                  "I'm here when you ask for something. /library turns it off.",
    ("en", False): "Library mode off: everything is back to normal.",
}


def command(text, language="en", enter_exam=None):
    """The answer to a mode command, or None when the text isn't one. Library: switched here. Exam: enter_exam(
    language) when it turns on (exam_mode.enter, which closes Umay); it can't be turned off from inside Umay."""
    found = asked(text)
    if not found:
        return None
    mode, value = found
    lang = "tr" if language == "tr" else "en"
    if mode == "library":
        on = resolve(mode, value)
        set_library(on)
        return _LIBRARY_TEXT[(lang, on)]
    if value is False:
        return ("Sınav modu zaten kapalı." if lang == "tr" else "Exam mode isn't on.")
    return enter_exam(lang) if enter_exam else None
