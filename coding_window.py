"""Coding mode's window (Qt, its own process: `Umay.exe --coding <umay pid>`, `python coding_window.py <pid>`),
started by coding_mode.open_window ("Activate coding mode", Ctrl+F7). Only a view: Umay sends one snapshot per change
on stdin ({"state": {...}}, {"log": line}, {"front": true}, {"close": true}) and this sends events on stdout
({"event": "task" | "folder" | "keep" | "revert" | "stop" | "voice" | "new_chat" | "ready", ...}). English, like the HUD.

Laid out like VS Code (the owner, 2026-11-24):
- Top: the folder (Pick folder...), New chat, and the voice button. Voice -> coding OFF is the normal Umay listening
  and this window for typing; ON is every spoken word here going to the coding model and never to the normal Umay.
- Left: the folder's files (the sandbox's skipped folders hidden) and, under them, the open file's outline (classes,
  functions, imports: `outline_of`). A click opens / jumps; "Ask about this" (button, right-click, Ctrl+L) puts the
  place (a selection, an outline item, a file) above the task box, and the task goes out with it (`ref`).
- Middle: the open file (read-only, line numbers, simple colors; reloaded when it changes on the disk; secrets files
  are not shown), Changes (what really changed, as a diff) and Progress (the running task, one line an action).
- Right: the chat (coding_chat's turns, every task and answer, scrollable; a line marks where the model's summary
  ends) and the task box. While a task waits for a decision the box is closed and a tick (keep) and a cross (undo)
  open: no new task until one is pressed.
- The window ends with Umay (her pid is checked), or with its X.
"""
import ast
import html
import json
import re
import sys
import threading
from pathlib import Path

import coding_workspace as cw
import paths

GREEN, PINK, AMBER, DIM, BLUE, PURPLE = "#3DF5A8", "#FF4FA3", "#FFB23E", "#7f8a93", "#79c0ff", "#d2a8ff"
STYLE = """
QWidget { background: #0d1117; color: #e6edf3; font-size: 13px; }
QPlainTextEdit, QTextEdit, QTextBrowser, QLineEdit, QTreeView, QTreeWidget { background: #010409; border: 1px solid #30363d; border-radius: 6px; padding: 4px; }
QTreeView::item:selected, QTreeWidget::item:selected { background: #1f6feb; color: white; }
QTreeView::item:hover, QTreeWidget::item:hover { background: #161b22; }
QPushButton { background: #21262d; border: 1px solid #30363d; border-radius: 6px; padding: 7px 14px; }
QPushButton:hover { background: #30363d; }
QPushButton:disabled { color: #484f58; }
QTabWidget::pane { border: 1px solid #30363d; }
QTabBar::tab { background: #161b22; padding: 6px 14px; }
QTabBar::tab:selected { background: #21262d; }
QSplitter::handle { background: #161b22; }
QHeaderView::section { background: #161b22; border: none; padding: 4px; }
#keep { background: #12361f; border-color: #2ea043; color: #3DF5A8; font-size: 15px; font-weight: bold; }
#undo { background: #3a1420; border-color: #da3633; color: #FF4FA3; font-size: 15px; font-weight: bold; }
#voice:checked { background: #12361f; border-color: #2ea043; color: #3DF5A8; }
#notice { color: #FFB23E; }
#ref { background: #161b22; border: 1px solid #1f6feb; border-radius: 6px; padding: 5px; color: #79c0ff; }
#path { color: #7f8a93; padding: 2px 4px; }
"""
CODE_FONT = "Consolas"
SHOW_BYTES = cw.MAX_FILE_BYTES


def diff_html(text):
    rows = []
    for line in text.splitlines():
        color = GREEN if line.startswith("+") and not line.startswith("+++") else \
            PINK if line.startswith("-") and not line.startswith("---") else \
            AMBER if line.startswith("@@") else DIM if line.startswith(("---", "+++")) else None
        body = html.escape(line) or "&nbsp;"
        rows.append(f'<span style="color:{color}">{body}</span>' if color else body)
    return '<pre style="font-family:Consolas,monospace">' + "<br>".join(rows) + "</pre>"


# --- the outline -----------------------------------------------------------------------------------------------

def _py_outline(text):
    tree = ast.parse(text)
    items = []
    imports = [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))]
    if imports:
        items.append({"name": f"imports ({len(imports)})", "kind": "imports", "start": imports[0].lineno,
                      "end": getattr(imports[-1], "end_lineno", imports[-1].lineno), "depth": 0})

    def walk(body, depth):
        for n in body:
            if isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                kind = "class" if isinstance(n, ast.ClassDef) else "def"
                start = min([n.lineno] + [d.lineno for d in n.decorator_list])
                items.append({"name": n.name, "kind": kind, "start": start, "end": getattr(n, "end_lineno", n.lineno),
                              "depth": depth})
                if isinstance(n, ast.ClassDef):
                    walk(n.body, depth + 1)

    walk(tree.body, 0)
    return items


OTHER = [
    re.compile(r"^(?P<ind>\s*)(?:export\s+)?(?:default\s+)?(?:async\s+)?(?P<kind>def|function|class|interface|struct|enum)\s+(?P<name>[\w$]+)"),
    re.compile(r"^(?P<ind>\s*)(?:export\s+)?(?:const|let|var)\s+(?P<name>[\w$]+)\s*=\s*(?:async\s*)?(?:\([^)]*\)|[\w$]+)\s*=>"),
    re.compile(r"^(?P<ind>\s*)(?P<hash>#{1,6})\s+(?P<name>.+)$"),
]


def _other_outline(text, markdown):
    items = []
    lines = text.splitlines()
    for i, line in enumerate(lines, 1):
        for rx in OTHER[2:] if markdown else OTHER[:2]:
            m = rx.match(line)
            if m:
                depth = len(m.group("hash")) - 1 if markdown else len(m.group("ind").expandtabs(4)) // 4
                kind = "heading" if markdown else (m.groupdict().get("kind") or "function")
                items.append({"name": m.group("name").strip()[:80], "kind": kind, "start": i, "end": len(lines),
                              "depth": min(depth, 6)})
                break
    for i, a in enumerate(items):               # an item ends before the next one at its depth or above
        nxt = next((x for x in items[i + 1:] if x["depth"] <= a["depth"]), None)
        a["end"] = (nxt["start"] - 1) if nxt else len(lines)
    return items


def outline_of(name, text):
    """[{"name", "kind", "start", "end", "depth"}] for a file's text: Python by its syntax tree (imports, classes,
    functions, methods), others by a few patterns (function / class / arrow functions, Markdown headings)."""
    suffix = Path(name).suffix.lower()
    if suffix in (".py", ".pyw"):
        try:
            return _py_outline(text)
        except (SyntaxError, ValueError):
            return [dict(x, kind="def") for x in _other_outline(text, False)]
    return _other_outline(text, suffix in (".md", ".markdown"))


def item_at(items, line):
    """The innermost outline item holding `line`, or None."""
    best = None
    for it in items:
        if it["kind"] != "imports" and it["start"] <= line <= it["end"]:
            if best is None or it["start"] >= best["start"]:
                best = it
    return best


def ref_text(ref):
    where = ref["path"]
    if ref.get("start"):
        where += f", line {ref['start']}" if ref.get("end", 0) <= ref["start"] else f", lines {ref['start']}-{ref['end']}"
    if ref.get("name"):
        where += f" ({ref['name']})"
    return where


# --- the chat --------------------------------------------------------------------------------------------------

def _rich(text):
    """Plain text with `code` and line breaks, escaped."""
    out = html.escape(text or "")
    out = re.sub(r"```(?:\w+)?\n?(.*?)```", lambda m: f'<pre style="font-family:{CODE_FONT}">{m.group(1)}</pre>', out,
                 flags=re.S)
    out = re.sub(r"`([^`\n]+)`", lambda m: f'<code style="font-family:{CODE_FONT};color:{BLUE}">{m.group(1)}</code>', out)
    return out.replace("\n", "<br>")


def chat_html(view, busy=False):
    """The chat's page from coding_chat.Chat.view()."""
    turns = view.get("turns") or []
    if not turns:
        return (f'<p style="color:{DIM}">No conversation yet in this folder. Ask a question or give a task; '
                "the coding model remembers this chat until New chat.</p>")
    rows = []
    if view.get("hidden"):
        rows.append(f'<p style="color:{DIM}">({view["hidden"]} older turns not shown)</p>')
    summarized = view.get("summarized") or 0
    for i, t in enumerate(turns):
        if summarized and i == summarized:
            rows.append(f'<p align="center" style="color:{AMBER}">─── above: summarized for the model ───</p>')
        rows.append(f'<table width="100%" cellpadding="8" style="background-color:#1c2733;margin-top:8px">'
                    f'<tr><td><span style="color:{BLUE}"><b>You</b></span> <span style="color:{DIM}">{html.escape(t.get("at", ""))}'
                    f'</span><br>{_rich(t.get("task"))}</td></tr></table>')
        if t.get("running"):
            body = f'<i style="color:{DIM}">working{"..." if busy else " (interrupted)"}</i>'
        else:
            body = _rich(t.get("answer") or "(no answer)")
            files = t.get("files") or []
            if files:
                tag = {"kept": (GREEN, "kept"), "undone": (PINK, "undone"), "waiting": (AMBER, "waiting for keep / undo")}
                color, word = tag.get(t.get("outcome"), (DIM, ""))
                body += (f'<br><span style="color:{DIM}">Changed: {html.escape(", ".join(files))}</span>'
                         + (f' <span style="color:{color}">· {word}</span>' if word else ""))
        rows.append(f'<table width="100%" cellpadding="8" style="background-color:#161b22;margin-top:4px">'
                    f'<tr><td><span style="color:{PURPLE}"><b>Coding model</b></span><br>{body}</td></tr></table>')
    return "".join(rows)


# --- the window ------------------------------------------------------------------------------------------------

PY_KEYWORDS = ("False None True and as assert async await break class continue def del elif else except finally for "
               "from global if import in is lambda nonlocal not or pass raise return try while with yield self").split()
OTHER_KEYWORDS = ("abstract async await break case catch class const continue default do else enum export extends "
                  "false final for function if implements import in instanceof interface let new null private "
                  "protected public return static struct super switch this throw true try typeof var void while "
                  "using namespace").split()


def main(parent_pid=0):
    import psutil
    from PySide6.QtCore import QDir, QObject, QRect, QSize, QSortFilterProxyModel, Qt, QTimer, Signal, QFileSystemWatcher
    from PySide6.QtGui import (QAction, QColor, QFont, QKeySequence, QPainter, QShortcut, QSyntaxHighlighter, QTextCharFormat,
                               QTextCursor)
    from PySide6.QtWidgets import (QApplication, QFileDialog, QFileSystemModel, QHBoxLayout, QLabel, QLineEdit, QMenu,
                                   QPlainTextEdit, QPushButton, QSplitter, QTabWidget, QTextBrowser, QTextEdit,
                                   QTreeView, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)

    paths.load_env()
    app = QApplication(sys.argv[:1])
    app.setStyleSheet(STYLE)

    class Feed(QObject):
        got = Signal(dict)
        ended = Signal()

    feed = Feed()

    def send(obj):
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()

    def read():
        for line in sys.stdin:
            try:
                feed.got.emit(json.loads(line))
            except ValueError:
                continue
        feed.ended.emit()

    # --- the code view: line numbers and simple colors ---

    class Gutter(QWidget):
        def __init__(self, view):
            super().__init__(view)
            self.view = view

        def sizeHint(self):
            return QSize(self.view.gutter_width(), 0)

        def paintEvent(self, event):
            self.view.paint_gutter(event)

    class CodeView(QPlainTextEdit):
        def __init__(self):
            super().__init__()
            self.setReadOnly(True)
            self.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
            self.setFont(QFont(CODE_FONT, 10))
            self.gutter = Gutter(self)
            self.blockCountChanged.connect(self._margins)
            self.updateRequest.connect(self._scrolled)
            self._margins()

        def gutter_width(self):
            return 16 + self.fontMetrics().horizontalAdvance("9") * len(str(max(1, self.blockCount())))

        def _margins(self, *_):
            self.setViewportMargins(self.gutter_width(), 0, 0, 0)

        def _scrolled(self, rect, dy):
            if dy:
                self.gutter.scroll(0, dy)
            else:
                self.gutter.update(0, rect.y(), self.gutter.width(), rect.height())

        def resizeEvent(self, event):
            super().resizeEvent(event)
            cr = self.contentsRect()
            self.gutter.setGeometry(QRect(cr.left(), cr.top(), self.gutter_width(), cr.height()))

        def paint_gutter(self, event):
            p = QPainter(self.gutter)
            p.fillRect(event.rect(), QColor("#0d1117"))
            p.setPen(QColor("#6e7681"))
            p.setFont(self.font())
            block = self.firstVisibleBlock()
            number = block.blockNumber()
            top = round(self.blockBoundingGeometry(block).translated(self.contentOffset()).top())
            height = self.fontMetrics().height()
            while block.isValid() and top <= event.rect().bottom():
                bottom = top + round(self.blockBoundingRect(block).height())
                if block.isVisible() and bottom >= event.rect().top():
                    p.drawText(0, top, self.gutter.width() - 8, height, Qt.AlignmentFlag.AlignRight, str(number + 1))
                block, top, number = block.next(), bottom, number + 1
            p.end()

        def lines(self):
            """The selected lines (1-based, inclusive), or (cursor line, cursor line) without a selection."""
            c = self.textCursor()
            doc = self.document()
            a = doc.findBlock(c.selectionStart()).blockNumber() + 1
            end_block = doc.findBlock(c.selectionEnd())
            b = end_block.blockNumber() + 1
            if c.hasSelection() and b > a and c.selectionEnd() == end_block.position():
                b -= 1                              # a selection ending at a line's start doesn't take that line
            return a, b, c.hasSelection()

        def show_lines(self, start, end):
            doc = self.document()
            first, last = doc.findBlockByNumber(max(0, start - 1)), doc.findBlockByNumber(max(0, end - 1))
            if not first.isValid():
                return
            c = QTextCursor(first)
            if last.isValid():
                c.setPosition(last.position() + max(0, last.length() - 1), QTextCursor.MoveMode.KeepAnchor)
            self.setTextCursor(c)
            self.centerCursor()

    def fmt(color, bold=False, italic=False):
        f = QTextCharFormat()
        f.setForeground(QColor(color))
        if bold:
            f.setFontWeight(QFont.Weight.Bold)
        f.setFontItalic(italic)
        return f

    class Colors(QSyntaxHighlighter):
        """One per document (a second one on the same document would paint on top): `mode` switches the language."""

        def __init__(self, doc):
            super().__init__(doc)
            self.doc_fmt = fmt("#a5d6ff")
            self.python, self.rules = False, []

        def mode(self, python, plain=False):
            words = PY_KEYWORDS if python else OTHER_KEYWORDS
            self.python = python and not plain
            self.rules = [] if plain else [       # (pattern, format, group painted)
                (re.compile(r"\b(?:" + "|".join(words) + r")\b"), fmt("#ff7b72"), 0),
                (re.compile(r"\b\d+(?:\.\d+)?\b"), fmt(BLUE), 0),
                (re.compile(r"\b(?:def|class|function)\s+(\w+)"), fmt(PURPLE, bold=True), 1),
                (re.compile(r"@\w+(?:\.\w+)*"), fmt(AMBER), 0),
                (re.compile(r"\"[^\"\\\n]*(?:\\.[^\"\\\n]*)*\"|'[^'\\\n]*(?:\\.[^'\\\n]*)*'"), fmt("#a5d6ff"), 0),
                (re.compile(r"#.*$" if python else r"//.*$|^\s*#.*$"), fmt("#8b949e", italic=True), 0),
            ]

        def highlightBlock(self, text):
            for rx, f, g in self.rules:
                for m in rx.finditer(text):
                    self.setFormat(m.start(g), m.end(g) - m.start(g), f)
            if not self.python:
                return
            # triple-quoted strings across lines: state 1 = inside """, 2 = inside '''
            self.setCurrentBlockState(0)
            pos, state = 0, self.previousBlockState()
            while True:
                if state in (1, 2):
                    quote = '"""' if state == 1 else "'''"
                    end = text.find(quote, pos)
                    if end < 0:
                        self.setFormat(pos, len(text) - pos, self.doc_fmt)
                        self.setCurrentBlockState(state)
                        return
                    self.setFormat(pos, end + 3 - pos, self.doc_fmt)
                    pos, state = end + 3, 0
                m = re.compile(r'"""|\'\'\'').search(text, pos)
                if not m:
                    return
                state = 1 if m.group(0) == '"""' else 2
                self.setFormat(m.start(), 3, self.doc_fmt)
                pos = m.end()

    class Files(QSortFilterProxyModel):
        """The sandbox's skipped folders (.git, node_modules, __pycache__...) are hidden; folders first."""

        def filterAcceptsRow(self, row, parent):
            src = self.sourceModel()
            idx = src.index(row, 0, parent)
            return not (src.isDir(idx) and src.fileName(idx) in cw.SKIP_DIRS)

        def lessThan(self, left, right):
            src = self.sourceModel()
            ld, rd = src.isDir(left), src.isDir(right)
            if ld != rd:
                return ld
            return src.fileName(left).lower() < src.fileName(right).lower()

    win = QWidget()
    win.setWindowTitle("Umay · Coding mode")
    win.resize(1440, 860)

    folder = QLabel("No folder")
    folder.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    pick = QPushButton("Pick folder...")
    new_chat = QPushButton("New chat")
    new_chat.setToolTip("Start the conversation again: the coding model forgets this folder's chat.")
    voice = QPushButton("Voice → coding: OFF")
    voice.setObjectName("voice")
    voice.setCheckable(True)
    voice.setToolTip("OFF: voice goes to the normal Umay and this window is for typing. ON: everything you say goes here.")
    notice = QLabel("")
    notice.setObjectName("notice")
    notice.setWordWrap(True)

    # left: files and outline
    fs = QFileSystemModel()
    fs.setFilter(QDir.Filter.AllEntries | QDir.Filter.NoDotAndDotDot | QDir.Filter.Hidden)
    files = Files()
    files.setSourceModel(fs)
    files.setDynamicSortFilter(True)
    tree = QTreeView()
    tree.setModel(files)
    for col in (1, 2, 3):
        tree.hideColumn(col)
    tree.setHeaderHidden(True)
    tree.setSortingEnabled(True)
    tree.sortByColumn(0, Qt.SortOrder.AscendingOrder)
    tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
    outline = QTreeWidget()
    outline.setHeaderLabel("Outline")
    outline.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
    left = QSplitter(Qt.Orientation.Vertical)
    left.addWidget(tree)
    left.addWidget(outline)
    left.setSizes([520, 300])

    # middle: the file, changes, progress
    path_label = QLabel("Click a file on the left.")
    path_label.setObjectName("path")
    ask = QPushButton("Ask about this  (Ctrl+L)")
    ask.setToolTip("Point the next task at the selection, the outline item under the cursor, or the whole file.")
    ask.setEnabled(False)
    view = CodeView()
    view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
    colors = Colors(view.document())
    file_page = QWidget()
    fl = QVBoxLayout(file_page)
    fl.setContentsMargins(0, 4, 0, 0)
    head = QHBoxLayout()
    head.addWidget(path_label, 1)
    head.addWidget(ask)
    fl.addLayout(head)
    fl.addWidget(view, 1)
    log = QPlainTextEdit()
    log.setReadOnly(True)
    changes = QTextEdit()
    changes.setReadOnly(True)
    tabs = QTabWidget()
    tabs.addTab(file_page, "File")
    tabs.addTab(changes, "Changes")
    tabs.addTab(log, "Progress")

    # right: the chat and the task
    talk = QTextBrowser()
    talk.setOpenExternalLinks(False)
    summary = QLabel("")
    summary.setWordWrap(True)
    keep = QPushButton("✔  Keep")
    keep.setObjectName("keep")
    undo = QPushButton("✖  Undo")
    undo.setObjectName("undo")
    ref_label = QLabel("")
    ref_label.setObjectName("ref")
    ref_label.setWordWrap(True)
    ref_clear = QPushButton("✕")
    ref_clear.setToolTip("Don't point the task at this place.")
    task = QLineEdit()
    task.setPlaceholderText("Ask a question or give a task...")
    go = QPushButton("Send")
    stop = QPushButton("Stop")
    right = QWidget()
    rl = QVBoxLayout(right)
    rl.setContentsMargins(0, 0, 0, 0)
    rl.addWidget(talk, 1)
    rl.addWidget(summary)
    decide = QHBoxLayout()
    decide.addWidget(keep, 1)
    decide.addWidget(undo, 1)
    rl.addLayout(decide)
    refrow = QHBoxLayout()
    refrow.addWidget(ref_label, 1)
    refrow.addWidget(ref_clear)
    rl.addLayout(refrow)
    box = QHBoxLayout()
    box.addWidget(task, 1)
    box.addWidget(go)
    box.addWidget(stop)
    rl.addLayout(box)

    split = QSplitter(Qt.Orientation.Horizontal)
    split.addWidget(left)
    split.addWidget(tabs)
    split.addWidget(right)
    split.setSizes([280, 640, 520])

    top = QHBoxLayout()
    top.addWidget(folder, 1)
    top.addWidget(pick)
    top.addWidget(new_chat)
    top.addWidget(voice)
    lay = QVBoxLayout(win)
    lay.addLayout(top)
    lay.addWidget(notice)
    lay.addWidget(split, 1)

    current = {"state": {}, "root": None, "file": None, "items": [], "ref": None, "chat": None, "turns": -1}
    watcher = QFileSystemWatcher()

    # --- files ---

    def rel(path):
        try:
            return Path(path).resolve().relative_to(Path(current["root"]).resolve()).as_posix()
        except (ValueError, TypeError, OSError):
            return None

    def set_root(root):
        current["root"] = root
        close_file()
        tree.setVisible(bool(root))             # no folder: no tree (an empty root would list the drives)
        if root:
            tree.setRootIndex(files.mapFromSource(fs.setRootPath(root)))

    def close_file():
        if watcher.files():
            watcher.removePaths(watcher.files())
        current.update(file=None, items=[])
        view.setPlainText("")
        outline.clear()
        path_label.setText("Click a file on the left.")
        ask.setEnabled(False)

    def load_text(path):
        p = Path(path)
        if cw.secret(p):
            return None, "(A secrets file: not shown here, and the coding model never reads it.)"
        try:
            if p.stat().st_size > SHOW_BYTES:
                return None, "(Too big to show.)"
            data = p.read_bytes()
        except OSError as e:
            return None, f"(Can't read it: {e})"
        if b"\0" in data[:4096]:
            return None, "(Not a text file.)"
        return data.decode("utf-8", errors="replace"), ""

    def open_file(path, keep_place=False):
        text, problem = load_text(path)
        place = view.verticalScrollBar().value() if keep_place else 0
        if watcher.files():
            watcher.removePaths(watcher.files())
        current["file"] = str(path)
        name = rel(path) or Path(path).name
        path_label.setText(name)
        if text is None:
            colors.mode(False, plain=True)
            view.setPlainText(problem)
            current["items"] = []
            ask.setEnabled(False)
        else:
            colors.mode(Path(path).suffix.lower() in (".py", ".pyw"), plain=Path(path).suffix.lower() in (".txt", ".log"))
            view.setPlainText(text)
            try:
                current["items"] = outline_of(path, text)
            except Exception:  # noqa: BLE001 - an outline is a help, never a reason not to show the file
                current["items"] = []
            ask.setEnabled(True)
            watcher.addPath(str(path))
        fill_outline()
        view.verticalScrollBar().setValue(place)
        if not keep_place:          # the owner's click; a reload (the model wrote the file) leaves Progress / Changes up
            tabs.setCurrentWidget(file_page)

    def fill_outline():
        outline.clear()
        parents = {}
        icons = {"class": "◆ ", "def": "ƒ ", "function": "ƒ ", "imports": "⇢ ", "heading": "# "}
        for it in current["items"]:
            node = QTreeWidgetItem([icons.get(it["kind"], "• ") + it["name"]])
            node.setData(0, Qt.ItemDataRole.UserRole, it)
            node.setToolTip(0, f"lines {it['start']}-{it['end']}")
            parent = next((parents[d] for d in range(it["depth"] - 1, -1, -1) if d in parents), None)
            (parent.addChild(node) if parent is not None else outline.addTopLevelItem(node))
            parents[it["depth"]] = node
            for d in [d for d in parents if d > it["depth"]]:
                del parents[d]
        outline.expandAll()

    def file_changed(path):
        if current["file"] and Path(path) == Path(current["file"]):
            QTimer.singleShot(250, lambda: open_file(current["file"], keep_place=True) if Path(current["file"]).is_file() else None)

    # --- pointing a task at a place ---

    def set_ref(ref):
        current["ref"] = ref
        ref_label.setText(("📎 " + ref_text(ref)) if ref else "")
        ref_label.setVisible(bool(ref))
        ref_clear.setVisible(bool(ref))
        if ref:
            task.setFocus()

    def ref_for_view():
        if not current["file"]:
            return None
        path = rel(current["file"])
        if not path:
            return None
        a, b, selected = view.lines()
        if selected:
            it = item_at(current["items"], a)
            inside = it if it and it["start"] <= a and b <= it["end"] else None
            return {"path": path, "start": a, "end": b, "name": (inside["name"] if inside else "")}
        it = item_at(current["items"], a)
        if it:
            return {"path": path, "start": it["start"], "end": it["end"], "name": f"{it['kind']} {it['name']}"}
        return {"path": path, "start": 0, "end": 0, "name": ""}

    def ref_for_item(node):
        it = node.data(0, Qt.ItemDataRole.UserRole) if node else None
        path = rel(current["file"]) if current["file"] else None
        if not it or not path:
            return None
        name = it["name"] if it["kind"] in ("imports", "heading") else f"{it['kind']} {it['name']}"
        return {"path": path, "start": it["start"], "end": it["end"], "name": name}

    def ask_view():
        ref = ref_for_view()
        if ref:
            set_ref(ref)

    def tree_menu(pos):
        idx = tree.indexAt(pos)
        if not idx.isValid():
            return
        path = fs.filePath(files.mapToSource(idx))
        r = rel(path)
        if not r or cw.secret(path):
            return
        menu = QMenu(tree)
        menu.addAction("Ask about this " + ("folder" if Path(path).is_dir() else "file"),
                       lambda: set_ref({"path": r, "start": 0, "end": 0, "name": ""}))
        menu.exec(tree.viewport().mapToGlobal(pos))

    def outline_menu(pos):
        node = outline.itemAt(pos)
        ref = ref_for_item(node)
        if not ref:
            return
        menu = QMenu(outline)
        menu.addAction("Ask about this", lambda: set_ref(ref))
        menu.exec(outline.viewport().mapToGlobal(pos))

    def view_menu(pos):
        menu = view.createStandardContextMenu()
        if current["file"] and ask.isEnabled():
            first = menu.actions()[0] if menu.actions() else None
            act = QAction("Ask about this", menu)
            act.triggered.connect(ask_view)
            menu.insertAction(first, act)
            if first is not None:
                menu.insertSeparator(first)
        menu.exec(view.viewport().mapToGlobal(pos))

    def tree_clicked(idx):
        path = fs.filePath(files.mapToSource(idx))
        if Path(path).is_file():
            open_file(path)

    def outline_clicked(node):
        it = node.data(0, Qt.ItemDataRole.UserRole)
        if it:
            view.show_lines(it["start"], it["end"])

    # --- Umay's snapshots ---

    def render_chat(state):
        page = chat_html(state.get("chat") or {}, busy=bool(state.get("busy")))
        if page == current["chat"]:
            return
        bar = talk.verticalScrollBar()
        at_end = bar.value() >= bar.maximum() - 30
        count = len((state.get("chat") or {}).get("turns") or [])
        place = bar.value()
        talk.setHtml(page)
        current["chat"] = page
        if at_end or count != current["turns"]:
            bar.setValue(bar.maximum())
        else:
            bar.setValue(place)
        current["turns"] = count

    def render(state):
        current["state"] = state
        busy, pending = state.get("busy"), state.get("pending")
        root = state.get("folder") or ""
        if root != (current["root"] or ""):
            set_root(root)
            set_ref(None)
        folder.setText(root or "No folder")
        notice.setText(state.get("notice") or "")
        notice.setVisible(bool(state.get("notice")))
        voice.blockSignals(True)
        voice.setChecked(bool(state.get("voice_on")))
        voice.setText("Voice → coding: " + ("ON" if state.get("voice_on") else "OFF"))
        voice.blockSignals(False)
        log.setPlainText("\n".join(state.get("log") or []))
        log.verticalScrollBar().setValue(log.verticalScrollBar().maximum())
        render_chat(state)
        if pending:
            rows = state.get("changes") or []
            head_html = "".join(f'<div><b>{r[0]}</b> — {r[1]} (<span style="color:{GREEN}">+{r[2]}</span> '
                                f'<span style="color:{PINK}">-{r[3]}</span>)</div>' for r in rows)
            changes.setHtml(head_html + diff_html(state.get("diff") or ""))
            if not current.get("pending"):      # it just became pending: show the diff once
                tabs.setCurrentWidget(changes)
            text = "" if rows else "No file differs now. "
            summary.setText(text + "Try it, then Keep (the change stays) or Undo (everything goes back). "
                                   "Files a test run changed may not come back.")
        else:
            changes.setPlainText("")
            summary.setText("")
            if busy and tabs.currentWidget() is changes:
                tabs.setCurrentWidget(log)
        current["pending"] = bool(pending)
        folding = bool(state.get("folding"))
        summary.setVisible(bool(pending))
        keep.setVisible(bool(pending))
        undo.setVisible(bool(pending))
        asking = state.get("question") or ""     # the model's question: the task box takes the answer meanwhile
        task.setEnabled(bool(asking) or (not busy and not pending and not folding))
        go.setEnabled(bool(asking) or (not busy and not pending and not folding and bool(root)))
        task.setPlaceholderText("Your answer to its question..." if asking else "Ask a question or give a task...")
        if asking:
            notice.setText("The coding model asks you: " + asking)
            notice.setVisible(True)
            if not current.get("asking"):
                task.setFocus()
        current["asking"] = bool(asking)
        stop.setVisible(bool(busy))
        pick.setEnabled(not busy and not pending and not folding)
        new_chat.setEnabled(not busy and not folding and bool(root))
        if folding:
            notice.setText("Summarizing the earlier conversation... (Keep / Undo work meanwhile)")
            notice.setVisible(True)
        if state.get("loading") and not busy:
            notice.setText((state.get("notice") + "\n" if state.get("notice") else "")
                           + "The coding model is loading. You can type the task now; it starts as soon as the model is up.")
            notice.setVisible(True)
        if not state.get("llama", True):
            notice.setText("The coding model is not set up (UMAY_LLAMA_EXE / UMAY_LLAMA_MODEL).")
            notice.setVisible(True)

    def got(msg):
        if "state" in msg:
            render(msg["state"])
        elif "log" in msg:
            log.appendPlainText(msg["log"])
        elif msg.get("front"):
            win.showNormal()
            win.raise_()
            win.activateWindow()
        elif msg.get("close"):
            app.quit()

    def submit():
        text = task.text().strip()
        if text:
            task.clear()
            event = {"event": "task", "text": text}
            if current["ref"]:
                event["ref"] = current["ref"]
            set_ref(None)
            send(event)

    def choose():
        start = current["state"].get("folder") or ""
        picked = QFileDialog.getExistingDirectory(win, "Pick the project folder", start)
        if picked:
            send({"event": "folder", "folder": picked})

    feed.got.connect(got)
    feed.ended.connect(app.quit)
    go.clicked.connect(submit)
    task.returnPressed.connect(submit)
    pick.clicked.connect(choose)
    new_chat.clicked.connect(lambda: send({"event": "new_chat"}))
    keep.clicked.connect(lambda: send({"event": "keep"}))
    undo.clicked.connect(lambda: send({"event": "revert"}))
    stop.clicked.connect(lambda: send({"event": "stop"}))
    voice.toggled.connect(lambda on: send({"event": "voice", "on": bool(on)}))
    tree.clicked.connect(tree_clicked)
    tree.customContextMenuRequested.connect(tree_menu)
    outline.itemClicked.connect(outline_clicked)
    outline.itemDoubleClicked.connect(lambda node: (lambda r: set_ref(r) if r else None)(ref_for_item(node)))
    outline.customContextMenuRequested.connect(outline_menu)
    view.customContextMenuRequested.connect(view_menu)
    ask.clicked.connect(ask_view)
    ref_clear.clicked.connect(lambda: set_ref(None))
    watcher.fileChanged.connect(file_changed)
    QShortcut(QKeySequence("Ctrl+L"), win, activated=lambda: ask_view() if ask.isEnabled() else None)
    set_root("")
    set_ref(None)

    watch = QTimer()
    watch.timeout.connect(lambda: app.quit() if parent_pid and not psutil.pid_exists(parent_pid) else None)
    watch.start(3000)

    threading.Thread(target=read, daemon=True).start()
    win.show()
    send({"event": "ready"})
    return app.exec()


if __name__ == "__main__":
    sys.exit(main(int(sys.argv[-1]) if sys.argv[-1].isdigit() else 0))
