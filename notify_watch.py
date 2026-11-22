"""Windows notifications while the owner is away (the owner, 2026-11-21: plan step 3): a toast from Outlook, Discord,
Teams, a browser's download and the like goes to watch_alerts.report, where a local model decides whether it is worth
a call (urgent), a Telegram message (important) or nothing (notable is dropped while away).

How: Windows' UserNotificationListener, read every POLL_SECONDS (its NotificationChanged event isn't offered to a
desktop process). Measured 2026-11-21 on this PC: access is "Allowed" for a plain process, no package identity
needed (the Settings switch "Let apps access your notifications" is on), and the list holds what the Action Center
shows. The toasts there when Umay starts are only learnt, never told.

What is skipped:
- everything while the owner is at the PC (they see the toast themselves; spoken aloud, every Discord line would be
  too much);
- SKIP_APPS (UMAY_NOTIFY_SKIP adds more, comma separated): WhatsApp (the owner: never watched, never a call; Umay's
  own WhatsApp Beta rings through it too), Phone Link (it copies the phone the owner carries), Umay, and Windows'
  own small tools;
- the same text again within REPEAT_MINUTES; more than PER_APP_HOUR reports of one app in an hour.
Toasts of one app that come together (BATCH_SECONDS) go as one event. Their text is outside text: it is only told,
never followed (no tool runs on it), and it reaches only local models (watch_alerts) and the owner's Telegram.
UMAY_NOTIFY_WATCH=off stops it. Log: %LOCALAPPDATA%\\Umay\\notifications.log (app and length only, not the text).
"""
import asyncio
import os
import threading
import time
from datetime import datetime

import paths

POLL_SECONDS = 3
BATCH_SECONDS = 45
REPEAT_MINUTES = 10
PER_APP_HOUR = 6
MAX_TEXT = 220
MAX_LINES = 3
SKIP_APPS = ("whatsapp", "whatsapp beta", "phone link", "telefon bağlantısı", "umay", "snipping tool",
             "ekran alıntısı aracı", "settings", "ayarlar")


def _log(text):
    try:
        with open(paths.voice_home().parent / "notifications.log", "a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {text}\n")
    except OSError:
        pass


def enabled():
    return os.environ.get("UMAY_NOTIFY_WATCH", "on").strip().lower() not in ("off", "0", "false", "no")


def skipped(app):
    extra = [a.strip().lower() for a in os.environ.get("UMAY_NOTIFY_SKIP", "").split(",") if a.strip()]
    name = (app or "").strip().lower()
    return not name or any(name == s or name.startswith(s + " ") for s in SKIP_APPS + tuple(extra))


def toast_text(lines):
    """The toast's text lines as one line: the first is its title, the rest its body; cut to MAX_TEXT."""
    lines = [" ".join(str(t).split()) for t in lines if str(t).strip()]
    text = ": ".join(lines[:1] + [" ".join(lines[1:])]) if len(lines) > 1 else (lines[0] if lines else "")
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT].rsplit(" ", 1)[0] + "..."


def fact_for(app, texts):
    """One event for a batch of one app's toasts."""
    texts = list(dict.fromkeys(t for t in texts if t))
    if not texts:
        return f"A new notification from {app}."
    if len(texts) == 1:
        return f"A new notification from {app}: {texts[0]}"
    shown = "; ".join(texts[:MAX_LINES]) + (f"; and {len(texts) - MAX_LINES} more" if len(texts) > MAX_LINES else "")
    return f"{len(texts)} new notifications from {app}: {shown}"


class Watch:
    """New toasts -> batches -> reports (pure: the toasts, the time and away come in; tests drive it)."""

    def __init__(self, report):
        self.report = report
        self.seen = None            # toast ids already handled (None: the first look only learns)
        self.batches = {}           # app -> {"at": first toast's time, "texts": [...]}
        self.recent = {}            # text -> when told
        self.sent = {}              # app -> [times told]

    def look(self, toasts, now, away):
        """toasts: [(id, app, [text lines])] as Windows lists them now."""
        ids = {t[0] for t in toasts}
        if self.seen is None:
            self.seen = ids
            return
        for tid, app, lines in toasts:
            if tid in self.seen:
                continue
            self.seen.add(tid)
            if skipped(app) or not away:
                continue
            text = toast_text(lines)
            if now - self.recent.get(text, -1e9) < REPEAT_MINUTES * 60:
                continue
            self.recent[text] = now
            self.batches.setdefault(app, {"at": now, "texts": []})["texts"].append(text)
        self.seen &= ids  # forget what Windows dropped (every new one was added above, so it stays)
        self.flush(now)

    def flush(self, now, force=False):
        for app, batch in list(self.batches.items()):
            if not force and now - batch["at"] < BATCH_SECONDS:
                continue
            del self.batches[app]
            told = [t for t in self.sent.get(app, []) if now - t < 3600]
            if len(told) >= PER_APP_HOUR:
                _log(f"{app}: {len(batch['texts'])} toast(s) not told: {PER_APP_HOUR} this hour already")
                self.sent[app] = told
                continue
            self.sent[app] = told + [now]
            _log(f"{app}: {len(batch['texts'])} toast(s), {sum(map(len, batch['texts']))} characters -> judged")
            self.report(fact_for(app, batch["texts"]))


async def _toasts():
    from winrt.windows.ui.notifications import KnownNotificationBindings, NotificationKinds
    from winrt.windows.ui.notifications.management import UserNotificationListener
    out = []
    for n in await UserNotificationListener.current.get_notifications_async(NotificationKinds.TOAST):
        try:
            app = n.app_info.display_info.display_name
        except Exception:
            app = ""
        lines = []
        try:
            binding = n.notification.visual.get_binding(KnownNotificationBindings.toast_generic)
            if binding is not None:
                lines = [e.text for e in binding.get_text_elements()]
        except Exception:
            pass
        out.append((n.id, app, lines))
    return out


def access():
    """Windows' answer: "allowed", "denied" or "unspecified" (the owner hasn't been asked)."""
    from winrt.windows.ui.notifications.management import UserNotificationListener
    return {0: "unspecified", 1: "allowed", 2: "denied"}.get(int(UserNotificationListener.current.get_access_status()), "?")


def _away():
    import companion
    import system_tools
    return system_tools.idle_seconds() >= companion.away_seconds()


def _report(fact):
    import watch_alerts
    watch_alerts.report(fact, "notification")


def _run():
    try:
        state = access()
    except Exception as e:
        _log(f"not watching: {type(e).__name__}: {e}")
        return
    if state != "allowed":
        _log(f"not watching: Windows says {state} (Settings > Privacy & security > Notifications)")
        return
    _log("watching")
    watch = Watch(_report)
    while True:
        try:
            watch.look(asyncio.run(_toasts()), time.time(), _away())
        except Exception as e:  # Windows busy, a toast that can't be read: the next look tries again
            _log(f"look failed: {type(e).__name__}: {e}")
        time.sleep(POLL_SECONDS)


def start():
    """The watch, in the background (main.py)."""
    if enabled():
        threading.Thread(target=_run, name="notify-watch", daemon=True).start()
