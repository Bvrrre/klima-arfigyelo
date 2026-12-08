"""
Árfigyelő – 3. lépés: webshopok feltérképezése
Minden shopnál:
  1. megnyitja a főoldalt (átenged-e, milyen motoron fut),
  2. a shop saját keresőjébe beírja a típust,
  3. megkeresi a találatok közt a típushoz tartozó termékoldalt,
  4. a termékoldalon háromféle módszerrel keresi az árat.
Az eredmény: output/osszesites.csv + shoponkénti képernyőképek.
"""
import csv
import json
import re
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

SHOPS = [
    "https://onecoolhungary.hu/",
    "https://coolsolar.hu/",
    "https://www.webklima.hu/",
    "https://klima-most.hu/",
    "https://klimashop.hu/",
    "https://klimatechnika.hu/",
]
QUERY = "FTXF25F"          # ezt írjuk a shop keresőjébe
MATCH = "ftxf25"           # ezt keressük a találati linkekben (kisbetűvel)

OUT = Path("output")
OUT.mkdir(exist_ok=True)

PRICE_RE = re.compile(r"(\d{1,3}(?:[   .]\d{3})+|\d{4,})\s*(?:Ft|HUF)", re.I)

SEARCH_INPUTS = [
    'input[type="search"]',
    'input[name="search"]',
    'input[name="keyword"]',
    'input[name="q"]',
    'input[name="s"]',
    'input[name*="search" i]',
    'input[name*="keres" i]',
    'input[placeholder*="keres" i]',
    'input[placeholder*="search" i]',
]
SEARCH_TOGGLES = [
    '[aria-label*="keres" i]',
    '[aria-label*="search" i]',
    '[class*="search-toggle" i]',
    '[class*="search-icon" i]',
    '[class*="search" i] button',
    'a[href*="search" i]',
]

LINKS_JS = """
(match) => {
  const seen = new Set(); const out = [];
  document.querySelectorAll('a[href]').forEach(a => {
    const href = a.href; const text = (a.innerText || '').replace(/\\s+/g, ' ').trim();
    if ((href.toLowerCase().includes(match) || text.toLowerCase().includes(match)) && !seen.has(href)) {
      seen.add(href); out.push({href, text: text.slice(0, 120)});
    }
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


def log(msg):
    print(msg, flush=True)


def blocked(status, title):
    return status in (403, 429, 503) or bool(
        re.search(r"just a moment|egy pillanat|captcha|cloudflare|robot|access denied", title or "", re.I))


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
    if "shoprenter" in h:
        return "Shoprenter"
    if "unas" in h and ("unas.hu" in h or "unas_" in h or "unasshop" in h):
        return "UNAS"
    if "woocommerce" in h:
        return "WooCommerce"
    if "cdn.shopify" in h:
        return "Shopify"
    if "prestashop" in h:
        return "PrestaShop"
    if "magento" in h:
        return "Magento"
    if "wp-content" in h:
        return "WordPress (nem biztos, hogy Woo)"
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
    # Rejtett kereső: próbáljuk meg előhozni egy kereső-ikonnal
    for t in SEARCH_TOGGLES:
        try:
            loc = page.locator(t)
            if loc.count() > 0 and loc.first.is_visible():
                loc.first.click(timeout=2000)
                page.wait_for_timeout(1000)
                inp, sel = first_visible()
                if inp:
                    return inp, f"{sel} (ikon után: {t})"
        except Exception:
            pass
    return None, None


def collect_jsonld_prices(page):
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
    return [p for p in prices if p not in (None, "")]


def pick_product_link(links):
    """A típust és lehetőleg a kültéri párt (RXF25) is tartalmazó linket részesíti előnyben."""
    if not links:
        return None
    def score(l):
        s = (l["href"] + " " + l["text"]).lower()
        return (("rxf25" in s) * 2) + (MATCH in l["href"].lower())
    return sorted(links, key=score, reverse=True)[0]


def process_shop(page, base, idx):
    row = {"shop": base, "fooldal_statusz": "", "blokkolt": "", "motor": "", "kereso_mezo": "",
           "kereses_url": "", "kereses_minta": "", "talalt_linkek": 0, "termek_url": "", "termek_cim": "",
           "ar_jsonld": "", "ar_microdata": "", "ar_meta": "", "ar_szovegbol": "", "megjegyzes": ""}
    log("\n" + "=" * 70 + f"\n{base}\n" + "=" * 70)

    # 1. Főoldal
    resp = page.goto(base, wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(2500)
    status = resp.status if resp else None
    title = page.title()
    row["fooldal_statusz"] = status
    row["blokkolt"] = "IGEN" if blocked(status, title) else "nem"
    row["motor"] = detect_platform(page.content())
    log(f"Státusz: {status} | Cím: {title[:60]} | Motor: {row['motor']} | Blokkolt: {row['blokkolt']}")
    if row["blokkolt"] == "IGEN":
        page.screenshot(path=str(OUT / f"{idx}_fooldal.png"))
        return row
    c = accept_cookies(page)
    if c:
        log(f"Süti elfogadva: {c}")

    # 2. Keresés a shop saját keresőjével
    inp, sel = find_search_input(page)
    if not inp:
        row["megjegyzes"] = "Nem találtam keresőmezőt"
        log("!!! Nem találtam keresőmezőt")
        page.screenshot(path=str(OUT / f"{idx}_fooldal.png"))
        return row
    row["kereso_mezo"] = sel
    inp.fill(QUERY)
    inp.press("Enter")
    try:
        page.wait_for_load_state("domcontentloaded", timeout=20000)
    except Exception:
        pass
    page.wait_for_timeout(3500)
    row["kereses_url"] = page.url
    row["kereses_minta"] = re.sub(re.escape(QUERY), "{TIPUS}", page.url, flags=re.I)
    log(f"Kereső mező: {sel}")
    log(f"Keresés URL: {page.url}")
    page.screenshot(path=str(OUT / f"{idx}_kereses.png"))

    # 3. Termékoldal kiválasztása
    links = page.evaluate(LINKS_JS, MATCH)
    row["talalt_linkek"] = len(links)
    log(f"Típusra illeszkedő linkek: {len(links)}")
    for l in links[:6]:
        log(f"   - {l['text'][:70]} -> {l['href']}")
    best = pick_product_link(links)
    if not best:
        row["megjegyzes"] = "A keresés nem adott típusra illeszkedő linket"
        return row

    # 4. Termékoldal és ár
    page.goto(best["href"], wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(3000)
    row["termek_url"] = page.url
    try:
        row["termek_cim"] = page.locator("h1").first.inner_text(timeout=3000).strip()[:120]
    except Exception:
        row["termek_cim"] = page.title()[:120]
    row["ar_jsonld"] = "; ".join(str(p) for p in collect_jsonld_prices(page)[:3])
    row["ar_microdata"] = page.evaluate(MICRODATA_JS) or ""
    meta = page.locator('meta[property="product:price:amount"]')
    row["ar_meta"] = meta.first.get_attribute("content") if meta.count() > 0 else ""
    text_prices = PRICE_RE.findall(page.inner_text("body"))
    row["ar_szovegbol"] = " | ".join(text_prices[:4])
    page.screenshot(path=str(OUT / f"{idx}_termek.png"))
    log(f"Termék: {row['termek_cim']}")
    log(f"Termék URL: {row['termek_url']}")
    log(f"Ár – JSON-LD: {row['ar_jsonld'] or '-'} | Microdata: {row['ar_microdata'] or '-'} | "
        f"Meta: {row['ar_meta'] or '-'} | Szövegből: {row['ar_szovegbol'] or '-'}")
    return row


def main():
    rows = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
            locale="hu-HU", timezone_id="Europe/Budapest", viewport={"width": 1366, "height": 900},
        )
        for idx, base in enumerate(SHOPS, start=1):
            page = context.new_page()
            try:
                rows.append(process_shop(page, base, idx))
            except Exception as e:
                log(f"!!! Hiba: {e}")
                rows.append({"shop": base, "megjegyzes": f"Hiba: {str(e).splitlines()[0][:150]}"})
            finally:
                page.close()
            time.sleep(2)  # udvarias szünet a shopok között
        browser.close()

    fields = ["shop", "fooldal_statusz", "blokkolt", "motor", "kereso_mezo", "kereses_url", "kereses_minta",
              "talalt_linkek", "termek_url", "termek_cim", "ar_jsonld", "ar_microdata", "ar_meta",
              "ar_szovegbol", "megjegyzes"]
    with open(OUT / "osszesites.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=fields, delimiter=";")
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in fields})

    log("\n" + "=" * 70 + "\nÖSSZESÍTÉS\n" + "=" * 70)
    for r in rows:
        ar = r.get("ar_jsonld") or r.get("ar_microdata") or r.get("ar_meta") or r.get("ar_szovegbol") or "-"
        log(f"{r['shop']:<32} blokk: {r.get('blokkolt','?'):<4} motor: {r.get('motor','?'):<12} "
            f"ár: {str(ar)[:40]:<40} {r.get('megjegyzes','')}")


if __name__ == "__main__":
    main()
