"""Team mode's window, the Qt view (team_window.py starts it and holds the logic; read its docstring first).

- Claude's terminal: a QWebEngineView with xterm.js (team_ui/, vendored: @xterm/xterm 6.0.0 + @xterm/addon-fit 0.11.0,
  MIT, checked against the npm registry's sha512). The program runs in a ConPTY (pywinpty). Its output is read on a
  thread, handed to the GUI thread by a signal and written to xterm in batches (FLUSH_MS); keys and size come back
  through a QWebChannel. The pseudo-terminal is started only once xterm knows its size, and ended (forced) when the
  window closes, so no Claude is left behind.
- The workers' cells: refreshed every REFRESH_MS from team_core's task folders (team_window.cells): header, answer,
  live log. A click on a pane opens it over the window (Big), kept current; Esc closes it.
- The bottom pane: a cmd terminal (shell_command(): COMSPEC or cmd.exe) in the project folder, the same Terminal class, its own ConPTY, stopped on close. Above it, buttons open an admin
  PowerShell or cmd. No sudo (the owner keeps it off): if this window runs as admin, the shell opens in an AdminDock
  pane (a QDockWidget that floats, snaps to a window edge when dragged over it and stays there; closing it ends the
  shell); otherwise it opens in its own admin window through a UAC prompt (ShellExecute "runas" on conhost.exe),
  tied to the Team window (FOLLOW_CS): above it, hidden with it, and moving with it, so it keeps the place it was
  dropped on.
"""
import base64
import ctypes
import json
import os
import subprocess
import threading

from PySide6.QtCore import QObject, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QColor, QFont, QKeySequence, QPalette, QShortcut, QTextCursor
from PySide6.QtWebChannel import QWebChannel
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import (QApplication, QDockWidget, QFrame, QGridLayout, QHBoxLayout, QLabel, QMainWindow,
                               QPlainTextEdit, QPushButton, QScrollArea, QSplitter, QVBoxLayout, QWidget)

import team_window as tw

FLUSH_MS = 20
REFRESH_MS = 500
TYPE_DELAY_MS = 15000      # --type waits for Claude Code to be up (it starts in ~5-10 s)
LOG_KEEP = 4000            # lines a cell's log pane keeps
BG, FG, DIM, EDGE = "#000000", "#d8d8d8", "#8a8a8a", "#2a2a2a"
MONO = "Cascadia Mono, Consolas, monospace"

PAGE = """<!doctype html><html><head><meta charset="utf-8"><link rel="stylesheet" href="xterm.css">
<style>html,body{margin:0;height:100%;background:#000;overflow:hidden}#t{position:absolute;inset:4px}</style>
<script src="qrc:///qtwebchannel/qwebchannel.js"></script><script src="xterm.js"></script><script src="addon-fit.js"></script>
</head><body><div id="t"></div><script>
const term = new Terminal({cursorBlink: true, fontFamily: "Cascadia Mono, Consolas, monospace", fontSize: 13,
                           scrollback: 5000, theme: {background: "#000000"}});
const fit = new FitAddon.FitAddon();
term.loadAddon(fit);
term.open(document.getElementById("t"));
window.feed = function (s) {
  const b = atob(s); const u = new Uint8Array(b.length);
  for (let i = 0; i < b.length; i++) u[i] = b.charCodeAt(i);
  term.write(u);
};
new QWebChannel(qt.webChannelTransport, function (ch) {
  const bridge = ch.objects.bridge;
  term.onData(function (d) { bridge.input(d); });
  const doFit = function () { fit.fit(); bridge.resize(term.cols, term.rows); };
  window.addEventListener("resize", doFit);
  doFit();
  term.focus();
});
</script></body></html>"""


def _mono(size=10):
    font = QFont("Cascadia Mono")
    font.setStyleHint(QFont.Monospace)
    font.setPointSize(size)
    return font


def shell_command():
    """Return the shell command as a one-item list (COMSPEC, or cmd.exe)."""
    comspec = os.environ.get("COMSPEC")
    return [comspec] if comspec else ["cmd.exe"]


ADMIN_SHELLS = {"PowerShell": ["powershell.exe", "-NoLogo"], "cmd": None}   # None: shell_command()


def admin_shell(name):
    """The argv of an admin button's shell."""
    return list(ADMIN_SHELLS[name] or shell_command())


def is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


# Runs first in the admin window, on the elevated side (a normal window may not move an admin one): the Team window
# becomes the console window's owner, so it stays above the Team window (not above other programs) and hides with it;
# it starts over the Team window's middle; a background thread moves it by every step the Team window moves, so it
# keeps the place the owner dropped it on, also across screens. When the Team window is gone it stops following.
FOLLOW_CS = """
using System; using System.Runtime.InteropServices; using System.Threading;
public static class UmayTeamFollow {
  [StructLayout(LayoutKind.Sequential)] public struct RECT { public int L, T, R, B; }
  [DllImport("kernel32.dll")] static extern IntPtr GetConsoleWindow();
  [DllImport("user32.dll")] static extern bool GetWindowRect(IntPtr h, out RECT r);
  [DllImport("user32.dll")] static extern bool IsWindow(IntPtr h);
  [DllImport("user32.dll")] static extern bool SetWindowPos(IntPtr h, IntPtr a, int x, int y, int cx, int cy, uint f);
  [DllImport("user32.dll", EntryPoint = "SetWindowLongPtrW")] static extern IntPtr SetOwner(IntPtr h, int i, IntPtr v);
  public static void Start(long team) {
    IntPtr t = new IntPtr(team), me = GetConsoleWindow();
    RECT tr, mr;
    if (me == IntPtr.Zero || !GetWindowRect(t, out tr)) return;
    SetOwner(me, -8, t);
    GetWindowRect(me, out mr);
    SetWindowPos(me, IntPtr.Zero, (tr.L + tr.R - (mr.R - mr.L)) / 2, (tr.T + tr.B - (mr.B - mr.T)) / 2, 0, 0, 0x15);
    new Thread(() => {
      while (IsWindow(t)) {
        Thread.Sleep(15);
        RECT nt;
        if (!GetWindowRect(t, out nt)) break;
        if (nt.L != tr.L || nt.T != tr.T) {
          GetWindowRect(me, out mr);
          SetWindowPos(me, IntPtr.Zero, mr.L + nt.L - tr.L, mr.T + nt.T - tr.T, 0, 0, 0x15);
        }
        tr = nt;
      }
    }) { IsBackground = true }.Start();
  }
}
"""


def admin_script(name, folder, team=0):
    """The PowerShell script of a separate admin window: tie it to the Team window `team` (its HWND; 0 = none),
    go to `folder`, then the shell (for cmd: cmd.exe in the same console window)."""
    quoted = str(folder).replace("'", "''")
    lines = []
    if team:
        lines += ["Add-Type -TypeDefinition @'", FOLLOW_CS.strip(), "'@", f"[UmayTeamFollow]::Start({int(team)})"]
    lines += [f"$Host.UI.RawUI.WindowTitle = '{name} (admin)  {quoted}'", f"Set-Location -LiteralPath '{quoted}'"]
    if name != "PowerShell":
        shell = shell_command()[0].replace("'", "''")
        lines.append(f"Start-Process -FilePath '{shell}' -WorkingDirectory '{quoted}' -NoNewWindow -Wait; exit")
    return "\n".join(lines)


def elevated_args(name, folder, team=0):
    """(exe, parameters) for a separate admin window in `folder`, tied to the Team window. conhost.exe explicitly: with
    Windows Terminal as the default terminal the shell would land in a tab whose window it cannot move. The script goes as
    -EncodedCommand, so no quoting can break it. No sudo: the owner keeps it off (2026-12-03)."""
    encoded = base64.b64encode(admin_script(name, folder, team).encode("utf-16-le")).decode("ascii")
    return "conhost.exe", f"powershell.exe -NoLogo -NoExit -EncodedCommand {encoded}"


def run_elevated(name, folder, team=0):
    """Opens the admin shell in its own window (UAC prompt), tied to the Team window `team` (HWND). Returns False
    when the prompt was refused."""
    exe, params = elevated_args(name, folder, team)
    return ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, str(folder), 1) > 32


class Bridge(QObject):
    """xterm.js <-> the pseudo-terminal."""
    output = Signal(str)          # from the reader thread to the GUI thread
    ended = Signal(int)

    def __init__(self, command, folder, env):
        super().__init__()
        self.command, self.folder, self.env = command, folder, env
        self.pty = None
        self.pending = []
        self.page = None

    @Slot(str)
    def input(self, data):
        if self.pty is not None and self.pty.isalive():
            self.pty.write(data)

    @Slot(int, int)
    def resize(self, cols, rows):
        cols, rows = max(20, int(cols)), max(5, int(rows))
        if self.pty is None:
            self._start(cols, rows)
        elif self.pty.isalive():
            self.pty.setwinsize(rows, cols)

    def _start(self, cols, rows):
        from winpty import PtyProcess
        try:
            self.pty = PtyProcess.spawn(self.command, cwd=self.folder, env=self.env, dimensions=(rows, cols))
        except Exception as e:      # shown in the terminal itself: the owner sees why nothing runs
            self.output.emit(f"\r\nCould not start {self.command[0]}: {type(e).__name__}: {e}\r\n")
            return
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        while True:
            try:
                data = self.pty.read(65536)
            except EOFError:
                break
            except Exception:
                break
            if data:
                self.output.emit(data)
        code = self.pty.exitstatus if self.pty is not None else -1
        self.output.emit("\r\n[the session ended]\r\n")
        self.ended.emit(code if isinstance(code, int) else -1)

    def send_text(self, text):
        """Text sent as if typed (`--type`, tests): a bracketed paste, then Enter a moment later (an Enter inside the paste is text)."""
        if self.pty is None or not self.pty.isalive():
            return
        self.pty.write(tw.paste(text))
        QTimer.singleShot(80, lambda: self.pty.isalive() and self.pty.write("\r"))

    def stop(self):
        if self.pty is not None and self.pty.isalive():
            try:
                self.pty.terminate(force=True)
            except Exception:
                pass


class Pane(QPlainTextEdit):
    clicked = Signal()

    def __init__(self):
        super().__init__()
        self.setReadOnly(True)
        self.setFont(_mono(9))
        self.setLineWrapMode(QPlainTextEdit.WidgetWidth)
        self.setStyleSheet(f"QPlainTextEdit{{background:{BG};color:{FG};border:1px solid {EDGE};}}")
        self.setMaximumBlockCount(LOG_KEEP)

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        if not self.textCursor().hasSelection():
            self.clicked.emit()


class Cell(QFrame):
    """One worker: header, its answer to Claude, its live terminal."""
    open_big = Signal(str, object)       # title, the pane whose text the big view mirrors

    def __init__(self, worker):
        super().__init__()
        self.worker = worker
        self.tail = tw.LogTail()
        self.setStyleSheet(f"QFrame{{background:{BG};border:1px solid {EDGE};}}")
        self.header = QLabel(worker)
        self.header.setStyleSheet(f"color:{DIM};border:none;padding:2px 4px;")
        self.header.setFont(_mono(9))
        self.answer, self.log = Pane(), Pane()
        self.answer.clicked.connect(lambda: self.open_big.emit(f"{self.worker}: answer to Claude", self.answer))
        self.log.clicked.connect(lambda: self.open_big.emit(f"{self.worker}: terminal", self.log))
        panes = QHBoxLayout()
        panes.setContentsMargins(0, 0, 0, 0)
        panes.addWidget(self.answer)
        panes.addWidget(self.log)
        box = QVBoxLayout(self)
        box.setContentsMargins(2, 2, 2, 2)
        box.setSpacing(2)
        box.addWidget(self.header)
        box.addLayout(panes, 1)
        self.setMinimumHeight(180)

    def update_from(self, task):
        self.header.setText(tw.header_text(self.worker, task))
        report = tw.read_report(task) if task is not None and task.get("state") != "working" else None
        text = tw.answer_text(task, report)
        if self.answer.toPlainText() != text:
            self.answer.setPlainText(text)
        new, reset = self.tail.read(tw.log_path(task))
        if reset:
            self.log.clear()
        if new:
            bar = self.log.verticalScrollBar()
            at_end = bar.value() >= bar.maximum() - 2
            self.log.moveCursor(QTextCursor.End)
            self.log.insertPlainText(new)
            if at_end:
                bar.setValue(bar.maximum())


class Big(QWidget):
    """A pane over the whole window; Esc closes it."""

    def __init__(self, parent):
        super().__init__(parent)
        self.source = None
        self.setAutoFillBackground(True)
        pal = self.palette()
        pal.setColor(QPalette.Window, QColor(BG))
        self.setPalette(pal)
        self.title = QLabel()
        self.title.setStyleSheet(f"color:{DIM};padding:4px;")
        self.title.setFont(_mono(10))
        self.text = Pane()
        self.text.setFont(_mono(11))
        box = QVBoxLayout(self)
        box.addWidget(self.title)
        box.addWidget(self.text, 1)
        self.hide()

    def show_pane(self, title, source):
        self.source = source
        self.title.setText(f"{title}    (Esc closes)")
        self.text.setPlainText(source.toPlainText())
        self.text.verticalScrollBar().setValue(self.text.verticalScrollBar().maximum())
        self.setGeometry(self.parent().rect())
        self.show()
        self.raise_()

    def refresh(self):
        if self.isVisible() and self.source is not None and self.text.toPlainText() != self.source.toPlainText():
            bar = self.text.verticalScrollBar()
            at_end = bar.value() >= bar.maximum() - 2
            self.text.setPlainText(self.source.toPlainText())
            if at_end:
                bar.setValue(bar.maximum())


class Terminal(QWebEngineView):
    """Terminal: xterm.js in a QWebEngineView, fed by the Bridge's output in batches."""

    def __init__(self, command, folder, env):
        super().__init__()
        self.bridge = Bridge(command, folder, env)
        self.page().setBackgroundColor(QColor(BG))
        channel = QWebChannel(self.page())
        channel.registerObject("bridge", self.bridge)
        self.page().setWebChannel(channel)
        self.setHtml(PAGE, QUrl.fromLocalFile(str(tw.UI_DIR) + "/"))
        self._out = []
        self.bridge.output.connect(self._out.append)

    def flush(self):
        if not self._out:
            return
        data, self._out[:] = "".join(self._out), []
        b64 = base64.b64encode(data.encode("utf-8")).decode("ascii")
        self.page().runJavaScript(f"window.feed && window.feed({json.dumps(b64)})")


class AdminDock(QDockWidget):
    """An admin shell in a dock pane: it floats where it is dropped, or snaps to an edge of the window when dragged
    over it, and stays there. Closing it ends the shell."""
    closed = Signal(object)

    def __init__(self, name, command, folder, parent):
        super().__init__(f"{name} (admin)", parent)
        self.term = Terminal(command, folder, dict(os.environ))
        self.setWidget(self.term)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setFeatures(QDockWidget.DockWidgetClosable | QDockWidget.DockWidgetMovable
                         | QDockWidget.DockWidgetFloatable)
        self.setAllowedAreas(Qt.AllDockWidgetAreas)
        self.setStyleSheet(f"QDockWidget{{color:{FG};}} QDockWidget::title{{background:{EDGE};padding:4px;}}")

    def stop(self):
        self.term.bridge.stop()

    def closeEvent(self, event):
        self.stop()
        self.closed.emit(self)
        super().closeEvent(event)


class Window(QMainWindow):
    def __init__(self, command, folder, coders, child_env):
        super().__init__()
        self.setWindowTitle("Umay Team")
        self.coders = coders
        self.cells = {}
        self.setStyleSheet(f"QMainWindow{{background:{BG};}} QSplitter::handle{{background:{EDGE};}}")

        self.view = Terminal(command, folder, child_env)
        self.bridge = self.view.bridge
        self.flush = QTimer(self, interval=FLUSH_MS, timeout=self._flush_all)

        self.grid_host = QWidget()
        self.grid_host.setStyleSheet(f"background:{BG};")
        self.grid = QGridLayout(self.grid_host)
        self.grid.setContentsMargins(2, 2, 2, 2)
        self.grid.setSpacing(4)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(self.grid_host)
        scroll.setStyleSheet(f"QScrollArea{{background:{BG};border:none;}}")

        split = QSplitter(Qt.Horizontal)
        split.addWidget(self.view)
        split.addWidget(scroll)
        split.setSizes([700, 1100])

        self.folder = folder
        self.docks = []
        self.setDockOptions(QMainWindow.AnimatedDocks | QMainWindow.AllowNestedDocks | QMainWindow.AllowTabbedDocks)
        self.shell = Terminal(shell_command(), folder, dict(os.environ))
        self.flush.start()
        bottom = QWidget()
        blay = QVBoxLayout(bottom)
        blay.setContentsMargins(0, 0, 0, 0)
        blay.setSpacing(2)
        bar = QHBoxLayout()
        bar.setContentsMargins(2, 0, 2, 0)
        label = QLabel(f"cmd  {folder}")
        label.setFont(_mono(9))
        label.setStyleSheet(f"color:{DIM};")
        bar.addWidget(label)
        bar.addStretch(1)
        for name in ADMIN_SHELLS:
            button = QPushButton(f"{name} (admin)")
            button.setStyleSheet(f"QPushButton{{background:{EDGE};color:{FG};border:none;padding:3px 10px;}}"
                                 f"QPushButton:hover{{background:#3a3a3a;}}")
            button.clicked.connect(lambda _=False, n=name: self.open_admin(n))
            bar.addWidget(button)
        blay.addLayout(bar)
        blay.addWidget(self.shell, 1)
        central = QWidget()
        lay = QVBoxLayout(central)
        lay.setContentsMargins(4, 4, 4, 4)
        vsplit = QSplitter(Qt.Vertical)
        vsplit.addWidget(split)
        vsplit.addWidget(bottom)
        vsplit.setSizes([700, 200])
        lay.addWidget(vsplit, 1)
        self.setCentralWidget(central)

        self.big = Big(central)
        QShortcut(QKeySequence(Qt.Key_Escape), self, activated=self.big.hide)
        self.refresh_timer = QTimer(self, interval=REFRESH_MS, timeout=self.refresh)
        self.refresh_timer.start()
        self.refresh()

    def _flush_all(self):
        self.view.flush()
        self.shell.flush()
        for dock in self.docks:
            dock.term.flush()

    def open_admin(self, name, command=None):
        """An admin shell. When this window runs as admin: a new pane floating over the middle of the window, which
        snaps to an edge when dragged over it. Otherwise a separate admin window (UAC); Windows does not let a normal
        window hold an admin one, and sudo stays off. `command` forces a pane with that command (tests)."""
        if command is None and not is_admin():
            run_elevated(name, self.folder, int(self.winId()))
            return None
        dock = AdminDock(name, command or admin_shell(name), self.folder, self)
        dock.closed.connect(self._dock_closed)
        self.docks.append(dock)
        self.addDockWidget(Qt.RightDockWidgetArea, dock)
        dock.setFloating(True)
        dock.resize(900, 500)
        center = self.geometry().center()
        dock.move(center.x() - 450, center.y() - 250)
        dock.show()
        return dock

    def _dock_closed(self, dock):
        if dock in self.docks:
            self.docks.remove(dock)

    def stop_all(self):
        self.bridge.stop()
        self.shell.bridge.stop()
        for dock in list(self.docks):
            dock.stop()

    def refresh(self):
        try:
            current = tw.cells(tw.recent_tasks(), self.coders)
        except OSError:
            return
        if [name for name, _ in current] != list(self.cells):
            self._layout([name for name, _ in current])
        for name, task in current:
            self.cells[name].update_from(task)
        self.big.refresh()

    def _layout(self, names):
        for cell in self.cells.values():
            self.grid.removeWidget(cell)
        old, self.cells = self.cells, {}
        cols = tw.columns(len(names))
        for i, name in enumerate(names):
            cell = old.pop(name, None)
            if cell is None:
                cell = Cell(name)
                cell.open_big.connect(self.big.show_pane)
            self.cells[name] = cell
            self.grid.addWidget(cell, i // cols, i % cols)
        for cell in old.values():
            cell.deleteLater()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.big.isVisible():
            self.big.setGeometry(self.big.parent().rect())

    def closeEvent(self, event):
        self.stop_all()
        super().closeEvent(event)


def run(command, folder, coders=1, child_env=None, snapshot="", type_text=""):
    """`snapshot`: save the window as a PNG after a few seconds and quit; `type_text`: send it as if typed in the text
    box after TYPE_DELAY_MS (both for tests)."""
    app = QApplication.instance() or QApplication([])
    win = Window(command, folder, coders, child_env)
    win.resize(1800, 950)
    win.show()
    if type_text:
        QTimer.singleShot(TYPE_DELAY_MS, lambda: win.bridge.send_text(type_text))
    if snapshot:
        def shoot():
            win.grab().save(snapshot)
            win.close()
            app.quit()
        QTimer.singleShot(6000, shoot)
    code = app.exec()
    win.stop_all()
    return code
