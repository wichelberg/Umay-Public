"""Cheap, sensible flights for a loose request (the owner, 2026-11-21, plan step 5b): "I want to fly to Rome after
16 March" -> the cheapest flights over the days that request means, but only sensible ones (no odd routings like a
change in Barcelona). All local: the request is read by the local model, the flights come from Google Flights in the
owner's own Opera (the Web Control extension opens each day in a background tab, reads it and closes it), and the
rules that decide "sensible" are code.

The pieces:
- read_request: the local model turns the words into {origin, destination, earliest, latest}; code checks the dates
  (a date in the past is next year's, the window is at most MAX_DAYS, nothing given = DEFAULT_DAYS). No origin:
  UMAY_FLIGHT_FROM, else the city this PC is in by its IP address (`usual_origin`, the weather panel's lookup
  hud_data.find_place; the owner, 2026-11-22: no home city in the code). The prices' currency follows the same
  lookup (`currency`: GBP in the UK, USD in the US, else EUR; UMAY_FLIGHT_CURRENCY names one).
- parse_results: the page text the extension reads holds one line per result, like (made-up places and prices, the
  shape seen live on 2026-11-21): "10:55 – 20:15 Lufthansa 6 hrs 20 min BER–FCO 1 stop 1 hr 35 min MUC 238 kg CO2e
  -6% emissions €91", "10:45 – 17:40 ITA 3 hrs 55 min BER–FCO Non-stop 216 kg CO2e -15% emissions €93",
  "17:25 – 03:05+1 ...".
  Regular expressions read them, so nothing is guessed. (The screen-reader sentences Google also has are not in what
  readPage returns.)
- sensible (the owner's rule, in code): nonstop, or one stop at a sensible hub (HUBS: IST, SAW, FRA, MUC, VIE); a
  layover of MIN_LAYOVER-MAX_LAYOVER minutes, no change of airport; the whole trip at most SLOWEST times the quickest
  one with as many stops.
- best: the cheapest sensible ones, at most SHOW.
The job (start) runs on its own thread like a research job and sends the list to the owner (Telegram and the text
box). Log: %LOCALAPPDATA%\\Umay\\flights.log.
"""
import os
import re
import threading
import time
import urllib.parse
from datetime import date, datetime, timedelta

import paths

DEFAULT_DAYS = 7
MAX_DAYS = 10
SHOW = 5
SLOWEST = 1.5
MIN_LAYOVER = 60
MAX_LAYOVER = 300
HUBS = ("IST", "SAW", "FRA", "MUC", "VIE")
LOAD_WAIT = 8          # seconds for Google Flights to draw its results after the page loaded
RESULT_WAIT = 25       # seconds the hidden browser waits for result lines on one day
EMPTY_RETRIES = 1      # a day read with 0 flights is tried again this many times before it counts as unread
EMPTY_PAUSE = 4        # seconds before that second try
READ_PARTS = 4
NEED_EXTENSION = (1, 5)  # openBackground

_DUR = r"(?:(\d+) hrs?)?\s*(?:(\d+) min)?"
RESULT = re.compile(
    r"(\d{1,2}:\d{2})\s*[–-]\s*(\d{1,2}:\d{2})(\+\d)?\s+(.+?)\s+" + _DUR.replace("?\\s*", "?\\s*", 1) +
    r"\s+([A-Z]{3})[–-]([A-Z]{3})\s+(Non-?stop|(\d+) stops?)"
    r"(?:\s+" + _DUR + r"\s+([A-Z]{3}(?:,\s*[A-Z]{3})*))?"
    r"(.*?)([£€$])\s?([\d,]+)")
CHANGE_AIRPORT = re.compile(r"chang\w* airports?|different airport|airport change", re.I)


def _log(text):
    try:
        with open(paths.voice_home().parent / "flights.log", "a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {text}\n")
    except OSError:
        pass


def _minutes(hours, mins):
    return int(hours or 0) * 60 + int(mins or 0)


# --- one day's results (pure) -----------------------------------------------------------------------------------

def _flight(m, day=""):
    dep, arr, plus, airline, th, tm, frm, to, stops_text, stops_n, lh, lm, via, rest, cur, price = m.groups()
    airline = re.sub(r"Operated by.*$", "", airline).strip()
    stops = 0 if stops_text.lower().startswith("non") else int(stops_n)
    layovers = []
    if stops and via:
        codes = [c.strip() for c in via.split(",")]
        layovers = [{"minutes": _minutes(lh, lm) if len(codes) == 1 else 0, "airport": c, "city": c} for c in codes]
    return {"price": float(price.replace(",", "")), "currency": cur, "stops": stops, "airline": airline,
            "from": frm, "to": to, "departs": dep, "arrives": arr, "day": day,
            "arrives_day": f"+{plus[1:]} day" if plus else "", "minutes": _minutes(th, tm), "layovers": layovers,
            "change_airport": bool(CHANGE_AIRPORT.search(rest or ""))}


def parse_label(text, day=""):
    """The first result line in `text` as a flight dict, or None."""
    m = RESULT.search(text or "")
    return _flight(m, day) if m else None


def parse_results(page_texts, day=""):
    """Every flight in the texts of one results page (Top flights and Other flights repeat some), without repeats."""
    found, seen = [], set()
    for text in page_texts:
        # a browser's innerText puts each field on its own line and "\xa0–\xa0" between the times: one space each
        text = " ".join(str(text or "").replace("\xa0", " ").split())
        for m in RESULT.finditer(text):
            flight = _flight(m, day)
            key = (flight["airline"], flight["departs"], flight["from"], flight["price"])
            if key not in seen and flight["minutes"]:
                seen.add(key)
                found.append(flight)
    return found


def quickest_by_stops(flights):
    """{stops: the quickest trip in minutes} among the flights."""
    out = {}
    for f in flights:
        if f["minutes"]:
            out[f["stops"]] = min(out.get(f["stops"], f["minutes"]), f["minutes"])
    return out


def why_not(flight, quickest):
    """None when the flight is sensible, else the reason (for the log). `quickest`: quickest_by_stops of all found; a
    trip is compared with the quickest one with as many stops (with a nonstop at 4 h, every sensible one-stop trip via
    Istanbul would be "too slow" next to it; the layover limits already keep one-stop trips in check)."""
    if isinstance(quickest, (int, float)):
        quickest = {flight["stops"]: quickest}
    if flight["change_airport"]:
        return "change of airport"
    if flight["stops"] > 1:
        return f"{flight['stops']} stops"
    if flight["stops"] == 1:
        lay = flight["layovers"][0] if flight["layovers"] else None
        if lay is None:
            return "layover unknown"
        if lay["airport"] not in HUBS:
            return f"layover at {lay['airport']}"
        if not MIN_LAYOVER <= lay["minutes"] <= MAX_LAYOVER:
            return f"layover {lay['minutes']} min"
    fastest = quickest.get(flight["stops"])
    if fastest and flight["minutes"] > fastest * SLOWEST:
        return f"too slow: {flight['minutes']} min (quickest with {flight['stops']} stop(s): {fastest})"
    return None


def best(flights, show=SHOW):
    """(the cheapest sensible flights, how many were left out)."""
    quickest = quickest_by_stops(flights)
    ok = [f for f in flights if why_not(f, quickest) is None]
    ok.sort(key=value)
    return ok[:show], len(flights) - len(ok)


HOUR_COST = 0.03   # each hour of travel counts as 3% more on the price (any currency)


def value(f):
    """Cheap first, but time counts a little: on the live page a 3 h 55 min nonstop at 93 came after a 6 h 20 min
    one-stop at 91 by price alone."""
    return (f["price"] * (1 + HOUR_COST * f["minutes"] / 60), f["price"])


def duration_text(minutes):
    return f"{minutes // 60} h {minutes % 60:02d} min"


def line(f, link=""):
    via = "direct" if f["stops"] == 0 else f"via {f['layovers'][0]['airport']} " \
                                           f"({duration_text(f['layovers'][0]['minutes'])} wait)"
    price = f"{f['currency']}{f['price']:,.0f}"
    day = f["day"].strftime("%a %d %b") if isinstance(f["day"], date) else str(f["day"])
    arrive = f"{f['arrives']}" + (f" ({f['arrives_day']})" if f["arrives_day"] else "")
    return (f"{price} — {day}, {f['departs']} {f['from']} → {arrive} {f['to']}, {f['airline']}, {via}, "
            f"{duration_text(f['minutes'])}" + (f"\n   {link}" if link else ""))


# --- the request ------------------------------------------------------------------------------------------------

REQUEST_SCHEMA = {"type": "object", "properties": {
    "origin": {"type": "string"}, "destination": {"type": "string"},
    "earliest": {"type": "string", "description": "YYYY-MM-DD"}, "latest": {"type": "string", "description": "YYYY-MM-DD or empty"}},
    "required": ["origin", "destination", "earliest", "latest"]}


PLACE_MINUTES = 30      # the PC's city by IP is looked up again this often (the owner travels), like the weather's
_here = {"name": "", "country": "", "at": 0.0}
NO_ORIGIN = "I couldn't tell where you fly from, dear: say \"from <city>\", or set UMAY_FLIGHT_FROM."


def here(now=None):
    """{"name", "country"} of this PC by its IP address (hud_data.find_place("")), kept PLACE_MINUTES; a failed lookup
    keeps the last one ({} when there never was one)."""
    now = time.time() if now is None else now
    if _here["name"] and now - _here["at"] < PLACE_MINUTES * 60:
        return _here
    try:
        import hud_data
        place = hud_data.find_place("")
        if str(place.get("name") or "").strip():
            _here.update(name=str(place["name"]).strip(), country=str(place.get("country") or "").upper(), at=now)
    except Exception as e:
        _log(f"place by IP: {type(e).__name__}: {e}")
    return _here if _here["name"] else {}


def usual_origin():
    """Where a flight starts when the words don't say: UMAY_FLIGHT_FROM, else the city this PC is in (here()). Raises
    ValueError (NO_ORIGIN) when neither gives one."""
    origin = os.environ.get("UMAY_FLIGHT_FROM", "").strip() or here().get("name", "")
    if not origin:
        raise ValueError(NO_ORIGIN)
    return origin


CURRENCIES = {"GB": "GBP", "US": "USD"}   # the rest EUR: parse_results reads £, € and $


def currency():
    """The prices' currency: UMAY_FLIGHT_CURRENCY (GBP / EUR / USD), else by this PC's country (here())."""
    named = os.environ.get("UMAY_FLIGHT_CURRENCY", "").strip().upper()
    if named in ("GBP", "EUR", "USD"):
        return named
    return CURRENCIES.get(here().get("country", ""), "EUR")


def check_dates(earliest, latest, today=None):
    """(first day, last day) from the model's dates: a past date is next year's, at most MAX_DAYS, none = DEFAULT_DAYS."""
    today = today or date.today()

    def day(text):
        try:
            d = date.fromisoformat(str(text).strip()[:10])
        except ValueError:
            return None
        while d < today:
            d = d.replace(year=d.year + 1)
        return d
    first = day(earliest) or today + timedelta(days=1)
    last = day(latest) if latest else None
    if last is None or last < first:
        last = first + timedelta(days=DEFAULT_DAYS)
    return first, min(last, first + timedelta(days=MAX_DAYS - 1))


MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7, "aug": 8, "sep": 9, "oct": 10,
          "nov": 11, "dec": 12, "oca": 1, "şub": 2, "sub": 2, "nis": 4, "haz": 6, "tem": 7, "ağu": 8, "agu": 8,
          "eyl": 9, "eki": 10, "kas": 11, "ara": 12}
_MONTH = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|oca|şub|sub|nis|haz|tem|ağu|agu|eyl|eki|kas|ara)[a-zçğıöşü]*"
DAY_MONTH = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s*(?:of\s+)?" + _MONTH + r"(?:['’]\w*)?", re.I)
MONTH_DAY = re.compile(r"\b" + _MONTH + r"\s+(\d{1,2})(?:st|nd|rd|th)?\b", re.I)
WINDOW = re.compile(r"\b(?:after|from|since|onwards?|sonra\w*|itibaren|between|arası\w*)\b|['’]?(?:dan|den|tan|ten)\b", re.I)


def dates_in(text, today=None):
    """The dates written in the owner's words, in order ("16 February", "February 16th", "16 şubattan", "3 Mart'ta");
    a date already past is next year's. The local model read "after 16 February" as 1 March (2026-11-21): dates are
    code's job."""
    today = today or date.today()
    found = []
    for m in DAY_MONTH.finditer(text or ""):
        found.append((m.start(), int(m.group(1)), MONTHS[m.group(2).lower()[:3]]))
    for m in MONTH_DAY.finditer(text or ""):
        if not any(abs(m.start() - s) < 4 for s, _, _ in found):
            found.append((m.start(), int(m.group(2)), MONTHS[m.group(1).lower()[:3]]))
    out = []
    for _, d, mo in sorted(found):
        try:
            when = date(today.year, mo, d)
        except ValueError:
            continue
        if when < today:
            when = when.replace(year=today.year + 1)
        out.append(when)
    return out


def read_request(text, ask=None, today=None):
    """{origin, destination, days: [date, ...]} from the owner's words, or raises ValueError. Dates written in the
    words are read by code (dates_in): two = from-to, one with "after / from / sonra / -dan" = a window of DEFAULT_DAYS,
    one alone = that day. Only words with no written date ("next week") leave the dates to the model."""
    today = today or date.today()
    if ask is None:
        import memory_cortex
        ask = lambda prompt: memory_cortex.ask_json(prompt, REQUEST_SCHEMA, timeout=120)
    got = ask(f"Today is {today:%A %d %B %Y}. The owner wants a flight: \"{text}\"\nGive the city or airport they fly "
              f"from (empty if they don't say), the city or airport they fly to, the first day they could fly "
              f"(YYYY-MM-DD) and the last (YYYY-MM-DD; empty if they only say 'after' or one day).")
    destination = str(got.get("destination") or "").strip()
    if not destination:
        raise ValueError("I couldn't tell where you want to fly to.")
    written = dates_in(text, today)
    if len(written) >= 2:
        first, last = check_dates(written[0].isoformat(), written[1].isoformat(), today)
    elif written:
        first = written[0]
        last = first + timedelta(days=DEFAULT_DAYS) if WINDOW.search(text) else first
        first, last = check_dates(first.isoformat(), last.isoformat(), today) if last != first else (first, first)
    else:
        first, last = check_dates(got.get("earliest"), got.get("latest"), today)
    days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    return {"origin": str(got.get("origin") or "").strip() or usual_origin(), "destination": destination, "days": days}


def search_url(origin, destination, day):
    q = f"Flights from {origin} to {destination} on {day:%Y-%m-%d} one way"
    # hl en-GB: the 24-hour times and "hrs / min" that RESULT reads (a language, not a place)
    return "https://www.google.com/travel/flights?" + urllib.parse.urlencode({"q": q, "hl": "en-GB", "curr": currency()})


# --- the job ----------------------------------------------------------------------------------------------------

OPERA = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Opera GX", "opera.exe")
CONNECT_WAIT = 60
RELOAD = ("The Web Control extension in Opera needs one reload (opera://extensions, its reload button) before I can "
          "read flights in background tabs.")


def _away():
    try:
        import companion
        import system_tools
        return system_tools.idle_seconds() >= companion.away_seconds()
    except Exception:
        return False


def opera_running():
    import subprocess
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq opera.exe", "/NH"], capture_output=True, text=True,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    return "opera.exe" in out.lower()


def ensure_opera():
    """True when Umay started Opera for this search (minimized, not taking the focus; the owner's choice A,
    2026-11-21), False when it was open already. Raises when the extension doesn't connect."""
    import subprocess
    import web_control as W
    if W.connected():
        return False
    started = False
    if not opera_running():
        if not os.path.isfile(OPERA):
            raise RuntimeError("Opera GX isn't where I expect it, so I can't read Google Flights.")
        info = subprocess.STARTUPINFO()
        info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        info.wShowWindow = 7  # SW_SHOWMINNOACTIVE: minimized, the window in front keeps the focus
        subprocess.Popen([OPERA], startupinfo=info, close_fds=True)
        started = True
        _log("started Opera minimized for the search")
    for _ in range(CONNECT_WAIT):
        if W.connected():
            return started
        time.sleep(1)
    raise RuntimeError("Opera is open but the Web Control extension didn't connect.")


def close_opera():
    """Closes the Opera Umay started (gently: Opera saves its session)."""
    import subprocess
    subprocess.run(["taskkill", "/IM", "opera.exe"], capture_output=True,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    _log("closed the Opera started for the search")


def _open_tab(W, url):
    """A background tab (extension 1.5); an extension not reloaded yet knows only "open" (in front): used only while
    the owner is away, so it never jumps in front of them."""
    try:
        return W._call("openBackground", url=url, wait=45)
    except Exception as e:
        if "unknown command" not in str(e):
            raise
        if not _away():
            raise RuntimeError(RELOAD) from None
        return W._call("open", url=url, wait=45)


def fetch_day(origin, destination, day):
    """The texts of one day's Google Flights results, read from a background tab in Opera (closed after)."""
    import web_control as W
    tab = _open_tab(W, search_url(origin, destination, day))
    try:
        time.sleep(LOAD_WAIT)
        texts = []
        for part in range(1, READ_PARTS + 1):
            page = W._page(tab, "readPage", 20000, 400, part, wait=40)
            texts.append(page.get("text") or "")
            texts += [str(el.get("name") or "") for el in page.get("elements") or []]
            if not page.get("parts") or part >= page["parts"]:
                break
        return texts
    finally:
        try:
            W._call("close", tab=tab["id"])
        except Exception:
            pass


ROBOT = "Google asked the hidden browser for a robot check, so I stopped. Opera can do it instead (UMAY_FLIGHTS_BROWSER=opera)."


class Hidden:
    """An invisible Chromium of Umay's own (Playwright), the owner's choice 2026-11-21 ("try the invisible browser"):
    Opera isn't touched. Google's cookie page is answered "Reject all", as a person would. Tried live 2026-11-21:
    no robot check, a day in 5-7 s, the same result lines as in Opera."""

    def __enter__(self):
        os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", os.path.join(os.environ.get("LOCALAPPDATA", ""), "ms-playwright"))
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(headless=True)
        # no timezone_id: Chromium takes this PC's own
        self._page = self._browser.new_context(locale="en-GB", viewport={"width": 1366, "height": 900}).new_page()
        return self

    def __exit__(self, *exc):
        for close in (lambda: self._browser.close(), lambda: self._pw.stop()):
            try:
                close()
            except Exception:
                pass

    def fetch(self, origin, destination, day):
        page = self._page
        page.goto(search_url(origin, destination, day), wait_until="domcontentloaded", timeout=45000)
        if "consent.google" in page.url:
            for label in ("Reject all", "Tümünü reddet", "Alle ablehnen"):
                button = page.get_by_role("button", name=label)
                if button.count():
                    button.first.click()
                    break
            page.wait_for_load_state("domcontentloaded", timeout=45000)
        # wait for the result LINES themselves: a heading ("Top flights") shows before the list is drawn, and on
        # 2026-11-23 half the days were read empty that way (3 s a day, 0 flights)
        text, end = "", time.time() + RESULT_WAIT
        while time.time() < end:
            text = page.inner_text("body")
            if RESULT.search(" ".join(text.replace("\xa0", " ").split())) or re.search(r"\bNo results\b", text):
                break
            time.sleep(1)
        time.sleep(2)  # the rest of the list (Other flights) is drawn a moment later
        text = page.inner_text("body")
        if re.search(r"unusual traffic|not a robot|captcha", text, re.I):
            raise RuntimeError(ROBOT)
        return [text]


class _Opera:
    """The Opera way (UMAY_FLIGHTS_BROWSER=opera): Opera started minimized if it is closed and closed again after."""

    def __enter__(self):
        self.started = ensure_opera()
        return self

    def __exit__(self, *exc):
        if self.started:
            close_opera()

    @staticmethod
    def fetch(origin, destination, day):
        return fetch_day(origin, destination, day)


def _source():
    return _Opera() if os.environ.get("UMAY_FLIGHTS_BROWSER", "").strip().lower() == "opera" else Hidden()


def run(text, tell, fetch=None, ask=None, today=None, browser=None):
    """The whole job: the request, each day's flights, the best ones. tell(text) gets the answer. fetch(origin,
    destination, day) -> page texts (tests give their own); none: the hidden browser (or Opera, by setting).
    browser: (start, close) around a test's fetch."""
    try:
        want = read_request(text, ask, today)
    except ValueError as e:
        tell(str(e))
        return None
    want = _carry_dates(want, text)
    _last.update(at=time.time(), days=list(want["days"]))
    _log(f"search: {want['origin']} -> {want['destination']}, {want['days'][0]} .. {want['days'][-1]}")
    if fetch is None:
        try:
            with _source() as source:
                return _search(want, tell, source.fetch)
        except Exception as e:  # the browser didn't start (Playwright missing, Opera not connecting)
            _log(f"browser: {type(e).__name__}: {e}")
            tell(f"I couldn't search flights: {e}")
            return None
    browser = browser or (lambda: False, lambda: None)
    try:
        started = browser[0]()
    except Exception as e:
        tell(f"I couldn't search flights: {e}")
        return None
    try:
        return _search(want, tell, fetch)
    finally:
        if started:
            browser[1]()


def _search(want, tell, fetch):
    """Each day through `fetch`, then the answer to `tell`."""
    flights, failed, why = [], [], ""
    for day in want["days"]:
        try:
            for attempt in range(EMPTY_RETRIES + 1):
                got = parse_results(fetch(want["origin"], want["destination"], day), day)
                _log(f"{day}: {len(got)} flights read" + (f" (try {attempt + 1})" if attempt else ""))
                if got:
                    break
                if attempt < EMPTY_RETRIES:
                    time.sleep(EMPTY_PAUSE)
            if not got:  # nothing twice: not "no flights" but a page that wasn't read, and the list must say so
                failed.append(day)
                continue
            flights += got
        except Exception as e:
            failed.append(day)
            why = str(e)
            _log(f"{day}: {type(e).__name__}: {e}")
            if why in (RELOAD, ROBOT):  # the next days would fail the same way
                break
    if why in (RELOAD, ROBOT) and not flights:
        tell(why)
        return None
    top, left_out = best(flights)
    span = f"{want['days'][0]:%d %b} – {want['days'][-1]:%d %b}"
    if not top:
        tell(f"I found no sensible flight from {want['origin']} to {want['destination']} for {span}"
             + (f" ({len(flights)} flights read, none sensible)" if flights else " (Google Flights gave me nothing to read)")
             + (f"; {len(failed)} days couldn't be read" if failed else "") + ".")
        return []
    text_out = (f"Cheapest sensible flights, {want['origin']} → {want['destination']}, {span}:\n"
                + "\n".join(f"{i}. {line(f, search_url(want['origin'], want['destination'], f['day']))}"
                            for i, f in enumerate(top, 1))
                + f"\n({len(flights)} flights read, {left_out} left out: odd stops, long waits or slow routes"
                + (f"; {len(failed)} days couldn't be read" if failed else "") + ".)")
    tell(text_out)
    return top


FLIGHT_WORDS = re.compile(r"\b(?:fly|flying|flights?|plane tickets?|air tickets?|uçuş\w*|uçak\w*|bilet\w*)\b", re.I)
WANT_WORDS = re.compile(r"\b(?:find|look|search|check|want|need|show|bul\w*|ara\b|bak\w*|istiyorum|lazım|cheap\w*|"
                        r"ucuz\w*|after|sonra|back|dön\w*|gitmek|gideceğim)\b", re.I)
DESTINATION = re.compile(r"\bto\s+[A-ZÇĞİÖŞÜ][\wçğıöşü-]+|\b[A-ZÇĞİÖŞÜ][\wçğıöşü]+['’]?y?[ae]\b")
NOT_A_SEARCH = re.compile(r"\b(?:delayed|cancel\w*|crash\w*|news|mode|simulator|status|rötar\w*|iptal|kaza\w*)\b", re.I)


ROUTE = re.compile(r"\bfrom\s+(?:[A-ZÇĞİÖŞÜ][\wçğıöşü-]*\s+){1,3}to\s+[A-ZÇĞİÖŞÜ]")
AIRPORT_WORDS = re.compile(r"\b(?:airport|havalimanı|havaalanı)\b", re.I)
GROUND = re.compile(r"\b(?:taxi|cab|uber|bus|train|tube|metro|drive|driving|walk\w*|directions?|otobüs|taksi|tren|yürü\w*)\b", re.I)
RECENT_MINUTES = 60   # a search this recent makes "search from X to Y" a flight search, and keeps its dates
RELATIVE_DATE = re.compile(r"\b(?:today|tomorrow|tonight|week\w*|month\w*|next|this|bugün|yarın|hafta\w*|ay|gelecek|önümüzdeki)\b", re.I)
_last = {"at": 0.0, "days": []}


def _recent(now=None):
    return ((time.time() if now is None else now) - _last["at"]) < RECENT_MINUTES * 60


def asked(text, now=None):
    """True when the owner plainly asks for flights to a place (handled before the model): a flight word, a wish
    ("find", "want", "after", "istiyorum") and a destination ("to Rome", "Roma'ya"); not a flight's news or status.
    Also "search from Berlin Airport to Rome" (2026-11-23: no flight word, so the model web-searched and made up
    an answer): a route "from X to Y" with an airport named, or any route within RECENT_MINUTES of a flight search;
    never a taxi, a train or a drive."""
    text = text or ""
    if NOT_A_SEARCH.search(text):
        return False
    if FLIGHT_WORDS.search(text) and WANT_WORDS.search(text) and DESTINATION.search(text):
        return True
    return bool(ROUTE.search(text) and WANT_WORDS.search(text) and not GROUND.search(text)
                and (AIRPORT_WORDS.search(text) or _recent(now)))


def _carry_dates(want, text, now=None):
    """A follow-up with no dates in its words ("also from Berlin") searches the days of the search before it."""
    if _recent(now) and _last["days"] and not dates_in(text) and not RELATIVE_DATE.search(text):
        _log("no dates in the words: the days of the search before")
        want["days"] = list(_last["days"])
    return want


_job = {"thread": None}


def tell(text):
    """The list to Telegram whole; at the PC the companion says it in short (its words come from the local model, which
    would squeeze a list), pointing to Telegram."""
    try:
        import telegram_listener
        telegram_listener.send(text)
    except Exception as e:
        _log(f"telegram: {type(e).__name__}: {e}")
    first = text.split("\n")
    # the best flight whole (price, day, times, airline, stops): asked "when is that?" the companion must know
    # (2026-11-23 it had only the price and said it had no date)
    top = re.sub(r"^\d+\.\s*", "", first[1]) if len(first) > 1 else ""
    unread = re.search(r"(\d+) days? couldn't be read", text)
    short = (f"The flight search is done. The cheapest sensible one is {top}. "
             + (f"{unread.group(1)} days couldn't be read, so a cheaper one may hide there. " if unread else "")
             + "The whole list is on Telegram.") if top else first[0]
    try:
        import companion
        if not companion.tell(short, "important", "flights"):
            import pc_tools
            pc_tools.fallback_notify(short)
    except Exception as e:
        _log(f"companion: {type(e).__name__}: {e}")


def start(text, tell=tell):
    """Starts the search on its own thread; the answer to give now."""
    if _job["thread"] is not None and _job["thread"].is_alive():
        return "I'm already looking for flights; I'll send that list first."
    _job["thread"] = threading.Thread(target=run, args=(text, tell), name="flight-finder", daemon=True)
    _job["thread"].start()
    return ("Looking for flights now, dear: I'll check each day in the background and send you the cheapest "
            "sensible ones in a few minutes.")
