#!/usr/bin/env python3
"""
PS5 Pro restock ALERT for Amazon (alert only: never logs in, never adds to cart, never buys).

Checks one or more Amazon product pages, logged out, every ~8-15 s (random).
Alerts your phone (Pushover emergency and/or ntfy max priority) when the offer is
in stock, sold by Amazon.com, and at or under MAX_PRICE.

Standard library only (Python 3.8+). Settings come from a .env file next to this
script (see .env.example) or from environment variables:

  ASINS                 comma-separated ASINs to watch        (default B0FTMY4YZ2)
  MAX_PRICE             alert only at or under this price      (default 920)
  REQUIRE_AMAZON_SELLER 1 = only "sold by Amazon.com"          (default 1)
  MIN_INTERVAL / MAX_INTERVAL  seconds between checks          (default 8 / 15)
  BACKOFF_MIN / BACKOFF_MAX    seconds after CAPTCHA or error  (default 45 / 90)
  COOLDOWN              seconds before re-alerting the same
                        restock while it stays in stock        (default 900)
  BLOCKED_WARN_MINUTES  warn you once if blocked this long     (default 20)

  PUSHOVER_TOKEN, PUSHOVER_USER          enable Pushover
  PUSHOVER_SOUND        optional sound name (e.g. siren, persistent)
  NTFY_TOPIC            enable ntfy (pick a long random topic name)
  NTFY_SERVER           default https://ntfy.sh
  NTFY_TOKEN            optional access token

  PSD_ENABLE            1 = also watch PlayStation Direct (default 1)
  PSD_PAGE_URL          PS Direct product page (default: US PS5 Pro page)
  PSD_PRODUCT_CODES     PS Direct product code(s) (default 1000050805, US PS5 Pro 2TB)
  PSD_INTERVAL          seconds between PS Direct stock checks (default 20)

  WATCH_RESTOCKBUDDY    1 = also check Restock Buddy's PS5 Pro page every
                        RB_INTERVAL seconds (default 60) as a second signal

Usage:
  python3 ps5_alert.py                 run forever
  python3 ps5_alert.py --once          one check, print what it saw, exit
  python3 ps5_alert.py --test-alert    send a one-time test alert to your phone
                                       (add --emergency to test the repeating alert)
  python3 ps5_alert.py --parse FILE    parse a saved HTML page (debugging)
  python3 ps5_alert.py --dump          save the fetched page and print what it found
  python3 ps5_alert.py --dump psd      same for PlayStation Direct (page + stock API)
  python3 ps5_alert.py --log 10        show the last 10 checks and alerts (add --all for every line)
"""

import gzip
import html as htmlmod
import http.cookiejar
import json
import logging
import logging.handlers
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import datetime
try:
    from zoneinfo import ZoneInfo
except ImportError:  # Python < 3.9
    ZoneInfo = None

AMAZON_MERCHANT_ID = "ATVPDKIKX0DER"  # Amazon.com's own seller id
RB_URL = "https://restockbuddy.app/p/playstation-5-pro-console"

USER_AGENTS = [
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Safari/605.1.15",
]


def load_dotenv():
    """Read KEY=VALUE lines from .env next to this script (does not override real env vars)."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            os.environ.setdefault(k.strip(), v)


load_dotenv()


def env(name, default):
    v = os.environ.get(name)
    return default if v is None or v.strip() == "" else v.strip()


CFG = {
    "asins": [a.strip() for a in env("ASINS", "B0FTMY4YZ2").split(",") if a.strip()],
    "max_price": float(env("MAX_PRICE", "920")),
    "require_amazon": env("REQUIRE_AMAZON_SELLER", "1") == "1",
    "min_iv": float(env("MIN_INTERVAL", "8")),
    "max_iv": float(env("MAX_INTERVAL", "15")),
    "bo_min": float(env("BACKOFF_MIN", "45")),
    "bo_max": float(env("BACKOFF_MAX", "90")),
    "cooldown": float(env("COOLDOWN", "900")),
    "blocked_warn": float(env("BLOCKED_WARN_MINUTES", "20")) * 60,
    "po_token": env("PUSHOVER_TOKEN", ""),
    "po_user": env("PUSHOVER_USER", ""),
    "po_sound": env("PUSHOVER_SOUND", ""),
    "ntfy_topic": env("NTFY_TOPIC", ""),
    "ntfy_server": env("NTFY_SERVER", "https://ntfy.sh").rstrip("/"),
    "ntfy_token": env("NTFY_TOKEN", ""),
    "watch_rb": env("WATCH_RESTOCKBUDDY", "0") == "1",
    "rb_interval": float(env("RB_INTERVAL", "60")),
    "psd": env("PSD_ENABLE", "1") == "1",
    "psd_page": env("PSD_PAGE_URL", "https://direct.playstation.com/en-us/buy-consoles/playstation5-pro-console"),
    "psd_codes": [c.strip() for c in env("PSD_PRODUCT_CODES", "1000050805").split(",") if c.strip()],
    "psd_interval": float(env("PSD_INTERVAL", "20")),
    "psd_page_interval": float(env("PSD_PAGE_INTERVAL", "120")),
    "psd_backoff": float(env("PSD_BACKOFF", "120")),
    "log_tz": env("LOG_TIMEZONE", "America/Chicago"),
    "log_file": env("LOG_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                             "logs", "checks.log")),
}


try:
    _TZ = ZoneInfo(CFG["log_tz"]) if ZoneInfo else None
except Exception:
    _TZ = None
_file_log = None


def _get_file_log():
    """Rotating file log: logs/checks.log, 2 MB per file, 5 old files kept."""
    global _file_log
    if _file_log is None:
        _file_log = logging.getLogger("ps5file")
        _file_log.setLevel(logging.INFO)
        _file_log.propagate = False
        try:
            os.makedirs(os.path.dirname(CFG["log_file"]), exist_ok=True)
            h = logging.handlers.RotatingFileHandler(CFG["log_file"], maxBytes=2_000_000,
                                                     backupCount=5, encoding="utf-8")
            h.setFormatter(logging.Formatter("%(message)s"))
            _file_log.addHandler(h)
        except Exception as e:
            print(f"(log file disabled: {e})", flush=True)
    return _file_log


def log(msg, kind="INFO"):
    now = datetime.now(_TZ) if _TZ else datetime.now()
    line = f"{now.strftime('%Y-%m-%d %H:%M:%S')} {kind:5} {msg}"
    print(line, flush=True)
    _get_file_log().info(line)


def show_log(n, everything=False):
    path = CFG["log_file"]
    lines = []
    for p in (path + ".1", path):
        if os.path.exists(p):
            with open(p, encoding="utf-8", errors="replace") as f:
                lines.extend(f.read().splitlines())
    if not everything:
        lines = [l for l in lines if " CHECK " in l or " ALERT " in l]
    if not lines:
        print(f"no log yet ({path})")
        return
    for l in lines[-n:]:
        print(l)


# ---------------------------------------------------------------- fetching

_jar = http.cookiejar.CookieJar()
_opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(_jar))
_ua = random.choice(USER_AGENTS)


def fetch_ex(url, timeout=20, extra_headers=None):
    """Return (status_code, text, final_url). Raises on network errors."""
    headers = {
        "User-Agent": _ua,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip, deflate",
        "Cache-Control": "no-cache",
        "Upgrade-Insecure-Requests": "1",
    }
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, headers=headers)
    final = url
    try:
        resp = _opener.open(req, timeout=timeout)
        code = resp.status
        raw = resp.read()
        enc = resp.headers.get("Content-Encoding", "")
        final = resp.geturl() or url
    except urllib.error.HTTPError as e:
        code = e.code
        raw = e.read() or b""
        enc = e.headers.get("Content-Encoding", "") if e.headers else ""
        final = e.geturl() or url
    if "gzip" in enc:
        raw = gzip.decompress(raw)
    elif "deflate" in enc:
        raw = zlib.decompress(raw)
    return code, raw.decode("utf-8", errors="replace"), final


def fetch(url, timeout=20):
    """Return (status_code, text). Raises on network errors."""
    code, text, _ = fetch_ex(url, timeout)
    return code, text


# ---------------------------------------------------------------- parsing

def strip_tags(s):
    s = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", s)
    s = re.sub(r"(?s)<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", htmlmod.unescape(s)).strip()


def block_by_id(page, el_id, length=6000):
    """Text of the region starting at the element with this id (rough but robust)."""
    m = re.search(r'id\s*=\s*["\']%s["\']' % re.escape(el_id), page)
    if not m:
        return None
    start = page.rfind("<", 0, m.start())
    start = m.start() if start < 0 else start
    return page[start:start + length]


def parse_price(s):
    m = re.search(r"\$\s*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{2})?)", s)
    return float(m.group(1).replace(",", "")) if m else None


def parse_amazon(page, http_code=200):
    """Return a dict describing what the product page shows."""
    r = {"status": "ok", "in_stock": None, "sold_by_amazon": None, "price": None,
         "availability": "", "seller": "", "title": ""}
    low = page.lower()

    if ("validatecaptcha" in low or "enter the characters you see below" in low
            or "not a robot" in low or "api-services-support@amazon.com" in low
            or "automated access to amazon data" in low):
        r["status"] = "captcha"
        return r
    if http_code == 404 or "looking for something?" in low and "dogsofamazon" in low:
        r["status"] = "not_found"
        return r
    if http_code >= 500 or http_code == 429:
        r["status"] = f"http_{http_code}"
        return r
    if 'id="producttitle"' not in low and "id='producttitle'" not in low:
        r["status"] = "unknown_page"
        return r

    t = block_by_id(page, "productTitle", 800)
    if t:
        mt = re.search(r">(.*?)</", t, re.S)
        r["title"] = strip_tags(mt.group(1))[:120] if mt else ""

    # ---- availability
    av = ""
    for el in ("availability", "outOfStock", "outOfStockBuyBox_feature_div",
               "availabilityInsideBuyBox_feature_div", "exportsBuybox_feature_div"):
        av_block = block_by_id(page, el, 1500)
        if av_block:
            end = av_block.find("</div>")
            av = strip_tags(av_block[: end if end > 0 else 600])
            if av:
                break
    r["availability"] = av[:120]
    avl = av.lower()
    has_cart = bool(re.search(r'id=["\']add-to-cart-button["\']|name=["\']submit\.add-to-cart["\']', page))
    has_buynow = bool(re.search(r'id=["\']buy-now-button["\']', page))
    out_words = ("currently unavailable" in avl or "out of stock" in avl
                 or "temporarily out of stock" in avl)
    in_words = ("in stock" in avl or re.search(r"only \d+ left", avl) is not None)
    # "See All Buying Options" without a cart button = no main offer
    if out_words and not has_cart:
        r["in_stock"] = False
    elif has_cart or has_buynow or (in_words and not out_words):
        r["in_stock"] = True
    else:
        r["in_stock"] = False

    # ---- seller
    signals_amz, signals_other = 0, 0
    if re.search(r'name=["\']merchantID["\'][^>]*value=["\']%s["\']|value=["\']%s["\'][^>]*name=["\']merchantID["\']'
                 % (AMAZON_MERCHANT_ID, AMAZON_MERCHANT_ID), page):
        signals_amz += 1
    elif re.search(r'name=["\']merchantID["\'][^>]*value=["\'][A-Z0-9]{8,}["\']', page):
        signals_other += 1
    seller_txt = ""
    for el in ("merchantInfoFeature_feature_div", "merchant-info", "sellerProfileTriggerId",
               "tabular-buybox", "offerDisplayFeatures_desktop"):
        b = block_by_id(page, el, 2500)
        if b:
            seller_txt += " " + strip_tags(b)[:400]
    sl = seller_txt.lower()
    m = re.search(r"sold by\s*:?\s*(.{1,40})", seller_txt, re.I)
    if m:
        after = m.group(1).strip()
        if after.lower().startswith("amazon.com"):
            r["seller"] = "Amazon.com"
            signals_amz += 1
        else:
            r["seller"] = " ".join(after.split()[:4])
            signals_other += 1
    if signals_amz and not signals_other:
        r["sold_by_amazon"] = True
    elif signals_other and not signals_amz:
        r["sold_by_amazon"] = False
    # else: unknown (None)

    # ---- price (buy box first)
    for el in ("corePrice_feature_div", "corePriceDisplay_desktop_feature_div",
               "apex_desktop", "price_inside_buybox", "newBuyBoxPrice", "priceblock_ourprice"):
        b = block_by_id(page, el, 3000)
        if b:
            mo = re.search(r'class=["\']a-offscreen["\'][^>]*>\s*([^<]+)<', b)
            p = parse_price(mo.group(1)) if mo else parse_price(strip_tags(b)[:300])
            if p:
                r["price"] = p
                break
    # No page-wide fallback: other products on the page carry their own prices.
    return r


def decide(r):
    """Return (alert_level, reason). alert_level: 0 none, 1 'maybe', 2 'sure'."""
    if r["status"] != "ok" or not r["in_stock"]:
        return 0, ""
    price_ok = r["price"] is None or r["price"] <= CFG["max_price"]
    if r["price"] is not None and not price_ok:
        return 0, f"in stock but ${r['price']:.2f} > ${CFG['max_price']:.2f}"
    if CFG["require_amazon"]:
        if r["sold_by_amazon"] is False:
            return 0, f"in stock but sold by {r['seller'] or 'a third party'}"
        if r["sold_by_amazon"] is None:
            return 1, "in stock, seller unclear"
    if r["price"] is None:
        return 1, "in stock, price unclear"
    return 2, "in stock, Amazon.com, price ok"


def parse_restockbuddy(page):
    """Return list of stores Restock Buddy currently shows as in stock (heuristic)."""
    text = strip_tags(page)
    if "sold out everywhere" in text.lower():
        return []
    stores = ["PlayStation Direct", "Best Buy", "Target", "GameStop", "Amazon", "Walmart"]
    found = []
    for s in stores:
        for m in re.finditer(re.escape(s), text):
            window = text[m.end(): m.end() + 80].lower()
            if "in stock" in window and "sold out" not in window.split("in stock")[0]:
                found.append(s)
                break
    return found or ["(unknown store)"]


# ---------------------------------------------------------------- PlayStation Direct
#
# The PS Direct product page ships every button state in its HTML ("Add to Cart",
# "Currently Unavailable", ...) and JavaScript picks one from this stock API, so the
# script reads the API, the same one the page itself calls. When demand is high,
# PS Direct sends visitors to a waiting room (queue-it); seeing that is a signal too.

PSD_API = ("https://api.direct.playstation.com/commercewebservices/ps-direct-us/"
           "products/productList?fields=BASIC&productCodes={codes}")
PSD_FALLBACK_CODES = ["1000050805"]  # US PS5 Pro 2TB on PS Direct (read from its stock API, Dec 2026)


def psd_find_codes(page):
    """Product codes mentioned in the PS Direct page (most likely first)."""
    found = []
    for pat in (r'data-product-code\s*=\s*["\'](\d{6,10})["\']',
                r'"productCode"\s*:\s*"(\d{6,10})"',
                r'data-sku\s*=\s*["\'](\d{6,10})["\']',
                r'"sku"\s*:\s*"(\d{6,10})"'):
        found += re.findall(pat, page)
    if not found:
        nums = re.findall(r"\b(1000\d{6})\b", page)
        found = sorted(set(nums), key=lambda n: -nums.count(n))[:3]
    return list(dict.fromkeys(found))


def psd_is_queue(page, final_url):
    """True only when we were sent to the waiting room itself.

    The normal product page carries queue-it scripts and "queue" words in its code,
    so only the address we ended up at and the page title count."""
    host = urllib.parse.urlparse(final_url or "").netloc.lower()
    if "queue" in host:
        return True
    mt = re.search(r"(?is)<title>(.*?)</title>", page or "")
    title = strip_tags(mt.group(1)).lower() if mt else ""
    return any(w in title for w in ("queue", "waiting room", "you are now in line"))


def _psd_matches(pr, wanted):
    c = str(pr.get("code") or "")
    base = str(pr.get("baseProduct") or "")
    if base.endswith("Base"):
        base = base[:-4]
    return c in wanted or base in wanted


def psd_parse_api(code, text, wanted=None):
    """Return (status, [items]). Each item: code, name, stock_status, in_stock, level, price."""
    if code in (403, 429) or code >= 500:
        return f"http_{code}", []
    t = (text or "").strip()
    if not t.startswith("{"):
        return "blocked", []
    try:
        data = json.loads(t)
    except ValueError:
        return "bad_json", []
    prods = data.get("products") or []
    if not prods:
        return "no_product", []
    if wanted and not any(_psd_matches(pr, wanted) for pr in prods):
        return "no_product", []
    items = []
    for pr in prods:
        if wanted and not _psd_matches(pr, wanted):
            continue  # the API can return other products (accessories); ignore them
        st = str(((pr.get("stock") or {}).get("stockLevelStatus")) or "")
        stl = st.lower()
        maxq = pr.get("maxOrderQuantity")
        price = (pr.get("price") or {}).get("value")
        if stl in ("instock", "lowstock"):
            level = 2 if (maxq is None or maxq > 0) else 1
        elif stl in ("outofstock", ""):
            level = 0
        else:
            level = 1  # unknown status that isn't "out of stock": worth a look
        items.append({"code": str(pr.get("code") or ""), "name": str(pr.get("name") or "")[:60],
                      "stock_status": st or "?", "in_stock": level > 0, "level": level,
                      "price": float(price) if isinstance(price, (int, float)) else None,
                      "maxq": maxq})
    return "ok", items


def psd_check(codes, page_codes=()):
    """Ask the stock API. It answered reliably when sent the same list of codes the
    product page uses, so send those too, then keep only the watched codes.
    Returns (status, items, start_of_reply)."""
    query = list(dict.fromkeys(list(codes) + list(page_codes)))
    url = PSD_API.format(codes=",".join(query))
    code, text, _ = fetch_ex(url, extra_headers={
        "Accept": "application/json, text/plain, */*",
        "Origin": "https://direct.playstation.com",
        "Referer": CFG["psd_page"],
    })
    status, items = psd_parse_api(code, text, wanted=set(codes))
    return status, items, " ".join((text or "")[:200].split())


def psd_check_page():
    """Fetch the product page: returns (http_code, codes_found, in_queue)."""
    code, page, final = fetch_ex(CFG["psd_page"])
    return code, psd_find_codes(page), psd_is_queue(page, final), page


def psd_describe(it):
    p = f"${it['price']:.2f}" if it["price"] else "price ?"
    stock = "IN STOCK" if it["in_stock"] else "out of stock"
    return f"PSD {it['code']} ok | {stock} | {p} | stockLevelStatus={it['stock_status']}"


# ---------------------------------------------------------------- alerts

def send_alert(title, message, url=None, urgent=True):
    sent = False
    if CFG["po_token"] and CFG["po_user"]:
        data = {"token": CFG["po_token"], "user": CFG["po_user"],
                "title": title, "message": message}
        if urgent:
            data.update({"priority": "2", "retry": "30", "expire": "900"})
        else:
            data["priority"] = "1"
        if CFG["po_sound"]:
            data["sound"] = CFG["po_sound"]
        if url:
            data.update({"url": url, "url_title": "Open on Amazon"})
        try:
            req = urllib.request.Request("https://api.pushover.net/1/messages.json",
                                         data=urllib.parse.urlencode(data).encode())
            urllib.request.urlopen(req, timeout=15).read()
            sent = True
            log(f"sent via Pushover: {title}", "ALERT")
        except Exception as e:
            log(f"Pushover failed: {e}")
    if CFG["ntfy_topic"]:
        body = {"topic": CFG["ntfy_topic"], "title": title, "message": message,
                "priority": 5 if urgent else 4, "tags": ["rotating_light"]}
        if url:
            body["click"] = url
            body["actions"] = [{"action": "view", "label": "Open", "url": url}]
        headers = {"Content-Type": "application/json"}
        if CFG["ntfy_token"]:
            headers["Authorization"] = f"Bearer {CFG['ntfy_token']}"
        try:
            req = urllib.request.Request(CFG["ntfy_server"], data=json.dumps(body).encode(),
                                         headers=headers)
            urllib.request.urlopen(req, timeout=15).read()
            sent = True
            log(f"sent via ntfy: {title}", "ALERT")
        except Exception as e:
            log(f"ntfy failed: {e}")
    if not sent:
        log(f"NO ALERT CHANNEL WORKED. {title}: {message}", "ALERT")
    return sent


# ---------------------------------------------------------------- main loop

def product_url(asin):
    return f"https://www.amazon.com/dp/{asin}"


def check_once(asin):
    code, page = fetch(product_url(asin))
    return parse_amazon(page, code)


def describe(asin, r):
    p = f"${r['price']:.2f}" if r["price"] else "price ?"
    s = {True: "Amazon.com", False: r["seller"] or "3rd party", None: "seller ?"}[r["sold_by_amazon"]]
    stock = {True: "IN STOCK", False: "out of stock", None: "stock ?"}[r["in_stock"]]
    av = f" | {r['availability'][:60]}" if r["availability"] else ""
    return f"{asin} {r['status']} | {stock} | {p} | {s}{av}"


def psd_step(psd):
    now = time.time()
    # page: find product codes, notice the waiting room
    if now >= psd["page_next"]:
        psd["page_next"] = now + CFG["psd_page_interval"]
        try:
            code, codes, queue, _ = psd_check_page()
            if codes:
                psd["page_codes"] = codes
            if codes and not CFG["psd_codes"] and codes[:1] != psd["codes"]:
                psd["codes"] = codes[:1]
                log(f"PSD product code from page: {codes[0]}")
            if queue and not psd["queue"]:
                ok = send_alert("PS Direct 开始排队了", "PlayStation Direct 出现排队页面，"
                                "通常是要补货。马上打开看看。", url=CFG["psd_page"], urgent=True)
                log(f"PSD page | WAITING ROOM | alert={'emergency' if ok else 'FAILED'}", "CHECK")
            elif code != 200 and not queue:
                log(f"PSD page http_{code} | alert=no", "CHECK")
            psd["queue"] = queue
        except Exception as e:
            log(f"PSD page error | {e} | alert=no", "CHECK")
    if now < psd["next"]:
        return
    if not psd["codes"]:
        psd["codes"] = list(PSD_FALLBACK_CODES)
        log(f"PSD: no product code found on page, trying {PSD_FALLBACK_CODES[0]}")
    try:
        status, items, head = psd_check(psd["codes"], psd["page_codes"])
    except Exception as e:
        status, items, head = f"error ({e})", [], ""
    if status != "ok":
        hint = f" (reply starts: {head[:120]})" if status in ("no_product", "bad_json", "blocked") else ""
        log(f"PSD {status}{hint} | backing off | alert=no", "CHECK")
        psd["next"] = now + random.uniform(CFG["psd_backoff"], CFG["psd_backoff"] * 1.5)
        psd["blocked_since"] = psd["blocked_since"] or now
        if not psd["warned"] and now - psd["blocked_since"] > CFG["blocked_warn"]:
            send_alert("PS Direct 检查被拦了", f"已经连续 {int((now - psd['blocked_since']) / 60)} 分钟"
                       "读不到 PlayStation Direct 的库存，暂时收不到它的提醒。", urgent=False)
            psd["warned"] = True
        return
    psd["blocked_since"], psd["warned"] = None, False
    psd["next"] = now + random.uniform(CFG["psd_interval"] * 0.8, CFG["psd_interval"] * 1.3)
    best = max(items, key=lambda it: it["level"])
    sent = "no"
    if best["level"]:
        if not psd["in"] or now - psd["last_alert"] > CFG["cooldown"]:
            p = f"${best['price']:.2f}" if best["price"] else "价格没读到"
            if best["level"] == 2:
                title, msg = "PS5 Pro 有货了！PlayStation Direct", f"{p}，马上去 PS Direct 下单（需要登录 PSN）。"
            else:
                title, msg = "PS Direct 可能有货", f"{p}，状态 {best['stock_status']}，自己打开确认一下。"
            ok = send_alert(title, msg, url=CFG["psd_page"], urgent=(best["level"] == 2))
            sent = ("emergency" if best["level"] == 2 else "normal") if ok else "FAILED"
            psd["last_alert"] = now
        else:
            sent = "no (already alerted)"
        psd["in"] = True
    else:
        psd["in"] = False
    for it in items:
        log(psd_describe(it) + (f" | alert={sent}" if it is best else ""), "CHECK")


def run():
    if not (CFG["po_token"] and CFG["po_user"]) and not CFG["ntfy_topic"]:
        log("WARNING: no Pushover or ntfy settings, alerts will only go to the log")
    log(f"watching {', '.join(CFG['asins'])}, max ${CFG['max_price']}, "
        f"every {CFG['min_iv']:.0f}-{CFG['max_iv']:.0f}s")
    state = {a: {"in": False, "last_alert": 0.0} for a in CFG["asins"]}
    blocked_since = None
    blocked_warned = False
    rb_next, rb_alerted = 0.0, False
    psd = {"next": 0.0, "page_next": 0.0, "codes": list(CFG["psd_codes"]), "page_codes": [], "in": False,
           "last_alert": 0.0, "queue": False, "blocked_since": None, "warned": False}
    if CFG["psd"]:
        log(f"also watching PlayStation Direct every {CFG['psd_interval']:.0f}s")

    while True:
        blocked = False
        for asin in CFG["asins"]:
            try:
                r = check_once(asin)
            except Exception as e:
                log(f"{asin} error | {e} | alert=no", "CHECK")
                blocked = True
                continue
            if r["status"] in ("captcha", "unknown_page") or r["status"].startswith("http_"):
                log(f"{asin} {r['status']} | backing off | alert=no", "CHECK")
                blocked = True
                continue
            level, reason = decide(r)
            st = state[asin]
            now = time.time()
            sent = "no"
            if level:
                fresh = not st["in"]
                if fresh or now - st["last_alert"] > CFG["cooldown"]:
                    p = f"${r['price']:.2f}" if r["price"] else "价格没读到"
                    if level == 2:
                        title = "PS5 Pro 有货了！Amazon 自营"
                        msg = f"{p}，{r['availability'] or 'In Stock'}。马上去下单。"
                    else:
                        title = "PS5 Pro 可能有货（自己确认卖家/价格）"
                        msg = f"{p}，{reason}。"
                    ok = send_alert(title, msg, url=product_url(asin), urgent=(level == 2))
                    sent = ("emergency" if level == 2 else "normal") if ok else "FAILED"
                    st["last_alert"] = now
                else:
                    sent = "no (already alerted)"
                st["in"] = True
            else:
                if st["in"]:
                    reason = (reason + "; " if reason else "") + "gone again"
                st["in"] = False
            log(describe(asin, r) + (f" | {reason}" if reason else "") + f" | alert={sent}", "CHECK")

        if CFG["psd"]:
            psd_step(psd)

        if CFG["watch_rb"] and time.time() >= rb_next:
            rb_next = time.time() + CFG["rb_interval"]
            try:
                code, page = fetch(RB_URL)
                stores = parse_restockbuddy(page) if code == 200 else None
                if stores is None:
                    log(f"Restock Buddy http {code}")
                elif stores and not rb_alerted:
                    send_alert("Restock Buddy：PS5 Pro 有店补货",
                               "显示有货：" + "、".join(stores), url=RB_URL, urgent=False)
                    rb_alerted = True
                elif not stores:
                    rb_alerted = False
            except Exception as e:
                log(f"Restock Buddy error: {e}")

        if blocked:
            blocked_since = blocked_since or time.time()
            if not blocked_warned and time.time() - blocked_since > CFG["blocked_warn"]:
                send_alert("补货脚本被 Amazon 拦了",
                           f"已经连续 {int((time.time()-blocked_since)/60)} 分钟查不到页面，"
                           "暂时收不到提醒。可以换到家里电脑跑。", urgent=False)
                blocked_warned = True
            time.sleep(random.uniform(CFG["bo_min"], CFG["bo_max"]))
        else:
            if blocked_warned:
                log("unblocked again")
            blocked_since, blocked_warned = None, False
            time.sleep(random.uniform(CFG["min_iv"], CFG["max_iv"]))


def main():
    args = sys.argv[1:]
    if "--log" in args:
        i = args.index("--log")
        n = int(args[i + 1]) if i + 1 < len(args) and args[i + 1].isdigit() else 10
        show_log(n, everything="--all" in args)
        return
    if "--test-alert" in args:
        emergency = "--emergency" in args
        msg = ("紧急提醒测试：会每 30 秒重复，点 Acknowledge 停止。" if emergency
               else "这是一条测试提醒，只响一次。手机响了就说明设置好了。")
        ok = send_alert("测试：PS5 Pro 补货提醒", msg,
                        url=product_url(CFG["asins"][0]), urgent=emergency)
        sys.exit(0 if ok else 1)
    if "--parse" in args:
        path = args[args.index("--parse") + 1]
        with open(path, encoding="utf-8", errors="replace") as f:
            r = parse_amazon(f.read())
        print(json.dumps(r, ensure_ascii=False, indent=2), "->", decide(r))
        return
    if "--dump" in args and "psd" in args:
        pcode, page, final = fetch_ex(CFG["psd_page"])
        with open("dump_psd_page.html", "w", encoding="utf-8") as f:
            f.write(page)
        codes = psd_find_codes(page)
        print(f"== PS Direct page  http={pcode}  bytes={len(page)}  final_url={final}")
        print("waiting room:", psd_is_queue(page, final))
        print("codes found on page:", codes or "(none)")
        mt = re.search(r"(?is)<title>(.*?)</title>", page)
        print("title:", strip_tags(mt.group(1))[:100] if mt else "?")
        use = CFG["psd_codes"] or codes[:1] or PSD_FALLBACK_CODES
        url = PSD_API.format(codes=",".join(dict.fromkeys(use + codes)))
        acode, atext, _ = fetch_ex(url, extra_headers={
            "Accept": "application/json, text/plain, */*",
            "Origin": "https://direct.playstation.com", "Referer": CFG["psd_page"]})
        with open("dump_psd_api.txt", "w", encoding="utf-8") as f:
            f.write(atext)
        print(f"== PS Direct stock API  codes={','.join(use)}  http={acode}  bytes={len(atext)}")
        print("start of reply:", " ".join(atext[:300].split()))
        status, items = psd_parse_api(acode, atext, wanted=set(use))
        print("parsed:", status)
        for it in items:
            print(" ", psd_describe(it), "| name:", it["name"], "| maxOrderQuantity:", it["maxq"])
        print("saved: dump_psd_page.html, dump_psd_api.txt")
        return
    if "--dump" in args:
        for asin in CFG["asins"]:
            code, page = fetch(product_url(asin))
            path = f"dump_{asin}.html"
            with open(path, "w", encoding="utf-8") as f:
                f.write(page)
            r = parse_amazon(page, code)
            ids = ["productTitle", "availability", "outOfStock", "add-to-cart-button",
                   "buy-now-button", "merchantID", "corePrice_feature_div",
                   "corePriceDisplay_desktop_feature_div", "tabular-buybox",
                   "merchantInfoFeature_feature_div", "buybox-see-all-buying-choices"]
            print(f"== {asin}  http={code}  bytes={len(page)}  saved={path}")
            print("title:", r["title"] or "?")
            print("status:", r["status"], "| stock:", r["in_stock"], "| price:", r["price"],
                  "| amazon:", r["sold_by_amazon"], "| seller:", r["seller"] or "?")
            print("availability:", r["availability"] or "(empty)")
            print("ids found:", ", ".join(i for i in ids
                  if re.search(r'id=["\']%s["\']' % re.escape(i), page)) or "(none)")
            mm = re.search(r'name=["\']merchantID["\'][^>]*value=["\']([A-Z0-9]+)', page)
            print("merchantID:", mm.group(1) if mm else "?")
            low = page.lower()
            for kw in ("currently unavailable", "temporarily out of stock", "in stock",
                       "see all buying options", "add to cart", "sold by"):
                print(f"  '{kw}': {low.count(kw)}")
            prices = list(dict.fromkeys(re.findall(r"\$[0-9]{2,4}(?:,[0-9]{3})*\.[0-9]{2}", page)))[:6]
            print("prices seen:", ", ".join(prices) or "(none)")
        return
    if "--once" in args:
        for asin in CFG["asins"]:
            r = check_once(asin)
            print(describe(asin, r), "->", decide(r))
        if CFG["psd"]:
            try:
                pcode, codes, queue, _ = psd_check_page()
                print(f"PSD page http={pcode} codes={codes or '(none)'} waiting_room={queue}")
                watch = CFG["psd_codes"] or codes[:1] or PSD_FALLBACK_CODES
                status, items, head = psd_check(watch, codes)
                print(f"PSD api status={status}")
                if status != "ok":
                    print("PSD reply starts:", head)
                for it in items:
                    print(psd_describe(it), "-> level", it["level"])
            except Exception as e:
                print(f"PSD error: {e}")
        return
    try:
        run()
    except KeyboardInterrupt:
        log("stopped")


if __name__ == "__main__":
    main()
