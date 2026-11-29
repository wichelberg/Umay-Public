"""Spotify Web API (planned.txt 23b): find and play a song, artist, album or playlist, queue a song, like the
current song, add songs to one of the owner's playlists (several at once, none twice), list them, and the owner's
taste (latest liked songs and their artists) to choose songs from.

The music still plays in the Spotify app on the PC: the API is a remote control. A command goes to Spotify's
servers, which pass it to the app (a "Spotify Connect" device); no browser tab is involved.

Setup (once): an app at developer.spotify.com (owner needs Premium; Development Mode, up to 5 users) with the
redirect URI REDIRECT_URI, its Client ID in .env as SPOTIFY_CLIENT_ID. The first use opens Spotify's consent
page in the browser (PKCE: no client secret anywhere); the tokens are kept in TOKEN_FILE.

Spotify's February 2026 rules for new Development Mode apps (developer.spotify.com, changes/february-2026):
search returns at most 10 per page; saving to the library is PUT /me/library?uris=...; adding to a playlist is
POST /playlists/{id}/items; Spotify's own category / recommendation endpoints are gone, so a "chill playlist"
is a playlist search. A refresh token may expire (reported: 6 months); then the login runs again.
"""
import base64
import hashlib
import http.server
import json
import os
import re
import secrets
import threading
import time
import unicodedata
import urllib.parse
import webbrowser
from difflib import SequenceMatcher
from pathlib import Path

import requests

PORT = 47822  # next to web_control's 47821
REDIRECT_URI = f"http://127.0.0.1:{PORT}/callback"  # Spotify allows no "localhost" (concepts/redirect_uri)
AUTH_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
API = "https://api.spotify.com/v1"
SCOPES = ("user-read-playback-state user-modify-playback-state user-read-currently-playing "
          "playlist-read-private playlist-read-collaborative playlist-modify-private playlist-modify-public "
          "user-library-read user-library-modify")
LOGIN_WAIT = 180  # seconds for the owner to approve in the browser
DEVICE_WAIT = 15  # seconds for a freshly opened Spotify app to show up as a device
TIMEOUT = 15
KINDS = ("track", "artist", "album", "playlist", "mine", "liked")

_lock = threading.Lock()


class SpotifyError(Exception):
    """A message for the model: what went wrong and what the owner can do."""


def token_file():
    return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Umay" / "spotify_token.json"


def client_id():
    return os.environ.get("SPOTIFY_CLIENT_ID", "").strip()


# ---------- tokens ----------

def _load():
    try:
        return json.loads(token_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _save(token):
    path = token_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(token, indent=1), encoding="utf-8")


def _stamp(answer, old=None):
    """Spotify's token answer -> what is kept (a refresh may come without a new refresh token)."""
    return {"access_token": answer["access_token"],
            "refresh_token": answer.get("refresh_token") or (old or {}).get("refresh_token"),
            "expires_at": time.time() + int(answer.get("expires_in", 3600)) - 60,
            "scope": answer.get("scope", "")}


def _refresh(token):
    reply = requests.post(TOKEN_URL, data={"grant_type": "refresh_token", "refresh_token": token["refresh_token"],
                                           "client_id": client_id()}, timeout=TIMEOUT)
    if reply.status_code in (400, 401):  # invalid_grant: expired or revoked
        try:
            token_file().unlink()
        except OSError:
            pass
        return None
    reply.raise_for_status()
    fresh = _stamp(reply.json(), token)
    _save(fresh)
    return fresh


def pkce_pair():
    verifier = secrets.token_urlsafe(64)[:96]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def auth_url(challenge, state):
    return AUTH_URL + "?" + urllib.parse.urlencode({
        "response_type": "code", "client_id": client_id(), "scope": SCOPES, "redirect_uri": REDIRECT_URI,
        "code_challenge_method": "S256", "code_challenge": challenge, "state": state})


PAGE = ("<!doctype html><meta charset='utf-8'><title>Umay</title>"
        "<body style='font-family:sans-serif;background:#111;color:#eee;padding:3em'><h2>{}</h2>"
        "<p>{}</p></body>")


def _wait_for_code(state):
    """Serves REDIRECT_URI once; the code Spotify sends back, or raises."""
    box = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if not self.path.startswith("/callback"):
                self.send_response(404)
                self.end_headers()
                return
            if query.get("state", [""])[0] != state:
                body = PAGE.format("Umay: this login link is old.", "Ask Umay again.")
            elif "code" in query:
                box["code"] = query["code"][0]
                body = PAGE.format("Umay is connected to Spotify.", "You can close this tab.")
            else:
                box["error"] = query.get("error", ["unknown"])[0]
                body = PAGE.format("Umay didn't get access to Spotify.", box["error"])
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body.encode("utf-8"))

        def log_message(self, *args):
            pass

    try:
        server = http.server.HTTPServer(("127.0.0.1", PORT), Handler)
    except OSError as e:
        raise SpotifyError(f"Port {PORT} is busy, so Spotify's login can't come back to Umay ({e}).")
    server.timeout = 1
    deadline = time.monotonic() + LOGIN_WAIT
    try:
        while time.monotonic() < deadline and not box:
            server.handle_request()
    finally:
        server.server_close()
    if "code" in box:
        return box["code"]
    if box.get("error") == "access_denied":
        raise SpotifyError("The owner didn't allow Umay on Spotify's page.")
    if "error" in box:
        raise SpotifyError(f"Spotify's login failed: {box['error']}.")
    raise SpotifyError("Spotify's login page was opened in the browser but nobody approved it in 3 minutes.")


def login():
    """Opens Spotify's consent page and waits for the owner's approval; the new token."""
    if not client_id():
        raise SpotifyError(NO_CLIENT_ID)
    verifier, challenge = pkce_pair()
    state = secrets.token_urlsafe(16)
    webbrowser.open(auth_url(challenge, state))
    code = _wait_for_code(state)
    reply = requests.post(TOKEN_URL, data={"grant_type": "authorization_code", "code": code,
                                           "redirect_uri": REDIRECT_URI, "client_id": client_id(),
                                           "code_verifier": verifier}, timeout=TIMEOUT)
    if reply.status_code != 200:
        raise SpotifyError(f"Spotify didn't give a token: {reply.text[:200]}")
    token = _stamp(reply.json())
    _save(token)
    return token


NO_CLIENT_ID = ("Spotify search isn't set up: SPOTIFY_CLIENT_ID is missing in Umay's .env (an app at "
                "developer.spotify.com, redirect URI " + REDIRECT_URI + "). Playback control, now playing and "
                "volume work without it.")


def access_token(allow_login=True):
    with _lock:
        if not client_id():
            raise SpotifyError(NO_CLIENT_ID)
        token = _load()
        if token and token.get("expires_at", 0) <= time.time() and token.get("refresh_token"):
            token = _refresh(token)
        if not token:
            if not allow_login:
                raise SpotifyError("Umay isn't logged in to Spotify yet.")
            token = login()
        return token["access_token"]


# ---------- the API ----------

def _explain(reply):
    try:
        message = reply.json().get("error", {})
        message = message.get("message", "") if isinstance(message, dict) else str(message)
    except ValueError:
        message = reply.text[:200]
    reason = ""
    try:
        reason = reply.json().get("error", {}).get("reason", "")
    except (ValueError, AttributeError):
        pass
    if reply.status_code == 403 and ("premium" in message.lower() or reason == "PREMIUM_REQUIRED"):
        return "Spotify says this needs Premium (the account, and the developer app's owner)."
    if reply.status_code == 403 and ("registered" in message.lower() or "developer" in message.lower()):
        return ("Spotify blocks this account for the developer app: add your Spotify e-mail under User "
                "Management on developer.spotify.com (the app's page), then ask again.")
    if reply.status_code == 404 and reason == "NO_ACTIVE_DEVICE":
        return "No Spotify app is open on any device."
    if reply.status_code == 429:
        return "Spotify says too many requests; try again in a minute."
    return f"Spotify answered {reply.status_code}: {message or reason or 'no details'}."


def call(method, path, params=None, body=None, _retried=False):
    """One API call; the JSON answer (None for 204), or SpotifyError with a readable reason."""
    headers = {"Authorization": "Bearer " + access_token()}
    reply = requests.request(method, API + path, params=params, json=body, headers=headers, timeout=TIMEOUT)
    if reply.status_code == 401 and not _retried:  # revoked or clock skew: refresh once
        with _lock:
            token = _load()
            if token and token.get("refresh_token"):
                token["expires_at"] = 0
                _save(token)
        return call(method, path, params, body, _retried=True)
    if reply.status_code == 429 and not _retried:
        time.sleep(min(int(reply.headers.get("Retry-After", "2") or 2), 5))
        return call(method, path, params, body, _retried=True)
    if reply.status_code >= 400:
        raise SpotifyError(_explain(reply))
    if reply.status_code == 204 or not reply.content:
        return None
    try:
        return reply.json()
    except ValueError:
        return None


# ---------- matching names ----------

FOLD = str.maketrans({"ı": "i", "İ": "i", "ş": "s", "Ş": "s", "ğ": "g", "Ğ": "g", "ü": "u", "Ü": "u",
                      "ö": "o", "Ö": "o", "ç": "c", "Ç": "c"})


def fold(text):
    text = (text or "").translate(FOLD).casefold()
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"[^\w]+", " ", text).strip()


def best_name(wanted, items, key=lambda item: item["name"]):
    """The item whose name is closest to `wanted` (exact, then contained, then similar), or None."""
    want = fold(wanted)
    if not want:
        return None
    best, best_score = None, 0.0
    for item in items:
        name = fold(key(item))
        if not name:
            continue
        if name == want:
            score = 3.0
        elif want in name or name in want:
            score = 2.0 + min(len(want), len(name)) / max(len(want), len(name))
        else:
            score = SequenceMatcher(None, want, name).ratio()
        if score > best_score:
            best, best_score = item, score
    return best if best_score >= 0.6 else None


# ---------- devices ----------

def _computer_name():
    return os.environ.get("COMPUTERNAME", "")


def pick_device(devices, wanted=None):
    """The device to play on: the one named (`wanted`: a name, "phone", "pc"), else this PC's Spotify app,
    else the active one."""
    devices = [d for d in devices if d.get("id") and not d.get("is_restricted")]
    if wanted:
        want = fold(wanted)
        kinds = {"phone": "smartphone", "telefon": "smartphone", "mobile": "smartphone",
                 "pc": "computer", "computer": "computer", "bilgisayar": "computer", "tablet": "tablet",
                 "tv": "tv", "speaker": "speaker", "hoparlor": "speaker"}
        if want in kinds:
            match = [d for d in devices if d.get("type", "").lower() == kinds[want]]
            if kinds[want] == "computer":
                match.sort(key=lambda d: fold(d.get("name")) != fold(_computer_name()))
            return match[0] if match else None
        return best_name(wanted, devices)
    here = fold(_computer_name())
    for d in devices:
        if d.get("type", "").lower() == "computer" and here and fold(d.get("name")) == here:
            return d
    computers = [d for d in devices if d.get("type", "").lower() == "computer"]
    if len(computers) == 1:
        return computers[0]
    active = [d for d in devices if d.get("is_active")]
    return (active or computers or devices or [None])[0]


def _devices():
    return (call("GET", "/me/player/devices") or {}).get("devices", [])


def device_for(wanted=None):
    """A device id, opening the Spotify app on the PC if no device is there."""
    device = pick_device(_devices(), wanted)
    if device is not None:
        return device
    if wanted and fold(wanted) not in ("pc", "computer", "bilgisayar"):
        raise SpotifyError(f"No Spotify device called {wanted!r} is online.")
    import spotify_tools
    spotify_tools._open_app()
    deadline = time.monotonic() + DEVICE_WAIT
    while time.monotonic() < deadline:
        time.sleep(1)
        device = pick_device(_devices())
        if device is not None:
            return device
    raise SpotifyError("I opened Spotify on the PC, but it didn't show up as a device. Try again in a moment.")


# ---------- what the tool does ----------

def _artists(item):
    return ", ".join(a["name"] for a in item.get("artists") or [] if a.get("name"))


def label(kind, item):
    name = item.get("name", "?")
    if kind == "track":
        return f'"{name}" by {_artists(item)}'
    if kind == "album":
        return f'the album "{name}" by {_artists(item)}'
    if kind == "artist":
        return name
    owner = (item.get("owner") or {}).get("display_name")
    return f'the playlist "{name}"' + (f" by {owner}" if owner else "")


def search(query, kind="track", limit=5):
    kind = kind if kind in ("track", "artist", "album", "playlist") else "track"
    # no market=from_token: it needs the user-read-private scope (403 "Insufficient client scope", tried
    # 2026-11-04); with a user's token Spotify uses the account's country anyway
    answer = call("GET", "/search", {"q": query, "type": kind, "limit": max(1, min(limit, 10))}) or {}
    return [item for item in (answer.get(kind + "s") or {}).get("items") or [] if item]  # null entries happen


def my_playlists():
    items, offset = [], 0
    while offset < 200:
        page = call("GET", "/me/playlists", {"limit": 50, "offset": offset}) or {}
        items += [p for p in page.get("items") or [] if p]
        if not page.get("next"):
            break
        offset += 50
    return items


def _play(device, body):
    call("PUT", "/me/player/play", {"device_id": device["id"]}, body)


def _now_playing_name(expect=None, wait=4.0):
    """What plays a moment after a command (Spotify needs a second), or '' if nothing plays (or not
    `expect`, a track URI) by then. A paused old song doesn't count."""
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        time.sleep(0.7)
        try:
            answer = call("GET", "/me/player/currently-playing") or {}
        except SpotifyError:
            return ""
        item = answer.get("item") or {}
        if answer.get("is_playing") and item.get("name") and (expect is None or item.get("uri") == expect):
            return f'"{item["name"]}" by {_artists(item)}'
    return ""


LIKED = re.compile(r"\b(?:liked\s+songs?|my\s+likes|liked\s+music|favou?rites?|favori\w*|begendik\w*|"
                   r"begendig\w*|sevdig\w*)\b")  # on fold()ed text: "Beğendiklerim" -> "begendiklerim"
MINE = re.compile(r"^(?:my|benim)\s+|\b(?:listem\w*|playlistim\w*|calma\s+listem\w*)\b")
PLAYLIST_WORD = re.compile(r"\b(?:play\s*lists?|playlistim?\w*|calma\s+liste\w*|liste\w*)\b")


def understand(query, kind):
    """What the model or a sentence gave -> (query, kind): "liked songs" is the Liked Songs, not a song search
    ("I Like to Move It" played, 2026-11-04); "my X playlist" / "X listemi" is one of the owner's playlists."""
    plain = fold(query)
    if LIKED.search(plain) and len(plain.split()) <= 4:
        return None, "liked"
    if MINE.search(plain) and kind in (None, "track", "playlist", "mine"):
        name = PLAYLIST_WORD.sub(" ", MINE.sub(" ", plain))
        return re.sub(r"\s+", " ", name).strip() or query, "mine"
    return query, kind


def find_and_play(query, kind="track", device=None):
    query, kind = understand(query, kind)
    kind = (kind or "track").lower()
    if kind not in KINDS:
        kind = "track"
    if kind == "playlist" and query:
        own = best_name(query, my_playlists())
        same = own is not None and (fold(query) == fold(own["name"])
                                    or (len(fold(query).split()) >= 2 and fold(query) in fold(own["name"])))
        if same:  # a one-word mood ("chill") still searches all of Spotify, not their "Gotta drive chill"
            kind = "mine"  # "play Senfonik Metal playlist": theirs, not "This is Symphonic Metal" (2026-11-04)
    if kind == "liked":
        me = call("GET", "/me") or {}
        if not me.get("id"):
            return "Couldn't read the Spotify account's id."
        target = device_for(device)
        _play(target, {"context_uri": f"spotify:user:{me['id']}:collection"})
        return f"Playing your Liked Songs on {target['name']}. " + _playing_line()
    if not (query or "").strip():
        return "Say what to look for (query)."
    if kind == "mine":
        playlists = my_playlists()
        item = best_name(query, playlists)
        if item is None:
            names = ", ".join(p["name"] for p in playlists[:15])
            return f"None of your playlists is called {query!r}. Yours: {names}." if names else \
                "This account has no playlists."
        kind = "playlist"
    else:
        found = search(query, kind)
        if not found:
            return f"Spotify found no {kind} for {query!r}."
        item = found[0]
        artist = (item.get("artists") or [{}])[0] if kind == "track" else {}
        if artist.get("uri") and fold(artist.get("name")) == fold(query):
            kind, item = "artist", artist  # "Spotify'da Tarkan çal": the artist, not one of his songs
    target = device_for(device)
    _play(target, play_body(kind, item))
    expect = item["uri"] if kind == "track" else None
    name = _now_playing_name(expect)
    if not name and target.get("type", "").lower() == "computer" and _here(target):
        # the PC app took the command but plays nothing: open the link in it instead (it plays a track at once)
        _open_uri(item["uri"])
        name = _now_playing_name(expect)
    return f"Playing {label(kind, item)} on {target['name']}. " + _said(name)


def play_body(kind, item):
    """What PUT /me/player/play gets. A song plays as its album from that song on: the Spotify app on the PC
    took {"uris": [...]} with 204 and then played nothing, while a context (album, playlist, artist,
    liked songs) played at once (tried 2026-11-04, Spotify from the Microsoft Store)."""
    album = (item.get("album") or {}).get("uri")
    if kind == "track" and album:
        return {"context_uri": album, "offset": {"uri": item["uri"]}}
    if kind == "track":
        return {"uris": [item["uri"]]}
    return {"context_uri": item["uri"]}


def _here(device):
    return fold(device.get("name")) == fold(_computer_name())


def _open_uri(uri):
    os.startfile(uri)


def _said(name):
    return f"Now playing: {name}." if name else "(Couldn't confirm it started; check with status.)"


def _playing_line():
    return _said(_now_playing_name())


def queue(query, kind="track"):
    if not (query or "").strip():
        return "Say which song to queue (query)."
    found = search(query, "track")
    if not found:
        return f"Spotify found no song for {query!r}."
    item = found[0]
    call("POST", "/me/player/queue", {"uri": item["uri"]})
    return f"Added {label('track', item)} to the queue; it plays after this song."


def _current_track():
    item = (call("GET", "/me/player/currently-playing") or {}).get("item")
    if not item or item.get("type") != "track":
        raise SpotifyError("Nothing is playing on Spotify right now.")
    return item


def like(query=None):
    if query:
        found = search(query, "track")
        if not found:
            return f"Spotify found no song for {query!r}."
        item = found[0]
    else:
        item = _current_track()
    call("PUT", "/me/library", {"uris": item["uri"]})
    return f"Liked {label('track', item)} (it's in your Liked Songs)."


# 2026-11-27 (the owner's "add songs you think I'd like" to his own playlist "Umay"): a call with no query added the song
# that happened to play, "add four songs" made one call, and the same song went in twice. Now: several songs per call
# ("A; B; C"), none that is already in the playlist, and the playing song only when asked for by name ("current").
CURRENT = re.compile(r"^\s*(?:current|this|now playing|playing|the current song|this song|the song playing|"
                     r"bu şarkı|çalan şarkı|çalan)\s*$", re.IGNORECASE)
MAX_ADD = 10


def _playlist_tracks(playlist_id):
    """The tracks in a playlist, in order; what was read when Spotify stops answering."""
    tracks, offset = [], 0
    while offset < 2000:
        try:
            page = call("GET", f"/playlists/{playlist_id}/items", {"limit": 50, "offset": offset}) or {}
        except SpotifyError:
            break
        for entry in page.get("items") or []:
            track = (entry or {}).get("item") or (entry or {}).get("track") or {}   # Feb 2026: "item"; before: "track"
            if track.get("uri"):
                tracks.append(track)
        if not page.get("next"):
            break
        offset += 50
    return tracks


def _playlist_uris(playlist_id):
    """The track uris already in a playlist (so none goes in twice)."""
    return {track["uri"] for track in _playlist_tracks(playlist_id)}


# 2026-11-29: a plan for "add songs I'd like to my playlist Umay" wanted to read the playlist first (to skip doubles),
# called playlists with playlist="Umay", got only the 49 names and stopped, twice. With a name it now lists that one's songs.
SHOWN_TRACKS = 60


SEARCH_LIMIT = 10


def search_list(query, kind="track"):
    """What Spotify finds for `query` (up to SEARCH_LIMIT), playing nothing: songs to choose from (spotify search)."""
    if not (query or "").strip():
        return "Say what to search for (query). Nothing was searched."
    kind = kind if kind in ("track", "artist", "album", "playlist") else "track"
    found = search(query, kind, limit=SEARCH_LIMIT)
    if not found:
        return f"Spotify found no {kind} for {query!r}."
    return (f"Spotify's {len(found)} {kind}s for {query!r} (nothing was played): "
            f"{'; '.join(label(kind, item) for item in found)}.")


def playlist_tracks(playlist):
    """The songs in one of the owner's playlists (playlists with a playlist name)."""
    playlists = my_playlists()
    target = best_name(playlist, playlists)
    if target is None:
        names = ", ".join(p["name"] for p in playlists[:15])
        return f"None of your playlists is called {playlist!r}. Yours: {names}."
    tracks = _playlist_tracks(target["id"])
    if not tracks:
        return f"Your playlist \"{target['name']}\" has no songs."
    more = f" (and {len(tracks) - SHOWN_TRACKS} more)" if len(tracks) > SHOWN_TRACKS else ""
    return (f"Your playlist \"{target['name']}\" has {len(tracks)} song{'s' if len(tracks) != 1 else ''}: "
            f"{'; '.join(label('track', t) for t in tracks[:SHOWN_TRACKS])}{more}. "
            f"(add_to_playlist skips songs already in it by itself.)")


# A whole item that is a format example, not a song: 2026-11-29 the small model copied the tool's own example
# ("Song A Artist; Song B Artist; ...") into the query, Spotify's search found random songs for each and three
# non-lofi songs went into the owner's playlist. Only a whole item counts, so "Song 2 Blur" still goes in.
PLACEHOLDER = re.compile(r"^(?:(?:song|track|title|name)\s*[a-z0-9]?\s*(?:by\s+|-\s*)?(?:artist|singer|band)\s*[a-z0-9]?"
                         r"|(?:song|track|title|artist)\s*[a-z0-9]?|\.{2,}|…|(?:<[^>]*>\s*)+|(?:\[[^\]]*\]\s*)+)$", re.IGNORECASE)
# A numbered one inside an item: 14:10 the same day "lofi chill 1 artist 1; lofi chill 2 artist 2; ..." (the step
# never saw the search's songs) got four random songs in
PLACEHOLDER_PART = re.compile(r"\bartist\s*(?:\d+|[a-z])\b|\b(?:song|title|track)\s*(?:\d+|[a-z])\s+(?:by\s+|-\s*)?artist\b",
                              re.IGNORECASE)


def _placeholder(item):
    return bool(PLACEHOLDER.match(item) or PLACEHOLDER_PART.search(item))


# Spotify's first hit isn't always the song asked for (2026-11-29: "Tetsuya Komura - Blue Monday" added Sebastian
# Böhm's techno "Blue Monday", "Lofi Girl - Chillhop Music" added "Luna" by Tenno). A hit counts only when its title
# (before " - " / "(") is in what was asked, and, when more words were asked than the title, one of its artists is too.
FILLER_WORDS = {"by", "feat", "ft", "featuring", "with", "and", "the", "x"}


def _matching_track(wanted, found):
    """The first of `found` whose title, and artist when one was named, are in `wanted`; None if none is."""
    words = fold(wanted).split()
    joined = f" {' '.join(words)} "
    for item in found:
        title = fold(re.split(r"\s+-\s+|\s*[(\[]", item.get("name") or "")[0])
        if not title or f" {title} " not in joined:
            continue
        left = set(words) - set(title.split()) - FILLER_WORDS
        if not left:
            return item                                  # only the title was asked
        # an artist's words all asked, one of them outside the title ("Lofi Chill Electronic Chill": "chill" is both)
        if any((aw := set(fold(a.get("name")).split())) and aw <= set(words) and aw & left
               for a in item.get("artists") or []):
            return item
    return None


def add_to_playlist(playlist, query=None):
    if not (playlist or "").strip():
        return "Say which of your playlists (playlist)."
    if not (query or "").strip():
        return ("Say which songs to add (query: one song, or several separated by ';'), or query 'current' for the "
                "song playing now. Nothing was added.")
    fake = [q.strip() for q in re.split(r"[;\n]", query) if _placeholder(q.strip())]
    if fake:
        return (f"Songs not added: the query holds placeholders ({', '.join(repr(f) for f in fake[:3])}), not songs. "
                "Write the real titles and artists from the earlier search or taste result, separated by ';'.")
    playlists = my_playlists()
    target = best_name(playlist, playlists)
    if target is None:
        names = ", ".join(p["name"] for p in playlists[:15])
        return f"None of your playlists is called {playlist!r}. Yours: {names}."
    have = _playlist_uris(target["id"])
    if CURRENT.match(query):
        candidates = [("the song playing now", _current_track())]
    else:
        candidates = []
        for wanted in [q.strip() for q in re.split(r"[;\n]", query) if q.strip()][:MAX_ADD]:
            candidates.append((wanted, _matching_track(wanted, search(wanted, "track"))))
    added, already, missing, uris = [], [], [], []
    for wanted, item in candidates:
        if item is None:
            missing.append(wanted)
        elif item["uri"] in have:
            already.append(label("track", item))
        else:
            have.add(item["uri"])
            uris.append(item["uri"])
            added.append(label("track", item))
    if uris:
        call("POST", f"/playlists/{target['id']}/items", body={"uris": uris})
    name = target["name"]
    parts = [f"Added {len(added)} song{'s' if len(added) != 1 else ''} to your playlist \"{name}\": {', '.join(added)}."
             if added else f"Songs not added to your playlist \"{name}\"."]
    if already:
        parts.append(f"Already in it, not added again: {', '.join(already)}.")
    if missing:
        parts.append(f"Spotify found no song with that title and artist for: {', '.join(repr(m) for m in missing)} "
                     "(not added; use the exact names from a search result).")
    return " ".join(parts)


def _liked_tracks(limit=50):
    """The owner's latest liked songs (up to 100)."""
    tracks, offset = [], 0
    while offset < 100:
        page = call("GET", "/me/tracks", {"limit": limit, "offset": offset}) or {}
        tracks += [entry["track"] for entry in page.get("items") or [] if entry and entry.get("track")]
        if not page.get("next"):
            break
        offset += limit
    return tracks


def _top_artists(tracks, most=12):
    """[(name, id)] of the artists most of `tracks` are by."""
    counts, ids = {}, {}
    for track in tracks:
        for artist in track.get("artists") or []:
            if artist.get("name"):
                counts[artist["name"]] = counts.get(artist["name"], 0) + 1
                ids.setdefault(artist["name"], artist.get("id"))
    return [(n, ids[n]) for n in sorted(counts, key=lambda n: -counts[n])[:most]]


def taste(limit=50):
    """The owner's latest liked songs and the artists most of them are by: what to pick from for "songs I'd like"
    (Spotify's recommendation endpoints are gone for new apps, February 2026; user-library-read is in SCOPES)."""
    tracks = _liked_tracks(limit)
    if not tracks:
        return "Your Liked Songs are empty, so there is no taste to go by: ask what they like."
    top = [name for name, _ in _top_artists(tracks)]
    return (f"From the {len(tracks)} songs you liked last: the artists you like most are {', '.join(top)}. "
            f"Latest liked songs: {'; '.join(label('track', t) for t in tracks[:20])}. To pick songs you would like, "
            f"choose other songs by these artists (or close to them), not only these.")


def list_playlists():
    playlists = my_playlists()
    if not playlists:
        return "This Spotify account has no playlists."
    return f"Your {len(playlists)} playlists: " + "; ".join(p["name"] for p in playlists) + "."


def connect():
    with _lock:
        if not client_id():
            raise SpotifyError(NO_CLIENT_ID)
        login()
    me = call("GET", "/me") or {}
    return f"Connected to Spotify as {me.get('display_name') or me.get('id') or 'you'}."


FROM_SEARCH_DEFAULT, FROM_SEARCH_MOST, FROM_SEARCH_PAGES = 5, 10, 3
# Where the songs come from (2026-11-29 15:37: plain search for "lofi and chill", pages 2-3 past the songs already in
# the playlist, gave Eminem, Ren, Jay Sean and Tinie Tempah). Other people's playlists can't be read (403 for this app),
# and artists come without genres; search's genre:"..." filter works ("lo-fi", "chill", "phonk", "metal"). So: each
# style word as a genre, taken in turns, at most PER_ARTIST a artist; then plain search, a hit only when its title,
# artist or album has one of the words.
STYLE_FILLER = {"and", "or", "some", "songs", "song", "music", "tracks", "track", "the", "a", "of", "vibes", "type"}
GENRE_SPELLING = {"lofi": "lo-fi", "hiphop": "hip hop", "rnb": "r&b", "edm": "edm", "dnb": "drum and bass"}
PER_ARTIST = 2


def _style_words(query):
    return [w for w in fold(query).split() if w not in STYLE_FILLER] or fold(query).split()


def _search_page(q, offset):
    answer = call("GET", "/search", {"q": q, "type": "track", "limit": 10, "offset": offset}) or {}
    return [t for t in (answer.get("tracks") or {}).get("items") or [] if t and t.get("uri")]


def _style_tracks(query, want, have):
    """Up to `want` new tracks of the style `query` names (genre filter first, then plain search kept on-style)."""
    words = _style_words(query)
    genres = list(dict.fromkeys(GENRE_SPELLING.get(w, w) for w in words))
    picked, per_artist = [], {}

    def take(track):
        artist = ((track.get("artists") or [{}])[0].get("name") or "").casefold()
        if track["uri"] in have or per_artist.get(artist, 0) >= PER_ARTIST:
            return
        have.add(track["uri"])
        per_artist[artist] = per_artist.get(artist, 0) + 1
        picked.append(track)

    for page in range(FROM_SEARCH_PAGES):
        lists = [_search_page(f'genre:"{g}"', page * 10) for g in genres]
        for row in zip(*[lst + [None] * (10 - len(lst)) for lst in lists]):   # one of each genre in turn
            for track in row:
                if track and len(picked) < want:
                    take(track)
        if len(picked) >= want or not any(lists):
            break
    keys = {k.replace(" ", "") for k in set(words) | {fold(g) for g in genres}}   # "lo-fi", "Lo Fi", "lofi" alike
    for page in range(FROM_SEARCH_PAGES):
        if len(picked) >= want:
            break
        items = _search_page(query, page * 10)
        for track in items:
            seen = fold(" ".join([track.get("name") or "", (track.get("album") or {}).get("name") or ""]
                                 + [a.get("name") or "" for a in track.get("artists") or []])).replace(" ", "")
            if len(picked) < want and any(k in seen for k in keys):
                take(track)
        if len(items) < 10:
            break
    return picked


def add_from_search(playlist, query=None, count=None):
    """`count` of Spotify's tracks for `query` (a style or mood) into one of the owner's playlists, in one call: the
    hits go in by their URIs, none already in it and none twice (spotify add_from_search, 2026-11-29)."""
    if not (playlist or "").strip():
        return "Say which of your playlists (playlist)."
    if not (query or "").strip():
        return "Say what kind of songs to add (query, e.g. 'lofi chill'). Nothing was added."
    if ";" in query:                       # song names after all: those are add_to_playlist's
        return add_to_playlist(playlist, query)
    try:
        want = max(1, min(FROM_SEARCH_MOST, int(count or FROM_SEARCH_DEFAULT)))
    except (TypeError, ValueError):
        want = FROM_SEARCH_DEFAULT
    playlists = my_playlists()
    target = best_name(playlist, playlists)
    if target is None:
        names = ", ".join(p["name"] for p in playlists[:15])
        return f"None of your playlists is called {playlist!r}. Yours: {names}."
    picked = _style_tracks(query, want, _playlist_uris(target["id"]))
    name = target["name"]
    if not picked:
        return f"Songs not added to your playlist \"{name}\": Spotify found no new song for {query!r}."
    call("POST", f"/playlists/{target['id']}/items", body={"uris": [t["uri"] for t in picked]})
    short = "" if len(picked) == want else f" (only {len(picked)} new ones were found)"
    return (f"Added {len(picked)} song{'s' if len(picked) != 1 else ''} for {query!r} to your playlist \"{name}\"{short}: "
            f"{', '.join(label('track', t) for t in picked)}.")


TASTE_ARTISTS = 10


def add_from_taste(playlist, count=None):
    """`count` songs the owner would likely like into one of their playlists, in one call (spotify add_from_taste,
    2026-11-29): other songs by the artists of their latest liked songs, found by `artist:"..."` search (top-tracks
    and recommendations give 403 / are gone for this app), never one they already liked or that is in the playlist,
    taken from the artists in turns."""
    if not (playlist or "").strip():
        return "Say which of your playlists (playlist)."
    try:
        want = max(1, min(FROM_SEARCH_MOST, int(count or FROM_SEARCH_DEFAULT)))
    except (TypeError, ValueError):
        want = FROM_SEARCH_DEFAULT
    playlists = my_playlists()
    target = best_name(playlist, playlists)
    if target is None:
        names = ", ".join(p["name"] for p in playlists[:15])
        return f"None of your playlists is called {playlist!r}. Yours: {names}."
    liked = _liked_tracks()
    if not liked:
        return "Songs not added: your Liked Songs are empty, so there is no taste to go by. Ask what they like."
    skip = _playlist_uris(target["id"]) | {t["uri"] for t in liked if t.get("uri")}
    pools = []
    for name, artist_id in _top_artists(liked, TASTE_ARTISTS):
        found = _search_page(f'artist:"{name}"', 0)
        pools.append([t for t in found if t["uri"] not in skip
                      and any(a.get("id") == artist_id or a.get("name") == name for a in t.get("artists") or [])])
    picked = []
    for round_ in range(PER_ARTIST):          # one song an artist, then a second round
        for pool in pools:
            while pool and len(picked) < want:
                track = pool.pop(0)
                if track["uri"] not in skip:
                    skip.add(track["uri"])
                    picked.append(track)
                    break
    name = target["name"]
    if not picked:
        return f"Songs not added to your playlist \"{name}\": no new songs by the artists you like were found."
    call("POST", f"/playlists/{target['id']}/items", body={"uris": [t["uri"] for t in picked]})
    short = "" if len(picked) == want else f" (only {len(picked)} new ones were found)"
    return (f"Added {len(picked)} song{'s' if len(picked) != 1 else ''} picked from your taste (other songs by artists "
            f"you like) to your playlist \"{name}\"{short}: {', '.join(label('track', t) for t in picked)}.")


def run(action, query=None, kind=None, playlist=None, device=None, count=None):
    """The web actions of spotify_tools.spotify; always a sentence for the model."""
    try:
        if action == "add_from_taste":
            return add_from_taste(playlist, count)
        if action == "add_from_search":
            return add_from_search(playlist, query, count)
        if action == "find":
            return find_and_play(query, kind or "track", device)
        if action == "search":
            return search_list(query, kind or "track")
        if action == "queue":
            return queue(query)
        if action == "like":
            return like(query)
        if action == "add_to_playlist":
            return add_to_playlist(playlist, query)
        if action == "playlists":
            return playlist_tracks(playlist) if (playlist or "").strip() else list_playlists()
        if action == "taste":
            return taste()
        if action == "login":
            return connect()
        if action == "devices":
            names = [f"{d['name']} ({d.get('type', '').lower()}{', active' if d.get('is_active') else ''})"
                     for d in _devices()]
            return "Spotify devices online: " + "; ".join(names) + "." if names else "No Spotify device is online."
        return f"Unknown Spotify action {action!r}."
    except SpotifyError as e:
        return str(e)
    except requests.RequestException as e:
        return f"Couldn't reach Spotify: {e}"
