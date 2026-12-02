"""
Property Scout Greece - v5.0

Focused search for apartments in good Athens neighbourhoods:
- price cap per profile (default profile: EUR 130,000)
- floor >= 1, and an elevator is required above the 1st floor
- price per m2 well below the area's published average asking price
- auctions (pleistiriasmoi) are scanned on Landea and linked to the exact
  eauction.gr page; Spitogatos ads that mention an auction are matched to it

Sources:
- Spitogatos search pages (regular listings), with a detail-page check for
  floor / elevator / construction year on every candidate
- Landea area pages (auctions published on eauction.gr or in the court bulletin)

Set DRY_RUN=1 to print the Telegram messages instead of sending them.
"""

import os
import json
import time
import random
import hashlib
import logging
import re
import sys
import unicodedata
from datetime import datetime, date
from dataclasses import dataclass, asdict, field
from typing import Optional
from urllib.parse import urljoin

import requests

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID   = os.environ.get("TELEGRAM_CHAT_ID", "")
DRY_RUN = os.environ.get("DRY_RUN", "").strip() not in ("", "0", "false", "False")

PROFILES_FILE = "scraper/profiles.json"
RESULTS_FILE  = "scraper/results.json"
SEEN_FILE     = "scraper/seen_listings.json"

SPITOGATOS_BASE = "https://www.spitogatos.gr"
LANDEA_BASE     = "https://www.landea.gr"
EAUCTION_HOME   = "https://www.eauction.gr/"

LANDEA_MAX_PAGES = 3          # ~20 auctions per page
MAX_DETAIL_FETCHES = 40       # safety cap per profile and run


# ── Areas ─────────────────────────────────────────────────────────────────────
# key -> Hebrew name for messages, names used on the sites (to verify that a
# card really is in the area), and the URL slugs of each site.
AREAS = {
    "nea-smyrni": {
        "he": "נאה סמירני",
        "names": ["nea smyrni", "nea smirni", "νεα σμυρνη"],
        "spitogatos": "nea-smyrni", "landea": "nea-smyrni",
    },
    "palaio-faliro": {
        "he": "פאליאו פאלירו",
        "names": ["palaio faliro", "paleo faliro", "palaio faliron", "παλαιο φαληρο", "π. φαληρο"],
        "spitogatos": "palaio-faliro", "landea": "palaio-faliro",
    },
    "ymittos": {
        "he": "ימיטוס",
        "names": ["ymittos", "imittos", "ymmitos", "υμηττοσ"],
        "spitogatos": "ymittos", "landea": "ymittos",
    },
    "dafni": {
        "he": "דאפני",
        "names": ["dafni", "δαφνη"],
        "spitogatos": "dafni", "landea": "dafni",
    },
    "agios-dimitrios": {
        "he": "אגיוס דימיטריוס",
        "names": ["agios dimitrios", "ag. dimitrios", "αγιοσ δημητριοσ", "αγ. δημητριοσ"],
        "spitogatos": "agios-dimitrios", "landea": "agios-dimitrios",
    },
    "ilioupoli": {
        "he": "איליופולי",
        "names": ["ilioupoli", "ilioupolis", "ηλιουπολη"],
        "spitogatos": "ilioupoli", "landea": "ilioupoli",
    },
    "vyronas": {
        "he": "ויירונאס",
        "names": ["vyronas", "vironas", "byronas", "βυρωνασ"],
        "spitogatos": "vyronas", "landea": "vyronas",
    },
    "argyroupoli": {
        "he": "ארגירופולי",
        "names": ["argyroupoli", "argiroupoli", "αργυρουπολη"],
        "spitogatos": "argyroupoli", "landea": "argyroupoli",
    },
    "alimos": {
        "he": "אלימוס",
        "names": ["alimos", "αλιμοσ"],
        "spitogatos": "alimos", "landea": "alimos",
    },
    "kallithea": {
        "he": "קליתאה",
        "names": ["kallithea", "καλλιθεα"],
        "spitogatos": "kallithea", "landea": "kallithea",
    },
    "glyfada": {
        "he": "גליפאדה",
        "names": ["glyfada", "glifada", "γλυφαδα"],
        "spitogatos": "glyfada", "landea": "glyfada",
    },
    "athens-center": {
        "he": "מרכז אתונה",
        "names": ["athens - center", "athens center", "αθηνα"],
        "spitogatos": "athens-center", "landea": "athina",
    },
}


def area_info(area):
    info = AREAS.get(area)
    if info:
        return info
    # Unknown area key: use the key itself everywhere
    return {"he": area.replace("-", " ").title(),
            "names": [area.replace("-", " ")],
            "spitogatos": area, "landea": area}


# ── Text helpers ──────────────────────────────────────────────────────────────
def normalize(text):
    """Lower-case, strip Greek accents, final sigma -> sigma, squeeze spaces."""
    text = unicodedata.normalize("NFD", str(text or ""))
    text = "".join(c for c in text if unicodedata.category(c) != "Mn")
    text = text.lower().replace("ς", "σ")
    return re.sub(r"[ \t ]+", " ", text)


def parse_number(text):
    text = re.sub(r"[€$£\s]", "", str(text))
    match = re.search(r"\d[\d.,]*", text)
    if not match:
        return None
    raw = match.group()
    # Drop decimal part like "165.000,00" or "165,000.00"
    raw = re.sub(r"[.,]\d{2}$", "", raw) if re.search(r"[.,]\d{3}[.,]\d{2}$", raw) else raw
    raw = raw.replace(".", "").replace(",", "")
    try:
        v = int(raw)
        return v if v > 100 else None
    except ValueError:
        return None


_NUM = r"(\d{1,3}(?:[.,]\d{3})+|\d{4,8})(?![\d.,]*\d)"
_PRICE_PATTERNS = [
    r"(?:€|EUR)\s?" + _NUM,     # EUR 310.000
    _NUM + r"\s?(?:€|EUR)",     # 310.000 EUR
]
_SQM_PATTERNS = [
    r"(\d+(?:[.,]\d+)?)\s*(?:m²|m2|τ\.?μ\.?|sq\.?\s?m|sqm)",
    r"(?:εμβαδόν|size|area)\D{0,10}(\d+(?:[.,]\d+)?)",
]


def extract_price(text):
    """Most plausible price in a block of text (largest EUR amount)."""
    candidates = []
    for pat in _PRICE_PATTERNS:
        for m in re.finditer(pat, text or "", re.IGNORECASE):
            v = parse_number(m.group(1))
            if v and 5000 <= v <= 20000000:
                candidates.append(v)
    return max(candidates) if candidates else None


def extract_sqm(text):
    """First plausible size in m2 in a block of text."""
    for pat in _SQM_PATTERNS:
        for m in re.finditer(pat, text or "", re.IGNORECASE):
            try:
                v = float(m.group(1).replace(",", "."))
            except ValueError:
                continue
            if 10 <= v <= 5000:
                return v
    return None


# ── Floor / elevator / year parsing ──────────────────────────────────────────
# Floors are numbers: basement -1, semi-basement -0.5, ground 0,
# upper ground / mezzanine 0.5, 1st floor 1, 2nd floor 2 ...
_ORD = r"(?:st|nd|rd|th)"
_FLOOR_WORDS_EN = [
    ("semi-basement", -0.5), ("semi basement", -0.5), ("lower ground", -0.5),
    ("basement", -1), ("upper ground", 0.5), ("raised ground", 0.5),
    ("elevated ground", 0.5), ("mezzanine", 0.5), ("ground floor", 0),
    ("ground-floor", 0),
]
_FLOOR_WORDS_EL = [   # already normalized (no accents, σ for ς)
    ("ημιυπογει", -0.5), ("υπογει", -1), ("υπερυψωμεν", 0.5),
    ("ημιωροφ", 0.5), ("ισογει", 0),
]
_CARD_FLOOR_TOKENS = {"b": -1, "lg": -0.5, "g": 0, "ug": 0.5}


_LABEL_WORDS = {"semi-basement": -0.5, "basement": -1, "lower ground": -0.5,
                "upper ground": 0.5, "ground": 0}


def parse_floor(text, card=False):
    """Return the floor as a number, or None if the text does not say.
    Numbers outrank words: "2nd floor ... storage in the basement" is floor 2."""
    if not text:
        return None
    if card:
        # Spitogatos cards show the floor as its own short line: "5th", "1 st", "G", "UG"
        for line in str(text).splitlines():
            t = line.strip().strip("-•· ").strip().lower()
            m = re.fullmatch(r"(\d{1,2})\s?" + _ORD, t)
            if m:
                return float(m.group(1))
            if t in _CARD_FLOOR_TOKENS:
                return float(_CARD_FLOOR_TOKENS[t])
    low = normalize(text)
    numeric = [
        r"\bfloor\s*:?\s*\n?\s*(\d{1,2})\s?" + _ORD + r"\b",      # "Floor: 3rd", "Floor\n2nd"
        r"οροφοσ\s*:?\s*\n?\s*(\d{1,2})",                          # "Όροφος: 2"
        r"\b(\d{1,2})\s?" + _ORD + r"[\s-]+floor\b",              # "on the 5 th floor"
        r"(?<![\d.,])(\d{1,2})\s?(?:οσ|ου|ο)\s+οροφ",              # "2ου ορόφου", "1ος όροφος"
        r"(?<![\d.,/])(\d{1,2})οσ\b",                              # Landea card token "1ος"
    ]
    for pat in numeric:
        m = re.search(pat, low)
        if m:
            return float(m.group(1))
    m = re.search(r"\bfloor\s*:?\s*\n?\s*(semi-basement|basement|lower ground|upper ground|ground)", low)
    if m:
        return float(_LABEL_WORDS[m.group(1)])
    for word, val in _FLOOR_WORDS_EN + _FLOOR_WORDS_EL:
        if word in low:
            return float(val)
    return None


_ELEVATOR_NEG = [
    r"\b(?:no|without)\s+(?:an?\s+)?(?:elevator|lift)\b",
    r"\belevator\s*:?\s*no\b",
    r"χωρισ\s+(?:ανελκυστηρ|ασανσερ)",
    r"ανευ\s+ανελκυστηρ",
    r"δεν\s+(?:διαθετει|εχει|υπαρχει)\s+(?:ανελκυστηρ|ασανσερ)",
]
_ELEVATOR_POS = [r"\belevator\b", r"\blift\b", r"ανελκυστηρ", r"ασανσερ"]


def parse_elevator(text):
    """True / False if the text says so, None if it does not mention it."""
    low = normalize(text)
    if any(re.search(p, low) for p in _ELEVATOR_NEG):
        return False
    if any(re.search(p, low) for p in _ELEVATOR_POS):
        return True
    return None


def parse_year(text):
    low = normalize(text)
    m = re.search(r"(?:construction year|year of construction|year built|built in"
                  r"|ετοσ κατασκευησ|κατασκευησ)\s*:?\s*\n?\s*(19\d{2}|20[0-3]\d)", low)
    return int(m.group(1)) if m else None


def cut_similar_section(text):
    """Detail pages list other properties at the bottom; ignore that part."""
    low = text or ""
    cut = len(low)
    for marker in ["Similar properties", "Similar listings", "You may also like",
                   "Παρόμοια", "Σχετικά ακίνητα", "Δείτε επίσης"]:
        i = low.find(marker)
        if i > 300:
            cut = min(cut, i)
    return low[:cut]


AUCTION_KEYWORDS = [
    "pleistiriasm", "pleistairiasm", "auction", "πλειστηριασμ", "πλειστηριαζ",
    "εκπλειστηριασ", "eauction",
]


def mentions_auction(text):
    low = normalize(text)
    return any(k in low for k in AUCTION_KEYWORDS)


def in_area(text, area, require_attica=False):
    """Does the location text name this area? Unknown area keys can't be checked."""
    if area not in AREAS:
        return True
    low = normalize(text)
    names = [normalize(n) for n in area_info(area)["names"]]
    if any(n in low for n in names):
        return True if not require_attica else ("αττικ" in low or "attik" in low or "athens" in low)
    return False


# ── Data class ────────────────────────────────────────────────────────────────
@dataclass
class Listing:
    id: str
    source: str
    title: str
    url: str
    price: Optional[int]
    sqm: Optional[float]
    floor: Optional[float]
    area: str
    price_per_sqm: Optional[float]
    is_auction: bool
    description: str
    scraped_at: str
    profile_id: str = ""
    deal_score: int = 0
    discount_vs_market: float = 0.0       # (pps - market) / market, negative = cheaper
    estimated_renovation: int = 0
    estimated_flip_roi: float = 0.0
    estimated_rent_yield: float = 0.0
    total_cost: int = 0
    arv: int = 0
    benchmark_sqm: int = 0
    year_built: Optional[int] = None
    elevator: Optional[bool] = None
    address: str = ""
    auction_date: str = ""
    auction_url: str = ""                 # exact eauction.gr page
    auction_published_in: str = ""        # "eauction" or "ΔΔΔ"
    details_url: str = ""                 # Landea page for auctions
    warnings: list = field(default_factory=list)
    status: str = ""                      # sent / rejected reason

    @property
    def discount_pct(self):
        return -self.discount_vs_market * 100

    def compute_analysis(self, benchmarks, renovation_cost_per_sqm=800):
        if not self.price or not self.sqm:
            return
        bench = benchmarks.get(self.area) or benchmarks.get("default") or {"price_sqm": 2200, "rent_sqm": 10}
        market_sqm = bench["price_sqm"]
        self.benchmark_sqm = int(market_sqm)
        self.price_per_sqm = self.price / self.sqm
        self.discount_vs_market = (self.price_per_sqm - market_sqm) / market_sqm
        renov_cost = self.sqm * renovation_cost_per_sqm
        tx_cost = self.price * 0.09
        total_cost = self.price + tx_cost + renov_cost
        arv = self.sqm * market_sqm
        self.estimated_renovation = int(renov_cost)
        self.total_cost = int(total_cost)
        self.arv = int(arv)
        self.estimated_flip_roi = (arv - total_cost) / total_cost if total_cost > 0 else 0
        annual_rent = self.sqm * bench.get("rent_sqm", 10) * 12
        self.estimated_rent_yield = annual_rent / total_cost if total_cost > 0 else 0
        # 0-7 score from the discount, kept for the dashboard
        d = self.discount_pct
        self.deal_score = 7 if d >= 45 else 6 if d >= 40 else 5 if d >= 35 else \
            4 if d >= 30 else 3 if d >= 20 else 2 if d >= 10 else 1 if d > 0 else 0


def make_id(url, profile_id):
    return hashlib.md5((url + profile_id).encode()).hexdigest()[:12]


# ── Anti-blocking fetchers ────────────────────────────────────────────────────
# Level 1: Playwright (real browser on the Mac)
# Level 2: Jina Reader (free, renders JS, different IP)
# Level 3: ScrapingBee (residential proxies; search pages only, it costs credits)
SCRAPINGBEE_API_KEY = os.environ.get("SCRAPINGBEE_API_KEY", "")

_BLOCK_MARKERS = [
    "pardon our interruption", "just a moment", "checking your browser",
    "access denied", "captcha", "unusual traffic", "are you a robot",
]


def looks_blocked(text):
    if not text or len(text) < 400:
        return True
    low = text[:4000].lower()
    return any(m in low for m in _BLOCK_MARKERS)


def fetch_via_jina(url, timeout=45):
    try:
        r = requests.get(
            "https://r.jina.ai/" + url,
            headers={"Accept": "text/plain", "X-Return-Format": "markdown"},
            timeout=timeout,
        )
        if r.status_code == 200 and not looks_blocked(r.text):
            log.info("  [jina] ok, %d chars", len(r.text))
            return r.text
        log.info("  [jina] failed (status=%s)", r.status_code)
    except Exception as e:
        log.info("  [jina] error: %s", str(e)[:80])
    return None


def fetch_via_scrapingbee(url, timeout=70):
    if not SCRAPINGBEE_API_KEY:
        return None
    try:
        r = requests.get(
            "https://app.scrapingbee.com/api/v1/",
            params={"api_key": SCRAPINGBEE_API_KEY, "url": url, "render_js": "true",
                    "premium_proxy": "true", "country_code": "gr"},
            timeout=timeout,
        )
        if r.status_code == 200 and not looks_blocked(r.text):
            log.info("  [scrapingbee] ok, %d chars", len(r.text))
            return r.text
        log.info("  [scrapingbee] failed (status=%s)", r.status_code)
    except Exception as e:
        log.info("  [scrapingbee] error: %s", str(e)[:80])
    return None


def strip_html(html):
    # Keep link targets visible so URLs survive the conversion
    text = re.sub(r"<script[\s\S]*?</script>", " ", html, flags=re.I)
    text = re.sub(r"<style[\s\S]*?</style>", " ", text, flags=re.I)
    text = re.sub(r"<a\s[^>]*href=\"([^\"]+)\"[^>]*>", r" \1 ", text, flags=re.I)
    text = re.sub(r"<(?:br|/p|/div|/li|/h\d)[^>]*>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    for a, b in [("&nbsp;", " "), ("&amp;", "&"), ("&euro;", "€"),
                 ("&quot;", '"'), ("&#39;", "'")]:
        text = text.replace(a, b)
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n", text).strip()


def polite_pause(a=1.5, b=3.5):
    time.sleep(random.uniform(a, b))


# Cards are collected in the browser as {href, text}. The container is the
# nearest ancestor that also contains the price text, so each card's own
# price, size and floor stay together.
_CARDS_JS = """
(args) => {
  const [linkSel, mustContain] = args;
  const seen = new Set(); const out = [];
  document.querySelectorAll(linkSel).forEach(a => {
    const href = a.href;
    if (!href || seen.has(href)) return;
    seen.add(href);
    let el = a, text = '';
    for (let i = 0; i < 8 && el; i++) {
      const t = el.innerText || '';
      if (!mustContain || t.includes(mustContain)) { text = t; break; }
      el = el.parentElement;
    }
    if (!text) {
      const c = a.closest('article') || a.closest('li') || a.parentElement;
      text = c ? (c.innerText || '') : (a.innerText || '');
    }
    out.push({ href, text });
  });
  return out;
}
"""


def browser_cards(page, url, link_selector, must_contain=""):
    """Open a search page in the browser and return [(href, card_text)]."""
    try:
        page.goto(url, timeout=30000, wait_until="domcontentloaded")
        try:
            page.wait_for_selector(link_selector, timeout=12000)
        except Exception:
            pass
        time.sleep(2)
        items = page.evaluate(_CARDS_JS, [link_selector, must_contain])
        return [(i["href"], i["text"]) for i in items if i.get("text")]
    except Exception as e:
        log.warning("  browser: %s", str(e)[:120])
        return []


def text_cards(content, link_regex, base=""):
    """Cards from Jina markdown / ScrapingBee HTML: each link + text around it."""
    if not content:
        return []
    if content.lstrip().startswith("<") or "</html>" in content[:5000].lower():
        content = strip_html(content)
    matches = [(m.start(), m.end(), urljoin(base, m.group(0).strip("()<>\"' ")))
               for m in re.finditer(link_regex, content)]
    out, seen = [], set()
    for idx, (start, end, href) in enumerate(matches):
        if href in seen:
            continue
        seen.add(href)
        # A card runs from its first link up to the first link of another
        # property (image + title links of the same card share the href)
        stop = next((s for s, _, h in matches[idx + 1:] if h != href), len(content))
        out.append((href, content[max(0, start - 40):min(stop, end + 1500)]))
    return out


def fetch_cards(page, url, link_selector, link_regex, must_contain="", base=""):
    cards = browser_cards(page, url, link_selector, must_contain)
    if cards:
        return cards, "browser"
    log.info("  0 cards via browser, trying fallback services...")
    for fetcher in (fetch_via_jina, fetch_via_scrapingbee):
        content = fetcher(url)
        cards = text_cards(content, link_regex, base)
        if cards:
            return cards, fetcher.__name__
    return [], "none"


def fetch_detail(page, url):
    """Full text of a detail page plus all link targets, or None if blocked."""
    try:
        page.goto(url, timeout=30000, wait_until="domcontentloaded")
        time.sleep(2.5)
        text = page.evaluate("() => document.body ? document.body.innerText : ''") or ""
        links = page.evaluate("() => Array.from(document.querySelectorAll('a[href]')).map(a => a.href)") or []
        if not looks_blocked(text):
            return text + "\n" + "\n".join(links)
        log.info("  detail blocked in browser: %s", url[:80])
    except Exception as e:
        log.info("  detail browser error: %s", str(e)[:80])
    content = fetch_via_jina(url)
    if content:
        return strip_html(content) if content.lstrip().startswith("<") else content
    return None


# ── Spitogatos ────────────────────────────────────────────────────────────────
SPITOGATOS_HOME_TYPES = ("apartment", "studio", "maisonette", "loft", "penthouse")
SPITOGATOS_LINK_RE = r"https://www\.spitogatos\.gr/[a-z/]*property/\d+"


def spitogatos_search_url(area, filters, building=False):
    kind = "for_sale-buildings" if building else "for_sale-homes"
    return (f"{SPITOGATOS_BASE}/en/{kind}/{area_info(area)['spitogatos']}"
            f"?price[]={filters['min_price']}%2C{filters['max_price']}"
            f"&areas[]={filters['min_sqm']}%2C{filters['max_sqm']}")


def spitogatos_card_price(text):
    """Standalone price lines on a card. A reduced ad shows new + old price;
    the current one is the lower."""
    prices = []
    for line in str(text).splitlines():
        t = line.strip()
        if re.fullmatch(r"€\s?[\d.,]+|[\d.,]+\s?€", t):
            v = parse_number(t)
            if v and 5000 <= v <= 20000000:
                prices.append(v)
    return min(prices) if prices else extract_price(text)


_SPITO_TITLE_RE = re.compile(r"^[\s#*\[]*([A-Za-z][A-Za-z ]{2,30}),\s*(\d+(?:[.,]\d+)?)\s*m²", re.M)
_SPITO_LOC_RE = re.compile(r"^[\s#*]*([^()\n\[\]]{2,60}\([^()\n]{2,60}\))\s*$", re.M)


def parse_spitogatos_card(href, text, area, profile_id):
    text = str(text)
    t = _SPITO_TITLE_RE.search(text)          # "Apartment, 51m²"
    title = f"{t.group(1)}, {t.group(2)}m²" if t else ""
    sqm = float(t.group(2).replace(",", ".")) if t else extract_sqm(text)
    loc_m = _SPITO_LOC_RE.search(text, t.end() if t else 0)   # "Center (Nea Smyrni)"
    return Listing(
        id=make_id(href, profile_id), source="spitogatos", title=title or "Apartment",
        url=href, price=spitogatos_card_price(text), sqm=sqm,
        floor=parse_floor(text, card=True), area=area, price_per_sqm=None,
        is_auction=mentions_auction(text), description=text[:400],
        scraped_at=datetime.utcnow().isoformat(), profile_id=profile_id,
        address=loc_m.group(1).strip() if loc_m else "",
    )


def scrape_spitogatos(page, area, filters, profile_id, building=False):
    """Returns (listings, slug_suspect). slug_suspect means cards came back but
    none of them is in the area - the site slug for the area is probably wrong."""
    url = spitogatos_search_url(area, filters, building)
    log.info("Spitogatos: %s", url)
    cards, via = fetch_cards(page, url, 'a[href*="/property/"]', SPITOGATOS_LINK_RE, "€")
    listings, wrong_area, wrong_type = [], 0, 0
    for href, text in cards[:40]:
        if "/property/" not in href:
            continue
        l = parse_spitogatos_card(href, text, area, profile_id)
        kind = l.title.split(",")[0].strip().lower()
        if not building and kind and kind != "apartment" and l.title != "Apartment" \
                and not kind.startswith(SPITOGATOS_HOME_TYPES):
            wrong_type += 1
            continue
        # Reject cards that clearly sit in another area (wrong slug / promoted ads)
        if l.address and not in_area(l.address, area):
            wrong_area += 1
            continue
        listings.append(l)
    log.info("Spitogatos %s: %d cards via %s, %d kept (%d other area, %d other type)",
             area, len(cards), via, len(listings), wrong_area, wrong_type)
    return listings, (not listings and wrong_area > 0)


def enrich_spitogatos(l, detail):
    body = cut_similar_section(detail)
    if l.floor is None:            # the card's floor token is the most reliable
        l.floor = parse_floor(body)
    l.elevator = parse_elevator(body)
    l.year_built = parse_year(body) or l.year_built


# ── Landea (auctions) ─────────────────────────────────────────────────────────
LANDEA_LINK_RE = r"https?://www\.landea\.gr/details/[A-Za-z0-9_\-]+"
EAUCTION_LINK_RE = r"https?://(?:www\.)?eauction\.gr/Auction/Details/[A-Za-z0-9_\-]+"


def landea_area_url(area, page_no=1):
    url = f"{LANDEA_BASE}/dir/katoikies/diamerisma/{area_info(area)['landea']}"
    return url if page_no == 1 else f"{url}?page={page_no}"


def parse_auction_date(text):
    m = re.search(r"Διεξαγωγής\s*:?\s*(\d{1,2}[/-]\d{1,2}[/-]\d{4})", text or "")
    return m.group(1).replace("-", "/") if m else ""


def auction_date_passed(d):
    try:
        dd, mm, yy = [int(x) for x in d.split("/")]
        return date(yy, mm, dd) < date.today()
    except Exception:
        return False


def parse_landea_card(href, text, area, profile_id):
    m = re.search(r"Πρώτη\s+Προσφορά\s*:?\s*([\d.,]+)\s*€", text)
    price = parse_number(m.group(1)) if m else extract_price(text)
    m2 = re.search(r"(\d+(?:[.,]\d+)?)\s*m²", text)
    sqm = float(m2.group(1).replace(",", ".")) if m2 else extract_sqm(text)
    yr = re.search(r"m²\s+((?:19|20)\d{2})\b", text)
    title = re.search(r"Διαμέρισμα[^\n]{0,20}τ\.μ\.", text)
    a = re.search(r"([^\n]{3,90}?,\s*Νομός\s+[^\s,\n]+)", text)
    addr = a.group(1).replace("Δεν υπάρχουν ακριβείς συντεταγμένες", "").strip(" #*") if a else ""
    published = "eauction" if "eauction" in text.lower() else ("ΔΔΔ" if "ΔΔΔ" in text else "")
    return Listing(
        id=make_id(href, profile_id), source="landea",
        title=(title.group(0) if title else "Διαμέρισμα σε πλειστηριασμό"),
        url=href, price=price, sqm=sqm, floor=parse_floor(text), area=area,
        price_per_sqm=None, is_auction=True, description=str(text)[:400],
        scraped_at=datetime.utcnow().isoformat(), profile_id=profile_id,
        year_built=int(yr.group(1)) if yr else None, address=addr,
        auction_date=parse_auction_date(text), auction_published_in=published,
        details_url=href,
    )


def scrape_landea(page, area, profile_id):
    listings, seen = [], set()
    for page_no in range(1, LANDEA_MAX_PAGES + 1):
        url = landea_area_url(area, page_no)
        log.info("Landea: %s", url)
        cards, via = fetch_cards(page, url, 'a[href*="/details/"]', LANDEA_LINK_RE,
                                 "Προσφορά", base=LANDEA_BASE)
        new = 0
        for href, text in cards:
            if "/details/" not in href or href in seen:
                continue
            seen.add(href)
            new += 1
            l = parse_landea_card(href, text, area, profile_id)
            if not in_area(text, area, require_attica=True):
                continue
            if l.auction_date and auction_date_passed(l.auction_date):
                continue
            listings.append(l)
        log.info("Landea %s p%d: %d cards via %s", area, page_no, new, via)
        if new < 15:      # last page
            break
        polite_pause()
    log.info("Landea %s: %d upcoming auctions", area, len(listings))
    return listings


def enrich_landea(l, detail):
    m = re.search(EAUCTION_LINK_RE, detail)
    if m:
        l.auction_url = m.group(0)
        l.auction_published_in = "eauction"
    body = cut_similar_section(detail)
    m = re.search(r"Πρώτη\s+Προσφορά\s*:?\s*([\d.,]+)\s*€", body)
    if m and parse_number(m.group(1)):
        l.price = parse_number(m.group(1))
    l.auction_date = parse_auction_date(body) or l.auction_date
    if l.floor is None:
        l.floor = parse_floor(body)
    l.elevator = parse_elevator(body)
    l.year_built = parse_year(body) or l.year_built
    if not l.address:
        a = re.search(r"([^\n]{3,90}?,\s*Νομός\s+[^\s,\n]+)", body)
        l.address = a.group(1).replace("Δεν υπάρχουν ακριβείς συντεταγμένες", "").strip(" #*") if a else ""


def match_auction(page, l, auctions):
    """Link a Spitogatos ad that mentions an auction to its Landea/eauction entry."""
    best = None
    for a in auctions:
        if a.area != l.area or not a.sqm or not l.sqm or not a.price or not l.price:
            continue
        if abs(a.sqm - l.sqm) <= 3 and abs(a.price - l.price) <= 0.15 * a.price:
            if best is None or abs(a.price - l.price) < abs(best.price - l.price):
                best = a
    if not best:
        return None
    if not best.auction_url:
        detail = fetch_detail(page, best.details_url)
        if detail:
            enrich_landea(best, detail)
    l.auction_url = best.auction_url
    l.auction_date = best.auction_date
    l.details_url = best.details_url
    l.auction_published_in = best.auction_published_in
    return best


# ── Seen listings ─────────────────────────────────────────────────────────────
def load_seen():
    if os.path.exists(SEEN_FILE):
        with open(SEEN_FILE) as f:
            data = json.load(f)
        if isinstance(data, list):
            return {lid: {"price": 0, "url": "", "last_seen": ""} for lid in data}
        return data
    return {}


def save_seen(seen):
    with open(SEEN_FILE, "w") as f:
        json.dump(seen, f, indent=2, ensure_ascii=False)


def seen_state(l, seen):
    """'new', 'price_changed', 'check_link', 'same' or 'rejected_same'."""
    e = seen.get(l.id)
    if e is None:
        return "new"
    if l.price and e.get("price") and l.price != e.get("price"):
        return "price_changed"
    if e.get("rejected"):
        return "rejected_same"
    if l.source == "landea" and not e.get("auction_url"):
        return "check_link"      # sent earlier without an eauction.gr link yet
    return "same"


def mark_seen(l, seen, rejected=""):
    entry = {"price": l.price, "url": l.url, "last_seen": datetime.utcnow().isoformat()}
    if rejected:
        entry["rejected"] = rejected
    if l.auction_url:
        entry["auction_url"] = l.auction_url
    seen[l.id] = entry


# ── Telegram ──────────────────────────────────────────────────────────────────
def send_telegram(message):
    if DRY_RUN or not TELEGRAM_BOT_TOKEN:
        print("\n----- TELEGRAM -----\n" + message + "\n--------------------")
        return
    url = "https://api.telegram.org/bot{}/sendMessage".format(TELEGRAM_BOT_TOKEN)
    try:
        r = requests.post(url, json={"chat_id": TELEGRAM_CHAT_ID, "text": message,
                                     "disable_web_page_preview": False}, timeout=15)
        r.raise_for_status()
    except Exception as e:
        log.error("Telegram: %s", e)


def fmt_floor(f):
    if f is None:
        return "קומה לא ידועה"
    names = {-1: "מרתף", -0.5: "חצי מרתף", 0: "קרקע", 0.5: "קרקע מוגבהת"}
    return names.get(f, f"קומה {int(f)}")


def fmt_elevator(l, need_from):
    if l.floor is None or l.floor <= need_from:
        return "" if l.elevator is None else (" · מעלית ✅" if l.elevator else " · בלי מעלית")
    if l.elevator:
        return " · מעלית ✅"
    return " · מעלית: לא צוין ⚠️"


def format_message(l, profile, state="new"):
    need_from = profile.get("filters", {}).get("elevator_required_above_floor", 1)
    area_he = area_info(l.area)["he"]
    d = l.discount_pct
    fire = "🔥" if d >= 40 else "✨" if d >= 30 else "📌"
    if state == "price_changed":
        header = "🔄 שינוי מחיר"
    elif state == "link_found":
        header = "🔗 נמצא קישור למכרז"
    else:
        header = "⚖️ מכרז (πλειστηριασμός)" if l.is_auction else f"{fire} נכס חדש"
    src = {"spitogatos": "Spitogatos", "landea": "מכרז · Landea"}.get(l.source, l.source)

    size = f"{l.sqm:.0f}" if l.sqm == int(l.sqm) else f"{l.sqm:.1f}"
    lines = [
        header,
        f"📍 {area_he} · {src}",
    ]
    if l.address:
        lines.append(l.address[:90])
    year = f" · בנייה {l.year_built}" if l.year_built else ""
    lines.append(f"🏠 {size} מ\"ר · {fmt_floor(l.floor)}{fmt_elevator(l, need_from)}{year}")
    price_label = "הצעה ראשונה" if l.is_auction else "מחיר"
    lines.append(f"💰 {price_label} €{l.price:,} · €{l.price_per_sqm:,.0f} למ\"ר")
    if d > 0:
        lines.append(f"📉 {d:.0f}% מתחת לממוצע האזור (€{l.benchmark_sqm:,} למ\"ר)")
    else:
        lines.append(f"📈 {-d:.0f}% מעל ממוצע האזור (€{l.benchmark_sqm:,} למ\"ר)")
    if l.is_auction:
        if l.auction_date:
            lines.append(f"🗓 מועד המכרז: {l.auction_date}")
        if l.auction_url:
            lines.append(f"🔗 המכרז ב-eauction.gr:\n{l.auction_url}")
        elif l.auction_published_in == "ΔΔΔ":
            lines.append("🔗 עדיין לא עלה ל-eauction.gr (פורסם בעיתון הרשמי ΔΔΔ). אשלח קישור כשיעלה.")
        else:
            lines.append(f"🔗 לא נמצא קישור מדויק, חיפוש ב-eauction.gr: {EAUCTION_HOME}")
    for w in l.warnings:
        lines.append(f"⚠️ {w}")
    lines.append("")
    if l.source == "landea":
        lines.append(f"פרטים: {l.details_url}")
    else:
        lines.append(l.url)
        if l.is_auction and l.details_url:
            lines.append(f"פרטי המכרז: {l.details_url}")
    return "\n".join(lines)


REJECT_LABELS = {
    "low_floor": "קומה נמוכה מ-1",
    "no_elevator": "בלי מעלית",
    "floor_unknown": "קומה לא ידועה",
    "not_cheap": "מחיר למ\"ר לא נמוך מספיק",
    "out_of_range": "מחוץ לטווח מחיר/גודל",
    "no_data": "בלי מחיר או גודל",
    "rental": "שכירות",
    "unverified": "לא הצלחתי לבדוק (ננסה שוב)",
}


def format_summary(run_summary):
    try:
        from zoneinfo import ZoneInfo
        now = datetime.now(ZoneInfo("Asia/Jerusalem")).strftime("%d/%m/%Y %H:%M")
    except Exception:
        now = datetime.utcnow().strftime("%d/%m/%Y %H:%M") + " UTC"
    lines = ["📋 סיכום סריקה", f"🕐 {now}", ""]
    for r in run_summary:
        if "error" in r:
            lines.append(f"❌ {r['profile_name']}: {r['error'][:80]}")
            continue
        lines.append(f"✅ {r['profile_name']}")
        lines.append(f"• נסרקו: {r['fetched_regular']} מודעות, {r['fetched_auctions']} מכרזים")
        lines.append(f"• נשלחו: {r['new_alerts']} נכסים, {r['auctions']} מכרזים"
                     + (f", {r['price_changes']} שינויי מחיר" if r.get("price_changes") else ""))
        rej = r.get("rejected", {})
        if rej:
            parts = [f"{v} {REJECT_LABELS.get(k, k)}" for k, v in sorted(rej.items(), key=lambda x: -x[1])]
            lines.append("• נפסלו: " + " · ".join(parts))
        if r.get("suspect_areas"):
            lines.append("⚠️ Spitogatos החזיר מודעות מאזור אחר עבור: " + ", ".join(r["suspect_areas"])
                         + " (כנראה שם האזור בכתובת שגוי)")
    return "\n".join(lines)


# ── Rental guard ──────────────────────────────────────────────────────────────
_RENT_URL_MARKERS = ["to-rent", "for-rent", "/rent", "rent/", "enoikiasi", "-rent-", "rental"]
_RENT_TEXT_MARKERS = ["per month", "/month", "monthly rent", "for rent", "to rent",
                      "ανά μήνα", "μηνιαία", "ενοικίαση", "ενοικιάζεται"]
MIN_PLAUSIBLE_PRICE_PER_SQM = 300
MIN_PLAUSIBLE_SALE_PRICE = 15000


def is_rental(url, text):
    low_url = (url or "").lower()
    if any(m in low_url for m in _RENT_URL_MARKERS):
        return True
    low = (text or "").lower()
    return any(m in low for m in _RENT_TEXT_MARKERS)


# ── Profile runner ────────────────────────────────────────────────────────────
def check_floor_rules(l, filters, detail_ok):
    """Return (ok, reject_reason, retry_later)."""
    min_floor = filters.get("min_floor", -10)
    need_from = filters.get("elevator_required_above_floor")
    if l.floor is None:
        if filters.get("min_floor") is None:
            return True, "", False
        return (False, "floor_unknown", False) if detail_ok else (False, "unverified", True)
    if l.floor < min_floor:
        return False, "low_floor", False
    if need_from is not None and l.floor > need_from:
        if l.elevator is True:
            return True, "", False
        if l.elevator is False:
            return False, "no_elevator", False
        # Not mentioned
        if l.is_auction:
            l.warnings.append("המעלית לא מוזכרת במסמכי המכרז, צריך לבדוק")
            return True, "", False
        if not detail_ok:
            return False, "unverified", True
        return False, "no_elevator", False
    return True, "", False


def run_profile(profile, benchmarks, seen, results, page):
    name = profile["name"]; pid = profile["id"]
    filters = profile.get("filters") or {}
    required = ["areas", "min_price", "max_price", "min_sqm", "max_sqm"]
    missing = [k for k in required if k not in filters]
    if missing:
        raise ValueError("profile is missing filters: " + ", ".join(missing))
    renov = profile.get("renovation_cost_per_sqm", 800)
    building = profile.get("property_type") == "building"
    min_disc = filters.get("min_discount_pct", 0)
    auction_min_disc = filters.get("auction_min_discount_pct", 0)
    include_auctions = filters.get("include_auctions", True) and not building
    log.info("=" * 50)
    log.info("Profile: %s", name)

    regular, auctions, suspect_areas = [], [], []
    for area in filters["areas"]:
        found, slug_suspect = scrape_spitogatos(page, area, filters, pid, building)
        if slug_suspect:
            suspect_areas.append(area_info(area)["he"])
        regular.extend(found)
        polite_pause()
        if include_auctions:
            auctions.extend(scrape_landea(page, area, pid))
            polite_pause()

    rejected = {}
    def reject(l, reason, remember=True):
        rejected[reason] = rejected.get(reason, 0) + 1
        l.status = reason
        if remember:
            mark_seen(l, seen, rejected=reason)

    # Stage 1: cheap checks on the search-card data
    candidates, shortlist = [], []
    for l in regular + auctions:
        if l.source == "spitogatos" and is_rental(l.url, l.description):
            reject(l, "rental", remember=False); continue
        if not l.price or not l.sqm:
            reject(l, "no_data", remember=False); continue
        l.compute_analysis(benchmarks, renov)
        if l.price_per_sqm < MIN_PLAUSIBLE_PRICE_PER_SQM or l.price < MIN_PLAUSIBLE_SALE_PRICE:
            reject(l, "no_data", remember=False); continue
        if not (filters["min_price"] <= l.price <= filters["max_price"]) or \
           not (filters["min_sqm"] <= l.sqm <= filters["max_sqm"]):
            reject(l, "out_of_range", remember=False); continue
        if l.discount_pct < (auction_min_disc if l.is_auction else min_disc):
            reject(l, "not_cheap", remember=False); continue
        if not building and l.floor is not None and l.floor < filters.get("min_floor", -10):
            reject(l, "low_floor", remember=False); continue
        shortlist.append(l)
        state = seen_state(l, seen)
        if state in ("same", "rejected_same"):
            l.status = "seen"
            continue
        candidates.append((l, state))

    # Best deals first, so the detail-page budget goes to them
    candidates.sort(key=lambda x: x[0].discount_pct, reverse=True)
    log.info("Spitogatos %d, auctions %d, shortlist %d, to check now %d",
             len(regular), len(auctions), len(shortlist), len(candidates))

    new_count = price_change_count = auction_count = 0
    details_fetched = 0
    for l, state in candidates:
        if l.status == "merged":       # already sent inside a Spitogatos auction ad
            continue
        detail_ok = False
        if details_fetched < MAX_DETAIL_FETCHES:
            detail = fetch_detail(page, l.details_url or l.url)
            details_fetched += 1
            polite_pause(1, 2.5)
            if detail:
                detail_ok = True
                if l.source == "landea":
                    enrich_landea(l, detail)
                else:
                    enrich_spitogatos(l, detail)
                l.compute_analysis(benchmarks, renov)

        if state == "check_link":
            # Already sent without an eauction.gr link - only report the link
            if l.auction_url:
                send_telegram(format_message(l, profile, "link_found"))
                mark_seen(l, seen)
                l.status = "sent"
            continue

        # The detail page can correct the card's price
        if not (filters["min_price"] <= l.price <= filters["max_price"]):
            reject(l, "out_of_range"); continue
        if l.discount_pct < (auction_min_disc if l.is_auction else min_disc):
            reject(l, "not_cheap"); continue
        if l.is_auction and l.auction_date and auction_date_passed(l.auction_date):
            continue
        if not building:
            ok, reason, retry = check_floor_rules(l, filters, detail_ok)
            if not ok:
                reject(l, reason, remember=not retry); continue
        if l.source == "spitogatos" and l.is_auction:
            best = match_auction(page, l, auctions)
            if best is None:
                l.warnings.append("המודעה מזכירה מכרז אבל לא מצאתי אותו ב-eauction.gr")
            elif best.status == "sent" or seen_state(best, seen) in ("same", "check_link"):
                # Same property as an auction already reported - don't send twice
                mark_seen(l, seen)
                l.status = "duplicate"
                continue
            else:
                mark_seen(best, seen)
                best.status = "merged"
        send_telegram(format_message(l, profile, state))
        mark_seen(l, seen)
        l.status = "sent"
        if state == "price_changed":
            price_change_count += 1
        elif l.is_auction:
            auction_count += 1
        else:
            new_count += 1
        time.sleep(0.5)

    results["listings"].extend(asdict(l) for l in shortlist)
    return {"profile_id": pid, "profile_name": name,
            "fetched": len(regular) + len(auctions),
            "fetched_regular": len(regular), "fetched_auctions": len(auctions),
            "new_alerts": new_count, "price_changes": price_change_count,
            "auctions": auction_count, "rejected": rejected,
            "suspect_areas": suspect_areas,
            "timestamp": datetime.utcnow().isoformat()}


# ── File helpers ──────────────────────────────────────────────────────────────
def load_profiles():
    if not os.path.exists(PROFILES_FILE):
        log.error("profiles.json not found"); sys.exit(1)
    with open(PROFILES_FILE) as f:
        return json.load(f)


def save_profiles(data):
    with open(PROFILES_FILE, "w") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def load_results():
    if os.path.exists(RESULTS_FILE):
        with open(RESULTS_FILE) as f:
            return json.load(f)
    return {"listings": [], "runs": []}


def save_results(data):
    data["listings"] = data["listings"][-500:]
    data["runs"] = data["runs"][-50:]
    with open(RESULTS_FILE, "w") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def new_browser_page(p):
    browser = p.chromium.launch(headless=True, args=[
        "--disable-blink-features=AutomationControlled",
        "--no-sandbox", "--disable-dev-shm-usage", "--disable-infobars",
        "--window-size=1440,900", "--lang=el-GR",
    ])
    context = browser.new_context(
        user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        locale="el-GR", timezone_id="Europe/Athens",
        viewport={"width": 1440, "height": 900}, device_scale_factor=2,
        extra_http_headers={
            "Accept-Language": "el-GR,el;q=0.9,en-US;q=0.8,en;q=0.7",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Upgrade-Insecure-Requests": "1",
        },
    )
    context.add_init_script("""
        Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
        Object.defineProperty(navigator, 'languages', {get: () => ['el-GR','el','en-US']});
        Object.defineProperty(navigator, 'plugins', {get: () => [1,2,3,4,5]});
        window.chrome = { runtime: {} };
    """)
    return browser, context.new_page()


# ── Main ──────────────────────────────────────────────────────────────────────
def main():
    log.info("=== Property Scout v5.0 ===")
    from playwright.sync_api import sync_playwright

    profile_filter = os.environ.get("PROFILE_ID", "").strip()
    data = load_profiles()
    benchmarks = data.get("area_benchmarks", {})
    profiles = data.get("profiles", [])
    if profile_filter:
        profiles = [p for p in profiles if p["id"] == profile_filter]
    else:
        profiles = [p for p in profiles if p.get("active", True)]
    if not profiles:
        send_telegram("📋 Property Scout: אין פרופיל פעיל.")
        return

    seen = load_seen()
    results = load_results()
    run_summary = []
    with sync_playwright() as p:
        browser, page = new_browser_page(p)
        for profile in profiles:
            try:
                r = run_profile(profile, benchmarks, seen, results, page)
                run_summary.append(r)
                for p_obj in data["profiles"]:
                    if p_obj["id"] == profile["id"]:
                        p_obj["last_run"] = datetime.utcnow().isoformat()
            except Exception as e:
                log.exception("Profile %s failed", profile["id"])
                run_summary.append({"profile_id": profile["id"], "profile_name": profile["name"],
                                    "error": str(e), "timestamp": datetime.utcnow().isoformat()})
            # Save progress after each profile so a crash later keeps it
            save_seen(seen)
        browser.close()

    results["runs"].extend(run_summary)
    save_results(results)
    save_profiles(data)
    send_telegram(format_summary(run_summary))
    log.info("=== Done ===")


if __name__ == "__main__":
    main()
