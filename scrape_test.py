"""
Árfigyelő – 2. lépés: diagnosztikai teszt
Megnyitja az Árukereső termékoldalt egy felhőben futó (fej nélküli) Chrome-mal,
és háromféle módszerrel megpróbálja kinyerni a boltokat és árakat.
Minden eredményt az output/ mappába ment (képernyőkép, HTML, JSON).
"""
import json
import re
from pathlib import Path

from playwright.sync_api import sync_playwright

URL = "https://www.arukereso.hu/klima-c3172/daikin/ftxf25f-rxf25f-sensira-p988619386/"
OUT = Path("output")
OUT.mkdir(exist_ok=True)

PRICE_RE = re.compile(r"(\d{1,3}(?:[   .]\d{3})+|\d{4,})\s*Ft")

MICRODATA_JS = """
() => {
  const out = [];
  document.querySelectorAll('[itemprop="offers"], [itemtype*="Offer"]').forEach(el => {
    const p = el.querySelector('[itemprop="price"]');
    const s = el.querySelector('[itemprop="seller"] [itemprop="name"], [itemprop="seller"]');
    const img = el.querySelector('img[alt]');
    out.push({
      price: p ? (p.getAttribute('content') || p.textContent.trim()) : null,
      seller: s ? (s.getAttribute('content') || s.textContent.trim()) : (img ? img.alt : null),
      text: el.innerText.replace(/\\s+/g, ' ').slice(0, 200)
    });
  });
  return out;
}
"""


def header(title):
    print("\n" + "=" * 70 + f"\n{title}\n" + "=" * 70)


def collect_jsonld_offers(node, found):
    """Rekurzívan bejárja a JSON-LD-t, és összegyűjti az Offer / AggregateOffer elemeket."""
    if isinstance(node, list):
        for item in node:
            collect_jsonld_offers(item, found)
    elif isinstance(node, dict):
        t = node.get("@type", "")
        types = t if isinstance(t, list) else [t]
        if any("Offer" in str(x) for x in types):
            seller = node.get("seller")
            if isinstance(seller, dict):
                seller = seller.get("name")
            found.append({
                "type": types,
                "seller": seller,
                "price": node.get("price"),
                "lowPrice": node.get("lowPrice"),
                "highPrice": node.get("highPrice"),
                "offerCount": node.get("offerCount"),
                "currency": node.get("priceCurrency"),
                "url": node.get("url"),
            })
        for v in node.values():
            collect_jsonld_offers(v, found)


def main():
    results = {"url": URL}
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
            locale="hu-HU",
            timezone_id="Europe/Budapest",
            viewport={"width": 1366, "height": 900},
        )
        page = context.new_page()

        header("1. OLDAL BETÖLTÉSE")
        resp = page.goto(URL, wait_until="domcontentloaded", timeout=60000)
        status = resp.status if resp else None
        page.wait_for_timeout(3000)
        title = page.title()
        print(f"HTTP státusz: {status}")
        print(f"Oldal címe:   {title}")
        results.update({"status": status, "title": title})
        if status in (403, 429) or re.search(r"just a moment|captcha|cloudflare|robot", title, re.I):
            print("!!! FIGYELEM: valószínűleg botvédelem blokkolta a lekérést.")

        # Süti-ablak elfogadása, ha van
        for label in ["Összes elfogadása", "Elfogadom", "Elfogad", "Rendben", "Accept"]:
            try:
                btn = page.get_by_role("button", name=re.compile(label, re.I))
                if btn.count() > 0:
                    btn.first.click(timeout=3000)
                    print(f"Süti-ablak elfogadva: '{label}'")
                    page.wait_for_timeout(1500)
                    break
            except Exception:
                pass

        # Lassú görgetés, hogy a későn betöltődő elemek is megjelenjenek
        for _ in range(10):
            page.mouse.wheel(0, 1500)
            page.wait_for_timeout(500)

        page.screenshot(path=str(OUT / "screenshot.png"), full_page=True)
        (OUT / "page.html").write_text(page.content(), encoding="utf-8")
        print("Képernyőkép és HTML elmentve.")

        header("2. MÓDSZER: JSON-LD (strukturált adat)")
        offers = []
        for raw in page.locator('script[type="application/ld+json"]').all_text_contents():
            try:
                collect_jsonld_offers(json.loads(raw), offers)
            except Exception as e:
                print(f"JSON-LD hiba: {e}")
        print(f"Talált ajánlat: {len(offers)}")
        for o in offers[:40]:
            print(o)
        results["jsonld_offers"] = offers

        header("3. MÓDSZER: Microdata (itemprop=offers)")
        micro = page.evaluate(MICRODATA_JS)
        print(f"Talált ajánlat: {len(micro)}")
        for m in micro[:40]:
            print(m)
        results["microdata_offers"] = micro

        header("4. MÓDSZER: Szöveges keresés ('... Ft' sorok)")
        lines = [l.strip() for l in page.inner_text("body").splitlines() if l.strip()]
        price_lines = []
        for i, line in enumerate(lines):
            if PRICE_RE.search(line):
                price_lines.append(" | ".join(lines[max(0, i - 2):i + 1]))
        print(f"Árat tartalmazó sorok: {len(price_lines)}")
        for pl in price_lines[:60]:
            print(pl)
        results["price_lines"] = price_lines

        browser.close()

    (OUT / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    header("KÉSZ – az eredmények az 'eredmenyek' letölthető csomagban vannak")


if __name__ == "__main__":
    main()
