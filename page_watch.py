"""Pages the owner wants watched (the owner, 2026-11-21, plan step 5a): a product's price and stock ("tell me if it goes
on sale or comes back in stock"), an App Store app's new version, or any page's text ("tell me when this page
changes"). All local: the page is fetched here (public addresses only, like local_search), nothing goes to a cloud model.

What is read, best first:
- a product: the shop's own machine-readable data in the page (schema.org Product / Offer in JSON-LD, or the
  price meta tags): price, currency, in stock or not. No such data: the local model reads price and stock out of the
  page text, and the price counts only if that number is written in the text (a model never invents a price here).
- an App Store app (apps.apple.com/.../id123): Apple's public lookup (itunes.apple.com/lookup): version, notes, price.
- a page: its text (trafilatura); lines that are only times, dates or counters are left out, so a clock on the page
  isn't a "change". A change is the lines added and removed.

What is told (watch_alerts.report): the owner's own condition met (below a price, down by a percent, the lowest price
seen, back in stock, a new app version) counts as asked: aloud at the PC, a call when away. Anything else that changed
(a smaller price move, a page's text) is judged by the local model with what the owner watches it for. A condition
that fired is told again only after it stopped holding (back above the price, out of stock again).

Watches live in %LOCALAPPDATA%\\Umay\\page_watch.json; a thread checks the due ones every TICK_SECONDS. Each has its
own gap (every_minutes, default 30, at least MIN_MINUTES). A page that can't be read FAIL_TELL times in a row is told
once. Log: %LOCALAPPDATA%\\Umay\\page_watch.log.
"""
import difflib
import hashlib
import json
import re
import threading
import time
import uuid
from datetime import datetime
from urllib.parse import urlparse

import paths

TICK_SECONDS = 60
DEFAULT_MINUTES = 30
MIN_MINUTES = 10
MAX_WATCHES = 30
FAIL_TELL = 6
PAGE_BYTES = 3_000_000
HISTORY = 200
TEXT_KEEP = 20000
APP_ID = re.compile(r"apps\.apple\.com/.*?/id(\d+)", re.I)
APP_COUNTRY = re.compile(r"apps\.apple\.com/([a-z]{2})/", re.I)
LD_JSON = re.compile(r"<script[^>]+type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>", re.I | re.S)
META_PRICE = re.compile(r"<meta[^>]+(?:property|name|itemprop)=[\"'](?:og:price:amount|product:price:amount|price)[\"'][^>]*>", re.I)
META_CURRENCY = re.compile(r"<meta[^>]+(?:property|name|itemprop)=[\"'](?:og:price:currency|product:price:currency|priceCurrency)[\"'][^>]*>", re.I)
CONTENT = re.compile(r"content=[\"']([^\"']+)[\"']", re.I)
VOLATILE = re.compile(r"^[\W\d_]*(?:\d{1,2}[:.]\d{2}(?::\d{2})?|\d{1,2}[./-]\d{1,2}[./-]\d{2,4}|\d+\s*(?:views?|izlenme|"
                      r"ago|önce|min|dk|sec|sn|hours?|saat)|updated|güncellendi)[\W\d_\w]{0,25}$", re.I)
IN_STOCK = ("instock", "instoreonly", "onlineonly", "limitedavailability", "preorder", "presale")
OUT_STOCK = ("outofstock", "soldout", "discontinued", "backorder")

_lock = threading.Lock()


def _home():
    return paths.voice_home().parent  # %LOCALAPPDATA%\Umay


def _log(text):
    try:
        with open(_home() / "page_watch.log", "a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {text}\n")
    except OSError:
        pass


# --- reading a page (pure parts are tested) ----------------------------------------------------------------------

def number(text):
    """A price written as "1.299,90", "1,299.90", "1299" or "£12.50" -> float, else None."""
    m = re.search(r"\d[\d.,\s]*", str(text or ""))
    if not m:
        return None
    raw = re.sub(r"\s", "", m.group(0)).rstrip(".,")
    if "," in raw and "." in raw:
        raw = raw.replace(".", "").replace(",", ".") if raw.rfind(",") > raw.rfind(".") else raw.replace(",", "")
    elif "," in raw:
        whole, _, tail = raw.rpartition(",")
        raw = raw.replace(",", ".") if len(tail) != 3 else raw.replace(",", "")
    elif raw.count(".") > 1 or (raw.count(".") == 1 and len(raw.rpartition(".")[2]) == 3 and len(raw) > 4):
        raw = raw.replace(".", "")
    try:
        return float(raw)
    except ValueError:
        return None


def _walk(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk(value)


def _types(node):
    t = node.get("@type")
    return {str(x).lower() for x in (t if isinstance(t, list) else [t]) if x}


def _stock(value):
    word = str(value or "").rsplit("/", 1)[-1].lower().replace(" ", "")
    if word in IN_STOCK:
        return True
    if word in OUT_STOCK:
        return False
    return None


def structured(html):
    """{"price", "currency", "in_stock", "name"} from the page's JSON-LD or price meta tags, else None."""
    found = {}
    for block in LD_JSON.findall(html or ""):
        try:
            data = json.loads(block.strip().strip(";"))
        except ValueError:
            continue
        for node in _walk(data):
            types = _types(node)
            if "product" in types and node.get("name") and "name" not in found:
                found["name"] = str(node["name"])[:120]
            if types & {"offer", "aggregateoffer"} or ("price" in node and "pricecurrency" in {k.lower() for k in node}):
                price = number(node.get("price") if node.get("price") not in (None, "") else node.get("lowPrice"))
                if price is not None and "price" not in found:
                    found["price"] = price
                    found["currency"] = str(node.get("priceCurrency") or "")
                if "availability" in node and "in_stock" not in found:
                    found["in_stock"] = _stock(node["availability"])
    if "price" not in found:
        meta = META_PRICE.search(html or "")
        content = CONTENT.search(meta.group(0)) if meta else None
        if content and number(content.group(1)) is not None:
            found["price"] = number(content.group(1))
            cur = META_CURRENCY.search(html or "")
            cur = CONTENT.search(cur.group(0)) if cur else None
            found["currency"] = cur.group(1) if cur else ""
    return found if "price" in found or "in_stock" in found else None


def page_lines(text):
    """The page's text as lines worth comparing: no empty lines, no clocks, dates or counters."""
    out = []
    for line in (text or "").splitlines():
        line = " ".join(line.split())
        if len(line) < 3 or VOLATILE.match(line):
            continue
        out.append(line)
    return out


def changed_lines(old, new, most=6):
    """(added, removed) lines between two page_lines lists."""
    added, removed = [], []
    for op in difflib.ndiff(old, new):
        if op.startswith("+ "):
            added.append(op[2:])
        elif op.startswith("- "):
            removed.append(op[2:])
    return added[:most], removed[:most]


def price_in_text(price, text):
    """True when `price` is written in `text` in some usual way (1299.9 -> "1.299,90", "1,299.90", "1299,9" ...)."""
    if price is None:
        return False
    for found in re.findall(r"\d[\d.,]*", text or ""):
        value = number(found)
        if value is not None and abs(value - price) < 0.005:
            return True
    return False


def money(price, currency=""):
    if price is None:
        return "?"
    text = f"{price:,.2f}".rstrip("0").rstrip(".") if price != int(price) else f"{int(price):,}"
    return f"{text} {currency}".strip()


# --- the rules (pure) --------------------------------------------------------------------------------------------

def evaluate(watch, now_read):
    """[(fact, asked)] for a fresh reading of `watch`, and updates the watch's state in place."""
    out = []
    name = watch.get("label") or watch["url"]
    rule = watch.get("rule") or {}
    last = watch.get("last") or {}
    kind = watch["kind"]
    if kind == "app":
        if last.get("version") and now_read.get("version") and now_read["version"] != last["version"]:
            notes = (now_read.get("notes") or "").strip()
            out.append((f"{name} has a new version on the App Store: {now_read['version']} (was {last['version']})."
                        + (f" Notes: {notes[:200]}" if notes else ""), True))
    elif kind == "product":
        price, stock = now_read.get("price"), now_read.get("in_stock")
        cur = now_read.get("currency") or last.get("currency") or ""
        before = last.get("price")
        fired = watch.setdefault("fired", {})
        if rule.get("in_stock"):
            if stock is True and not fired.get("in_stock") and last.get("in_stock") is not True:
                out.append((f"{name} is back in stock" + (f", at {money(price, cur)}" if price else "") + ".", True))
                fired["in_stock"] = True
            elif stock is False:
                fired["in_stock"] = False
        if price is not None:
            if rule.get("below") is not None:
                if price <= rule["below"] and not fired.get("below"):
                    out.append((f"{name} is now {money(price, cur)}, at or under your limit of {money(rule['below'], cur)}.", True))
                    fired["below"] = True
                elif price > rule["below"]:
                    fired["below"] = False
            if rule.get("drop_percent"):
                base = watch.get("base_price") or before
                if base and price <= base * (1 - rule["drop_percent"] / 100) and not fired.get("drop"):
                    out.append((f"{name} dropped {100 * (1 - price / base):.0f}%: {money(base, cur)} -> {money(price, cur)}.", True))
                    fired["drop"] = True
                elif base and price > base * (1 - rule["drop_percent"] / 100):
                    fired["drop"] = False
            lowest = watch.get("lowest")
            if rule.get("lowest") and lowest is not None and price < lowest:
                out.append((f"{name} is at its lowest price seen: {money(price, cur)} (lowest before {money(lowest, cur)}).", True))
            # no condition of the owner's: a drop is judged; with one, only the condition is told (no noise)
            if not out and not any(v not in (None, False, 0) for v in rule.values()) and before is not None and price < before:
                out.append((f"The price of {name} went down from {money(before, cur)} to {money(price, cur)} "
                            f"({100 * (1 - price / before):.0f}% less). The owner watches it for: "
                            f"{watch.get('what') or 'a lower price'}.", False))
            watch["lowest"] = price if lowest is None else min(lowest, price)
            watch.setdefault("history", []).append([int(time.time()), price])
            watch["history"] = watch["history"][-HISTORY:]
    else:
        old, new = last.get("lines") or [], now_read.get("lines") or []
        if old and new != old:
            added, removed = changed_lines(old, new)
            if added or removed:
                parts = []
                if added:
                    parts.append("new: " + " | ".join(a[:120] for a in added[:3]))
                if removed:
                    parts.append("gone: " + " | ".join(r[:120] for r in removed[:2]))
                out.append((f"The page {name} changed ({'; '.join(parts)}). The owner watches it for: "
                            f"{watch.get('what') or 'any change'}.", False))
    keep = {k: v for k, v in now_read.items() if k != "text"}
    if "lines" in keep:
        keep["lines"] = keep["lines"][:400]
    first = not last
    watch["last"] = keep
    # The first reading is the starting point: nothing is told (the conditions it already meets are marked as
    # fired, so "under 1000" when it is 950 already waits for it to go above and come back; add() says the price).
    return [] if first else out


# --- fetching ---------------------------------------------------------------------------------------------------

def _get(url, accept_json=False):
    import requests
    import local_search
    if not local_search.public_address(url):
        raise ValueError("not a public address")
    headers = {"User-Agent": local_search.AGENT, "Accept-Language": "en,tr;q=0.8"}
    with requests.get(url, headers=headers, timeout=20, stream=True, allow_redirects=True) as r:
        if not local_search.public_address(r.url):
            raise ValueError("redirected to a non-public address")
        r.raise_for_status()
        body = b""
        for chunk in r.iter_content(65536):
            body += chunk
            if len(body) >= PAGE_BYTES:
                break
        return body.decode(r.encoding or r.apparent_encoding or "utf-8", errors="replace")


def _text(html):
    import trafilatura
    return trafilatura.extract(html, include_comments=False, include_tables=True, favor_recall=True) or ""


EXTRACT_SCHEMA = {"type": "object", "properties": {
    "price": {"type": ["number", "null"]}, "currency": {"type": "string"}, "in_stock": {"type": ["boolean", "null"]}},
    "required": ["price", "currency", "in_stock"]}


def _model_read(text, what):
    """Price and stock read by the local model from the page text; the price only if it is written there."""
    import memory_cortex
    answer = memory_cortex.ask_json(
        "The text of a shop's product page follows. What is the product's current price (the number as written, no "
        "currency sign), its currency (code or sign), and is it in stock (true / false / null if the page doesn't say)? "
        f"The owner watches it for: {what or 'its price'}.\n\n{text[:5000]}", EXTRACT_SCHEMA, timeout=180)
    price = answer.get("price")
    if not price_in_text(price, text):
        price = None
    return {"price": price, "currency": str(answer.get("currency") or "")[:8], "in_stock": answer.get("in_stock")}


def read(watch):
    """A fresh reading of the watch's page: what evaluate() compares."""
    url = watch["url"]
    if watch["kind"] == "app":
        m = APP_ID.search(url)
        country = (APP_COUNTRY.search(url).group(1) if APP_COUNTRY.search(url) else "us")
        data = json.loads(_get(f"https://itunes.apple.com/lookup?id={m.group(1)}&country={country}"))
        item = (data.get("results") or [{}])[0]
        if not item:
            raise ValueError("Apple's lookup didn't find the app")
        return {"version": item.get("version"), "notes": (item.get("releaseNotes") or "")[:600],
                "price": item.get("price"), "name": item.get("trackName")}
    html = _get(url)
    if watch["kind"] == "product":
        got = structured(html)
        if got is None:
            got = _model_read(_text(html), watch.get("what"))
        if got.get("price") is None and got.get("in_stock") is None:
            raise ValueError("no price or stock could be read on the page")
        return got
    lines = page_lines(_text(html))
    if not lines:
        raise ValueError("the page shows no text (it may be drawn by JavaScript)")
    return {"lines": lines, "hash": hashlib.sha1("\n".join(lines).encode()).hexdigest()}


def kind_of(url, what=""):
    if APP_ID.search(url or ""):
        return "app"
    if re.search(r"\b(price|fiyat|indirim|discount|sale|stock|stok|cheaper|ucuz)", what or "", re.I):
        return "product"
    return "page"


# --- storage and the thread ---------------------------------------------------------------------------------------

def _path():
    return _home() / "page_watch.json"


def load():
    try:
        return json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def save(watches):
    try:
        _path().write_text(json.dumps(watches, ensure_ascii=False), encoding="utf-8")
    except OSError as e:
        _log(f"couldn't save: {e}")


def _report(fact, asked):
    import watch_alerts
    watch_alerts.report(fact, "page", asked=asked)


def check_one(watch, now=None, reader=read, report=_report):
    """Reads one watch, tells what its rules found; returns the facts told."""
    now = now or time.time()
    watch["last_check"] = now
    try:
        fresh = reader(watch)
    except Exception as e:
        watch["fails"] = watch.get("fails", 0) + 1
        watch["last_error"] = f"{type(e).__name__}: {str(e)[:150]}"
        _log(f"{watch['id']}: read failed ({watch['fails']}): {watch['last_error']}")
        if watch["fails"] == FAIL_TELL:
            report(f"I can't read the page I watch for you any more ({watch.get('label') or watch['url']}): "
                   f"{watch['last_error']}.", False)
        return []
    watch["fails"] = 0
    facts = evaluate(watch, fresh)
    for fact, asked in facts:
        _log(f"{watch['id']}: {'asked' if asked else 'judged'}: {fact[:200]}")
        report(fact, asked)
    return facts


def due(watch, now):
    return now - watch.get("last_check", 0) >= max(MIN_MINUTES, watch.get("every_minutes") or DEFAULT_MINUTES) * 60


def _run():
    while True:
        time.sleep(TICK_SECONDS)
        try:
            with _lock:
                watches = load()
                now = time.time()
                todo = [w for w in watches if due(w, now)]
            for w in todo:
                check_one(w)
            if todo:
                with _lock:
                    current = {w["id"]: w for w in load()}
                    for w in todo:
                        if w["id"] in current:
                            current[w["id"]] = w
                    save(list(current.values()))
        except Exception as e:
            _log(f"round failed: {type(e).__name__}: {e}")


def start():
    threading.Thread(target=_run, name="page-watch", daemon=True).start()


# --- the tool ---------------------------------------------------------------------------------------------------

def describe(w):
    rule = w.get("rule") or {}
    wants = [f"under {money(rule['below'], (w.get('last') or {}).get('currency', ''))}" if rule.get("below") is not None else "",
             f"down {rule['drop_percent']}%" if rule.get("drop_percent") else "",
             "lowest price" if rule.get("lowest") else "", "back in stock" if rule.get("in_stock") else ""]
    last = w.get("last") or {}
    now = (f"now {money(last.get('price'), last.get('currency', ''))}" if last.get("price") is not None else
           f"version {last['version']}" if last.get("version") else "")
    if last.get("in_stock") is not None:
        now += (", " if now else "") + ("in stock" if last["in_stock"] else "out of stock")
    return (f"{w.get('label') or w['url']} [{w['kind']}, every {w.get('every_minutes') or DEFAULT_MINUTES} min]"
            + (f" — tells: {', '.join(x for x in wants if x)}" if any(wants) else "")
            + (f" — {now}" if now else "") + (f" — last error: {w['last_error']}" if w.get("fails") else ""))


def add(url, what="", below=None, drop_percent=None, in_stock=False, lowest=False, every_minutes=None, label=""):
    url = (url or "").strip()
    if not urlparse(url).scheme.startswith("http"):
        return "Give the page's full address (https://...)."
    with _lock:
        watches = load()
        if len(watches) >= MAX_WATCHES:
            return f"I already watch {MAX_WATCHES} pages: remove one first."
    kind = "product" if (below is not None or drop_percent or in_stock or lowest) and not APP_ID.search(url) else kind_of(url, what)
    watch = {"id": f"w{uuid.uuid4().hex[:6]}", "url": url, "kind": kind, "what": (what or "")[:200],
             "label": (label or "")[:80], "every_minutes": max(MIN_MINUTES, int(every_minutes or DEFAULT_MINUTES)),
             "rule": {"below": below, "drop_percent": drop_percent, "in_stock": bool(in_stock), "lowest": bool(lowest)},
             "created": time.time()}
    try:
        first = read(watch)
    except Exception as e:
        return f"I couldn't read that page ({type(e).__name__}: {str(e)[:150]}), so I'm not watching it."
    if not watch["label"]:
        watch["label"] = (first.get("name") or urlparse(url).netloc)[:80]
    evaluate(watch, first)  # the first reading is the starting point: nothing told
    watch["base_price"] = (watch.get("last") or {}).get("price")
    watch["last_check"] = time.time()
    with _lock:
        watches = load()
        watches.append(watch)
        save(watches)
    _log(f"{watch['id']}: added {kind} {url}")
    return "Watching it: " + describe(watch) + ". I'll tell you when it happens (a call if you're away)."


def listing():
    watches = load()
    if not watches:
        return "I'm not watching any page."
    return "Pages I watch:\n" + "\n".join(f"{i}. {describe(w)}" for i, w in enumerate(watches, 1))


def remove(which):
    with _lock:
        watches = load()
        text = str(which or "").strip().lower()
        if text == "all":
            save([])
            return f"Stopped watching all {len(watches)} pages."
        keep, gone = [], []
        for i, w in enumerate(watches, 1):
            if text == str(i) or text == w["id"] or (text and (text in (w.get("label") or "").lower() or text in w["url"].lower())):
                gone.append(w)
            else:
                keep.append(w)
        if not gone:
            return "No watched page matches that. List them first."
        save(keep)
    return "Stopped watching: " + ", ".join(w.get("label") or w["url"] for w in gone) + "."


def page_watch(action: str, url: str = "", what: str = "", below: float = None, drop_percent: float = None,
               in_stock: bool = False, lowest: bool = False, every_minutes: int = None, which: str = "") -> str:
    action = (action or "").strip().lower()
    if action in ("add", "watch"):
        return add(url, what, below, drop_percent, in_stock, lowest, every_minutes)
    if action == "list":
        return listing()
    if action in ("remove", "stop", "delete"):
        return remove(which or url)
    return "Unknown action. Use add, list or remove."


TOOLS = [{
    "type": "function",
    "function": {
        "name": "page_watch",
        "description": (
            "Watches a web page for the user and tells them when it matters: a product's price drop or sale "
            "('below' a price, 'drop_percent', the 'lowest' price seen) or it coming back 'in_stock', an App Store "
            "app's new version, or any change on a page ('what' says what they care about). 'list' them, 'remove' "
            "one. Needs the page's full address."),
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["add", "list", "remove"]},
            "url": {"type": "string", "description": "The page's full address (https://...)."},
            "what": {"type": "string", "description": "What the user watches it for, in their words."},
            "below": {"type": "number", "description": "Tell when the price is at or under this (the number only)."},
            "drop_percent": {"type": "number", "description": "Tell when the price fell this many percent."},
            "in_stock": {"type": "boolean", "description": "Tell when it is back in stock."},
            "lowest": {"type": "boolean", "description": "Tell when it reaches its lowest price seen."},
            "every_minutes": {"type": "integer", "description": "How often to look (default 30, at least 10)."},
            "which": {"type": "string", "description": "For 'remove': its number, a name, or 'all'."},
        }, "required": ["action"]},
    },
}]
TOOL_FUNCTIONS = {"page_watch": page_watch}
