"""Search in the owner's own documents by meaning (the owner, 2026-11-21, suggestion 3): "where did my lecture notes
explain gradient descent?", "which projects are in my CV?". Until now Umay could only search file names.

An index of the text in .txt, .md, .pdf and .docx files under the folders Umay may read (pc_tools.ALLOWED_DIRS), cut
into overlapping pieces, each with a vector from the local embedding model (memory_cortex.embed: Ollama's
qwen3-embedding on the CPU). Nothing leaves the PC. A file is read again only when its size or time changed; a
file that is gone leaves the index. Big or odd places are left out (SKIP_DIRS: backups, apps, code folders).

The index is built in the background while the owner is away and no game runs (`start`), at most PASS_SECONDS a
pass, so the PC is never slowed while they use it; `search_documents` says how far it got.
Search: the query's vector against the pieces' (cosine), plus a little for the query's words written in the piece
(a course code or a name the vectors may blur). Results: the file, the page (PDF) and the piece.
Index: %LOCALAPPDATA%\\Umay\\doc_index.sqlite. Log: doc_index.log.
"""
import contextlib
import os
import re
import sqlite3
import threading
import time
import zipfile
from datetime import datetime
from pathlib import Path

import numpy as np

import paths

EXTS = {".txt", ".md", ".pdf", ".docx"}
SKIP_DIRS = {"node_modules", ".git", ".venv", "venv", "__pycache__", "site-packages", "appdata", "failsafe", "apps",
             "build", "dist", ".cache", ".idea", ".vscode", "$recycle.bin", "llama.cpp", "env", "envs",
             # logs and games' folders under Documents (2026-11-21: most of the 502 .txt files were Bannerlord's
             # configs and crash reports, Tableau's logs), and conversation logs (private, and not documents)
             "logs", "log", "chat_logs", "run_logs", "results", "crash reports", "coop crash reports", "configs",
             "my games", "mount and blade ii bannerlord", "elder scrolls online", "larian studios",
             "my tableau repository", "umay_build"}
MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_FILES = 4000
MAX_PIECES = 30000
PIECE = 900
OVERLAP = 150
PIECES_PER_FILE = 300
BATCH = 16
PASS_SECONDS = 600
PASS_GAP_SECONDS = 1800
WORD_BONUS = 0.08

_lock = threading.Lock()
_cache = {"stamp": None, "ids": None, "matrix": None}


def _home():
    return paths.voice_home().parent  # %LOCALAPPDATA%\Umay


def _log(text):
    try:
        with open(_home() / "doc_index.log", "a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {text}\n")
    except OSError:
        pass


@contextlib.contextmanager
def _db():
    """A connection that is committed and CLOSED after the block (sqlite3's own `with` only commits: the file stayed
    open, found by the tests' temp folder that couldn't be removed)."""
    c = sqlite3.connect(_home() / "doc_index.sqlite", timeout=30)
    try:
        c.execute("CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, size INTEGER, mtime REAL, pieces INTEGER, "
                  "indexed REAL, error TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS pieces(id INTEGER PRIMARY KEY, path TEXT, page INTEGER, n INTEGER, "
                  "text TEXT, vec BLOB)")
        c.execute("CREATE INDEX IF NOT EXISTS pieces_path ON pieces(path)")
        yield c
        c.commit()
    finally:
        c.close()


# --- reading files (pure parts are tested) -----------------------------------------------------------------------

def docx_text(path):
    """The paragraphs of a .docx (it is a zip of XML: no extra package)."""
    with zipfile.ZipFile(path) as z:
        xml = z.read("word/document.xml").decode("utf-8", errors="replace")
    xml = re.sub(r"</w:p>", "\n", xml)
    xml = re.sub(r"<w:tab/>", "\t", xml)
    text = re.sub(r"<[^>]+>", "", xml)
    import html
    return html.unescape(text)


def pages_of(path):
    """[(page or 0, text)] of a file."""
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        import pypdf
        reader = pypdf.PdfReader(str(path))
        out = []
        for i, page in enumerate(reader.pages, 1):
            try:
                out.append((i, page.extract_text() or ""))
            except Exception:
                continue
        return out
    if suffix == ".docx":
        return [(0, docx_text(path))]
    return [(0, path.read_text(encoding="utf-8", errors="replace")[:2_000_000])]


def pieces_of(pages):
    """[(page, n, text)]: each page's text cut into PIECE-character pieces overlapping by OVERLAP, on word borders."""
    out = []
    for page, text in pages:
        text = " ".join((text or "").split())
        start = 0
        while start < len(text) and len(out) < PIECES_PER_FILE:
            end = min(len(text), start + PIECE)
            if end < len(text):
                space = text.rfind(" ", start + PIECE // 2, end)
                end = space if space > 0 else end
            piece = text[start:end].strip()
            if len(piece) >= 40:
                out.append((page, len(out), piece))
            if end >= len(text):
                break
            start = max(end - OVERLAP, start + 1)
    return out


def wanted(path, root=None):
    """A file the index takes: a known kind, not too big, not inside SKIP_DIRS (below `root`: the root itself may be
    anywhere)."""
    if path.suffix.lower() not in EXTS:
        return False
    try:
        inner = path.relative_to(root).parts[:-1] if root else path.parts[:-1]
    except ValueError:
        inner = path.parts[:-1]
    if any(part.lower() in SKIP_DIRS for part in inner):
        return False
    import pc_tools  # the same closed places and secrets as the file tools (a token file, the claude_comm folder ...)
    if pc_tools._secret(path) or pc_tools.closed_reason(path.resolve()):
        return False
    try:
        return 0 < path.stat().st_size <= MAX_FILE_BYTES
    except OSError:
        return False


def roots():
    import pc_tools
    return list(pc_tools.ALLOWED_DIRS)


def walk(root_dirs):
    """The files to index under the roots, at most MAX_FILES (newest first when there are more)."""
    found = []
    for root in root_dirs:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d.lower() not in SKIP_DIRS and not d.startswith(".")]
            for name in filenames:
                p = Path(dirpath) / name
                if wanted(p, Path(root)):
                    found.append(p)
    if len(found) > MAX_FILES:
        found.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        found = found[:MAX_FILES]
    return found


# --- the index ---------------------------------------------------------------------------------------------------

def index_pass(embed=None, budget=PASS_SECONDS, root_dirs=None, stop=None):
    """One pass: new or changed files read and embedded, gone files dropped. Returns (files done, pieces added)."""
    if embed is None:
        import memory_cortex
        embed = memory_cortex.embed
    began = time.monotonic()
    files = walk(root_dirs if root_dirs is not None else roots())
    present = {str(p) for p in files}
    done = added = 0
    with _lock, _db() as c:
        known = {row[0]: (row[1], row[2]) for row in c.execute("SELECT path, size, mtime FROM files")}
        for gone in set(known) - present:
            c.execute("DELETE FROM pieces WHERE path=?", (gone,))
            c.execute("DELETE FROM files WHERE path=?", (gone,))
        total = c.execute("SELECT COUNT(*) FROM pieces").fetchone()[0]
    for p in files:
        if time.monotonic() - began > budget or (stop and stop()):
            break
        st = p.stat()
        if known.get(str(p)) == (st.st_size, st.st_mtime):
            continue
        try:
            parts = pieces_of(pages_of(p))
        except Exception as e:
            with _lock, _db() as c:
                c.execute("INSERT OR REPLACE INTO files VALUES(?,?,?,?,?,?)",
                          (str(p), st.st_size, st.st_mtime, 0, time.time(), f"{type(e).__name__}: {e}"[:200]))
            continue
        if total + len(parts) > MAX_PIECES:
            _log(f"index full ({MAX_PIECES} pieces): {p} left out")
            break
        vectors = []
        for i in range(0, len(parts), BATCH):
            got = embed([t for _, _, t in parts[i:i + BATCH]])
            if got is None:
                _log("embedding model not answering: pass stopped")
                return done, added
            vectors += got
        with _lock, _db() as c:
            c.execute("DELETE FROM pieces WHERE path=?", (str(p),))
            c.executemany("INSERT INTO pieces(path, page, n, text, vec) VALUES(?,?,?,?,?)",
                          [(str(p), page, n, text, np.asarray(v, dtype=np.float16).tobytes())
                           for (page, n, text), v in zip(parts, vectors)])
            c.execute("INSERT OR REPLACE INTO files VALUES(?,?,?,?,?,?)",
                      (str(p), st.st_size, st.st_mtime, len(parts), time.time(), None))
        total += len(parts)
        done += 1
        added += len(parts)
    _cache["stamp"] = None
    if done:
        _log(f"pass: {done} files, {added} pieces ({time.monotonic() - began:.0f} s)")
    return done, added


def _matrix():
    with _lock, _db() as c:
        stamp = c.execute("SELECT COUNT(*), MAX(id) FROM pieces").fetchone()
        if _cache["stamp"] != stamp:
            rows = c.execute("SELECT id, vec FROM pieces").fetchall()
            _cache["ids"] = [r[0] for r in rows]
            _cache["matrix"] = (np.vstack([np.frombuffer(r[1], dtype=np.float16) for r in rows]).astype(np.float32)
                                if rows else None)
            _cache["stamp"] = stamp
    return _cache["ids"], _cache["matrix"]


def _words(text):
    return {w for w in re.findall(r"[^\W_]{3,}", (text or "").casefold())}


def search(query, k=5, embed=None, folder=""):
    """[(score, path, page, text)] best first."""
    if embed is None:
        import memory_cortex
        embed = memory_cortex.embed
    ids, matrix = _matrix()
    if matrix is None:
        return []
    got = embed([query])
    if not got:
        raise RuntimeError("the embedding model isn't answering")
    scores = matrix @ np.asarray(got[0], dtype=np.float32)
    top = np.argsort(-scores)[: max(k * 8, 40)]
    want = _words(query)
    out = []
    with _db() as c:
        for i in top:
            path, page, text = c.execute("SELECT path, page, text FROM pieces WHERE id=?", (ids[i],)).fetchone()
            if folder and folder.lower() not in path.lower():
                continue
            bonus = WORD_BONUS * (len(want & _words(text)) / len(want)) if want else 0
            out.append((float(scores[i]) + bonus, path, page, text))
    out.sort(key=lambda r: -r[0])
    seen, best = set(), []
    for row in out:  # one piece per file and page
        if (row[1], row[2]) not in seen:
            seen.add((row[1], row[2]))
            best.append(row)
        if len(best) >= k:
            break
    return best


def status():
    with _db() as c:
        files, pieces = c.execute("SELECT COUNT(*), COALESCE(SUM(pieces), 0) FROM files").fetchone()
    return files, pieces


def search_documents(query: str, folder: str = "") -> str:
    if not (query or "").strip():
        return "What should I look for in your documents?"
    files, pieces = status()
    if not pieces:
        return ("I haven't indexed your documents yet: I do it while you're away from the PC, so ask me again later "
                "(or use search_files for file names).")
    try:
        found = search(query, folder=folder)
    except RuntimeError as e:
        return f"Couldn't search the documents: {e}."
    if not found:
        return f"Nothing in your documents ({files} files indexed) matches that."
    lines = []
    for i, (score, path, page, text) in enumerate(found, 1):
        where = f"{path}" + (f" (page {page})" if page else "")
        snippet = text if len(text) <= 300 else text[:300].rsplit(" ", 1)[0] + "..."
        lines.append(f"{i}. {where}\n   {snippet}")
    return f"Best matches in your documents ({files} files indexed):\n" + "\n".join(lines)


def _away():
    try:
        import companion
        import quiet_modes
        import system_tools
        import voice
        if quiet_modes.library():  # library mode: no background work that heats the PC
            return False
        return system_tools.idle_seconds() >= companion.away_seconds() and not voice.gaming["on"]
    except Exception:
        return False


def _run():
    while True:
        try:
            if _away():
                index_pass(stop=lambda: not _away())
        except Exception as e:
            _log(f"pass failed: {type(e).__name__}: {e}")
        time.sleep(PASS_GAP_SECONDS if not _away() else 120)


def start():
    """The background index (main.py); UMAY_DOC_INDEX=off stops it."""
    if os.environ.get("UMAY_DOC_INDEX", "on").strip().lower() in ("off", "0", "false", "no"):
        return
    threading.Thread(target=_run, name="doc-index", daemon=True).start()


TOOLS = [{
    "type": "function",
    "function": {
        "name": "search_documents",
        "description": ("Searches inside the user's own documents (txt, md, pdf, docx in their folders) by meaning: "
                        "'where did my notes explain X', 'which projects are in my CV', 'find the brief that mentions "
                        "the deadline'. Gives the file, the page and the passage. For file NAMES use search_files."),
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "What to look for, in the user's words."},
            "folder": {"type": "string", "description": "Optional: only files whose path contains this (e.g. 'CV')."},
        }, "required": ["query"]},
    },
}]
TOOL_FUNCTIONS = {"search_documents": search_documents}
