"""
Árfigyelő – 4. lépés: futtatás a shops.csv mesterlista alapján
Minden aktív (aktiv = igen / uj) shopnál:
  1. megnyitja a főoldalt (átenged-e, milyen motoron fut),
  2. a shop saját keresőjébe beírja a típust,
  3. kiválasztja a típushoz tartozó termékoldalt,
  4. kinyeri az árat (JSON-LD -> microdata -> meta -> ár-elem a terméknév közelében).
Kimenet:
  output/osszesites.csv  – shoponkénti diagnosztika (health check)
  output/arak.csv        – a talált árak hosszú formátumban (ebből lesz a historikus adat)
  output/*.png           – képernyőképek
"""
import csv
import json
import re
import time
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from playwright.sync_api import sync_playwright

SHOPS_FILE = Path("shops.csv")
QUERY = "FTXF25F"          # ezt írjuk a shop keresőjébe
MATCH = "ftxf25"           # ezt keressük a terméklinkekben (kisbetűvel)
PAIR = "rxf25"             # a kültéri pár – ha a link ezt is tartalmazza, előnyt kap

OUT = Path("output")
OUT.mkdir(exist_ok=True)

PRICE_RE = re.compile(r"(\d{1,3}(?:[   .]\d{3})+|\d{4,})\s*(?:Ft|HUF)", re.I)

SEARCH_INPUTS = [
    'input[type="search"]', 'input[name="search"]', 'input[name="keyword"]', 'input[name="q"]',
    'input[name="s"]', 'input[name*="search" i]', 'input[name*="keres" i]',
    'input[placeholder*="keres" i]', 'input[placeholder*="search" i]',
]
SEARCH_TOGGLES = [
    '[aria-label*="keres" i]', '[aria-label*="search" i]', '[class*="search-toggle" i]',
    '[class*="search-icon" i]', '[class*="search" i] button', 'a[href*="search" i]',
]

LINKS_JS = """
(match) => {
  const here = location.href.split('#')[0];
  const seen = new Set(); const out = [];
  document.querySelectorAll('a[href]').forEach(a => {
    const raw = a.getAttribute('href') || '';
    if (raw.startsWith('#') || raw.toLowerCase().startsWith('javascript:')) return;
    const href = a.href.split('#')[0];
    if (href === here) return;                          // ugyanaz az oldal (pl. horgony)
    let path = '';
    try { path = new URL(href).pathname.toLowerCase(); } catch (e) { return; }
    const text = (a.innerText || a.getAttribute('title') || '').replace(/\\s+/g, ' ').trim();
    // A típus az URL útvonalában vagy a link szövegében legyen – NE csak a keresési paraméterben
    if (!(path.includes(match) || text.toLowerCase().includes(match))) return;
    if (seen.has(href)) return;
    seen.add(href); out.push({href, text: text.slice(0, 120)});
  });
  return out.slice(0, 15);
}
"""

MICRODATA_JS = """
() => {
  const p = document.querySelector('[itemprop="price"]');
  return p ? (p.getAttribute('content') || p.textContent.trim()) : null;
}
"""

# Ár-elem keresése: "price" osztályú elemek a főcím (h1) után, a régi/áthúzott árakat kihagyva
PRICE_ELEMENT_JS = """
() => {
  const h1 = document.querySelector('h1');
  const re = /(\\d{1,3}(?:[ \\u00a0\\u202f.]\\d{3})+|\\d{4,})\\s*(?:Ft|HUF)/i;
  const bad = /(old|regular|was|list|strike|crossed|before|original|regi|eredeti)/i;
  const cands = document.querySelectorAll('[class*="price" i], [id*="price" i], [class*="ar" i][class*="termek" i]');
  for (const el of cands) {
    if (!el.offsetParent) continue;                      // nem látható
    if (h1 && (h1.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_PRECEDING)) continue; // h1 előtt van
    let skip = false, n = el;
    for (let i = 0; i < 4 && n; i++, n = n.parentElement) {
      if (['DEL', 'S', 'STRIKE'].includes(n.tagName) || bad.test(n.className || '') ) { skip = true; break; }
    }
    if (skip) continue;
    // A régi/áthúzott árat tartalmazó gyerekelemeket kivesszük a szövegből
    const clone = el.cloneNode(true);
    clone.querySelectorAll('del, s, strike').forEach(x => x.remove());
    clone.querySelectorAll('[class]').forEach(x => { if (bad.test(x.className || '')) x.remove(); });
    const m = (clone.textContent || '').replace(/\\s+/g, ' ').match(re);
    if (m) return m[0];
  }
  return null;
}
"""


def log(msg):
    print(msg, flush=True)


def to_int(value):
    """'244 000 Ft' / '244000' / '244000.00' -> 244000"""
    if value in (None, ""):
        return None
    s = str(value).strip()
    s = re.sub(r"[.,]\d{1,2}$", "", s)          # tizedesek (pl. 244000.00) le
    digits = re.sub(r"\D", "", s)
    return int(digits) if digits else None


ACTIVE_VALUES = ("igen", "uj", "új", "aktiv", "aktív", "ellenorizendo", "ellenőrizendő")


def fix_mojibake(s):
    """'ÃrgÃ©p' -> 'Árgép' (rosszul átkódolt UTF-8 javítása)."""
    if s and ("Ã" in s or "Å" in s):
        for enc in ("latin-1", "cp1252"):
            try:
                return s.encode(enc).decode("utf-8")
            except (UnicodeEncodeError, UnicodeDecodeError):
                pass
    return s


def find_shops_file():
    """A shops.csv-t a tároló gyökerében keresi, ha nincs ott, bárhol a tárolóban."""
    if SHOPS_FILE.exists():
        return SHOPS_FILE
    for p in Path(".").rglob("*"):
        if p.is_file() and p.name.strip().lower() == "shops.csv":
            log(f"Figyelem: a shops.csv nem a gyökérben van, hanem itt: {p}")
            return p
    log("A tároló gyökerének tartalma: " + ", ".join(repr(x.name) for x in Path(".").iterdir()))
    raise FileNotFoundError("Nem található shops.csv a tárolóban")


def load_shops():
    path = find_shops_file()
    text = path.read_text(encoding="utf-8-sig")
    first = text.splitlines()[0] if text else ""
    delim = max(["\t", ";", ","], key=first.count)          # elválasztó automatikus felismerése
    rows = list(csv.DictReader(text.splitlines(), delimiter=delim))
    rows = [{(k or "").strip().lower(): fix_mojibake((v or "").strip()) for k, v in r.items()} for r in rows]
    status_col = "aktiv" if rows and "aktiv" in rows[0] else "statusz"
    active = [r for r in rows if r.get(status_col, "").lower() in ACTIVE_VALUES and r.get("fooldal_url")]
    log(f"Mesterlista: {path} | elválasztó: {repr(delim)} | {len(rows)} shop, ebből futtatandó: {len(active)}")
    return active


def blocked(status, title):
    return status in (403, 429, 503) or bool(
        re.search(r"just a moment|egy pillanat|captcha|cloudflare|robot|access denied|verification|hitelesítés",
                  title or "", re.I))


def accept_cookies(page):
    for label in ["Összes elfogadása", "Elfogadom", "Elfogad", "Rendben", "Accept all", "Accept", "OK"]:
        try:
            btn = page.get_by_role("button", name=re.compile(f"^\\s*{label}", re.I))
            if btn.count() > 0 and btn.first.is_visible():
                btn.first.click(timeout=3000)
                page.wait_for_timeout(1000)
                return label
        except Exception:
            pass
    return None


def detect_platform(html):
    h = html.lower()
    for key, name in [("shoprenter", "Shoprenter"), ("woocommerce", "WooCommerce"), ("cdn.shopify", "Shopify"),
                      ("prestashop", "PrestaShop"), ("mage/", "Magento"), ("catalogsearch", "Magento")]:
        if key in h:
            return name
    if "unas" in h and ("unas.hu" in h or "unas_" in h or "unasshop" in h):
        return "UNAS"
    if "wp-content" in h:
        return "WordPress"
    return "ismeretlen"


def find_search_input(page):
    def first_visible():
        for sel in SEARCH_INPUTS:
            loc = page.locator(sel)
            for i in range(min(loc.count(), 5)):
                if loc.nth(i).is_visible():
                    return loc.nth(i), sel
        return None, None

    inp, sel = first_visible()
    if inp:
        return inp, sel
    for t in SEARCH_TOGGLES:
        try:
            loc = page.locator(t)
            if loc.count() > 0 and loc.first.is_visible():
                loc.first.click(timeout=2000)
                page.wait_for_timeout(1000)
                inp, sel = first_visible()
                if inp:
                    return inp, f"{sel} (ikon után)"
        except Exception:
            pass
    return None, None


def collect_jsonld_price(page):
    prices = []

    def walk(node):
        if isinstance(node, list):
            for x in node:
                walk(x)
        elif isinstance(node, dict):
            t = node.get("@type", "")
            types = t if isinstance(t, list) else [t]
            if any("Offer" in str(x) for x in types):
                prices.append(node.get("price") or node.get("lowPrice"))
            for v in node.values():
                walk(v)

    for raw in page.locator('script[type="application/ld+json"]').all_text_contents():
        try:
            walk(json.loads(raw))
        except Exception:
            pass
    prices = [p for p in prices if p not in (None, "")]
    return prices[0] if prices else None


def pick_product_link(links):
    if not links:
        return None

    def score(l):
        s = (l["href"] + " " + l["text"]).lower()
        return (PAIR in s) * 2 + (MATCH in urlsplit(l["href"]).path.lower())

    return sorted(links, key=score, reverse=True)[0]


def strip_fragment(url):
    p = urlsplit(url)
    return urlunsplit((p.scheme, p.netloc, p.path, p.query, ""))


def process_shop(page, shop, idx):
    base = shop["fooldal_url"].strip()
    row = {"shop": shop.get("bolt_neve", base), "url": base, "statusz": "", "blokkolt": "", "motor": "",
           "kereses_minta": "", "talalt_linkek": 0, "termek_url": "", "termek_nev": "",
           "ar_huf": "", "ar_forras": "", "eredmeny": ""}
    log("\n" + "=" * 70 + f"\n[{idx}] {row['shop']} – {base}\n" + "=" * 70)

    resp = page.goto(base, wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(2500)
    status = resp.status if resp else None
    title = page.title()
    row["statusz"] = status
    row["blokkolt"] = "IGEN" if blocked(status, title) else "nem"
    row["motor"] = detect_platform(page.content())
    log(f"Státusz: {status} | Motor: {row['motor']} | Blokkolt: {row['blokkolt']}")
    if row["blokkolt"] == "IGEN":
        row["eredmeny"] = "BLOKKOLT"
        page.screenshot(path=str(OUT / f"{idx:02d}_fooldal.png"))
        return row
    accept_cookies(page)

    inp, sel = find_search_input(page)
    if not inp:
        row["eredmeny"] = "NINCS KERESŐ"
        page.screenshot(path=str(OUT / f"{idx:02d}_fooldal.png"))
        return row
    inp.fill(QUERY)
    inp.press("Enter")
    try:
        page.wait_for_load_state("domcontentloaded", timeout=20000)
    except Exception:
        pass
    page.wait_for_timeout(3500)
    search_url = strip_fragment(page.url)
    if QUERY.lower() in search_url.lower():
        row["kereses_minta"] = re.sub(re.escape(QUERY), "{TIPUS}", search_url, flags=re.I)
    log(f"Keresés URL: {search_url}")
    page.screenshot(path=str(OUT / f"{idx:02d}_kereses.png"))

    links = page.evaluate(LINKS_JS, MATCH)
    row["talalt_linkek"] = len(links)
    for l in links[:5]:
        log(f"   - {l['text'][:70]} -> {l['href']}")
    best = pick_product_link(links)
    if not best:
        row["eredmeny"] = "NINCS TALÁLAT"
        log("Nincs a típusra illeszkedő termék.")
        return row

    page.goto(best["href"], wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(3000)
    row["termek_url"] = strip_fragment(page.url)
    try:
        row["termek_nev"] = page.locator("h1").first.inner_text(timeout=3000).strip()[:150]
    except Exception:
        row["termek_nev"] = page.title()[:150]

    meta = page.locator('meta[property="product:price:amount"]')
    candidates = [
        ("JSON-LD", collect_jsonld_price(page)),
        ("microdata", page.evaluate(MICRODATA_JS)),
        ("meta", meta.first.get_attribute("content") if meta.count() > 0 else None),
        ("ár-elem", page.evaluate(PRICE_ELEMENT_JS)),
    ]
    for source, value in candidates:
        price = to_int(value)
        if price and 20000 <= price <= 5000000:          # józansági szűrő: klímaár-tartomány
            row["ar_huf"], row["ar_forras"] = price, source
            break
    row["eredmeny"] = "OK" if row["ar_huf"] else "TERMÉK MEGVAN, ÁR NINCS"
    page.screenshot(path=str(OUT / f"{idx:02d}_termek.png"))
    log(f"Termék: {row['termek_nev']}")
    log(f"Ár: {row['ar_huf'] or '-'} ({row['ar_forras'] or '-'}) | {row['termek_url']}")
    return row


def main():
    shops = load_shops()
    rows = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
            locale="hu-HU", timezone_id="Europe/Budapest", viewport={"width": 1366, "height": 900},
        )
        for idx, shop in enumerate(shops, start=1):
            page = context.new_page()
            try:
                rows.append(process_shop(page, shop, idx))
            except Exception as e:
                msg = str(e).splitlines()[0][:150]
                log(f"!!! Hiba: {msg}")
                rows.append({"shop": shop.get("bolt_neve"), "url": shop.get("fooldal_url"),
                             "eredmeny": f"HIBA: {msg}"})
            finally:
                page.close()
            time.sleep(2)  # udvarias szünet a shopok között
        browser.close()

    diag_fields = ["shop", "url", "statusz", "blokkolt", "motor", "kereses_minta", "talalt_linkek",
                   "termek_url", "termek_nev", "ar_huf", "ar_forras", "eredmeny"]
    with open(OUT / "osszesites.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=diag_fields, delimiter=";")
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in diag_fields})

    today = date.today().isoformat()
    with open(OUT / "arak.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["datum", "shop", "tipus", "termek_nev", "ar_huf", "ar_forras", "termek_url"])
        for r in rows:
            if r.get("ar_huf"):
                w.writerow([today, r["shop"], QUERY, r["termek_nev"], r["ar_huf"], r["ar_forras"], r["termek_url"]])

    log("\n" + "=" * 70 + "\nÖSSZESÍTÉS\n" + "=" * 70)
    for r in rows:
        log(f"{str(r.get('shop'))[:26]:<26} {str(r.get('eredmeny', ''))[:28]:<28} "
            f"{str(r.get('ar_huf') or ''):>9} {r.get('ar_forras') or ''}")
    ok = sum(1 for r in rows if r.get("eredmeny") == "OK")
    log(f"\nÁrat adott: {ok} / {len(rows)} shop")


if __name__ == "__main__":
    main()
