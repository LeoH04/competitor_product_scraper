#!/usr/bin/env python3
"""
Makita power tools scraper (makita.de).

Output schema per product:
{
  "url": str,
  "name": str | null,
  "sku": str | null,
  "category": str | null,
  "technical_data": {"key": "value", ...},
  "error": str | null
}
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import re
import time
from pathlib import Path
from urllib.parse import urljoin
from urllib.request import Request, urlopen

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("makita-scraper")

BASE_URL = "https://www.makita.de"
SITEMAP_INDEX = "https://www.makita.de/sitemap.xml"
REQUEST_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    )
}


def fetch_text(url: str, timeout: int = 30) -> str:
    req = Request(url, headers=REQUEST_HEADERS)
    with urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="replace")


def extract_locs(xml_text: str) -> list[str]:
    return re.findall(r"<loc>(.*?)</loc>", xml_text, flags=re.IGNORECASE)


def discover_product_urls(limit: int | None = None) -> list[str]:
    log.info("Loading sitemap index: %s", SITEMAP_INDEX)
    index_xml = fetch_text(SITEMAP_INDEX)
    sitemap_urls = extract_locs(index_xml)

    if not sitemap_urls:
        raise RuntimeError("No sitemap URLs found in Makita sitemap index")

    product_urls: list[str] = []
    seen: set[str] = set()

    for sm in sitemap_urls:
        log.info("Reading sitemap: %s", sm)
        xml = fetch_text(sm)
        for loc in extract_locs(xml):
            if "/product/" not in loc:
                continue
            if not loc.endswith(".html"):
                continue
            if loc in seen:
                continue
            seen.add(loc)
            product_urls.append(loc)
            if limit and len(product_urls) >= limit:
                return product_urls

    def slug_from_url(u: str) -> str:
        m = re.search(r"/product/([^/]+)\.html$", u, re.IGNORECASE)
        return (m.group(1) if m else "").lower()

    def is_obvious_accessory_slug(slug: str) -> bool:
        # Makita accessory products are commonly encoded like a-12345.
        # Keep this strict to avoid crawling thousands of accessory URLs first.
        return bool(re.match(r"^[a-z]-\d", slug))

    def is_likely_tool_slug(slug: str) -> bool:
        # Typical power tool model codes: ddf482z, hr2631ft, vc4210m, etc.
        return bool(re.match(r"^[a-z]{1,7}\d+[a-z0-9]*$", slug))

    # Remove obvious accessory-url patterns up front.
    product_urls = [u for u in product_urls if not is_obvious_accessory_slug(slug_from_url(u))]

    # Prefer model-like slugs first (power tools), then everything else.
    def priority(u: str) -> tuple[int, str]:
        slug = slug_from_url(u)
        starts_alpha = bool(re.match(r"^[a-z]", slug))
        has_digits = bool(re.search(r"\d", slug))
        if is_likely_tool_slug(slug):
            return (0, u)
        if starts_alpha:
            return (1, u)
        if has_digits:
            return (2, u)
        return (3, u)

    product_urls.sort(key=priority)
    return product_urls


def text_or_none(page, selectors: list[str]) -> str | None:
    for sel in selectors:
        try:
            el = page.query_selector(sel)
            if el:
                t = el.inner_text().strip()
                if t:
                    return t
        except Exception:
            pass
    return None


def extract_sku(url: str, full_text: str) -> str | None:
    m = re.search(r"/product/([^/]+)\.html$", url, re.IGNORECASE)
    if m:
        return m.group(1).upper()

    patterns = [
        r"\b(?:Modell|Model|Artikel(?:nummer)?|Product\s*Nr\.?)[^A-Z0-9]{0,10}([A-Z0-9\-]{3,})\b",
        r"\bD[A-Z0-9]{2,}\b",
    ]
    for p in patterns:
        x = re.search(p, full_text or "", re.IGNORECASE)
        if x:
            return x.group(1).upper()

    return None


def parse_key_value_lines(lines: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}

    # Pairwise pattern used on many Makita pages: label\nvalue
    clean = [ln.strip() for ln in lines if ln and ln.strip()]
    i = 0
    while i + 1 < len(clean):
        k = clean[i]
        v = clean[i + 1]
        if 1 <= len(k) <= 180 and 1 <= len(v) <= 320 and not k.startswith("http") and not v.startswith("http"):
            out[k] = v
            i += 2
        else:
            i += 1

    if out:
        return out

    # Colon style fallback
    for line in clean:
        if ":" in line:
            a, b = line.split(":", 1)
            k, v = a.strip(), b.strip()
            if k and v:
                out[k] = v

    return out


def sanitize_specs(specs: dict[str, str]) -> dict[str, str]:
    cleaned: dict[str, str] = {}
    blocked = {
        "modell",
        "model",
        "artikelnummer",
        "produktinformationen",
        "optional accessories",
        "optionales zubehör",
    }
    for k, v in specs.items():
        key = str(k).strip()
        val = str(v).strip()
        if not key or not val:
            continue
        if len(key) > 180 or len(val) > 420:
            continue
        if key.lower() in blocked:
            continue
        cleaned[key] = val
    return cleaned


def specs_from_makita_techspecs(page) -> dict[str, str]:
    js = """
    () => {
      const out = {};
      const rows = Array.from(document.querySelectorAll('.techspecs--row.row-content, .techspecs li.techspecs--row'));
      for (const row of rows) {
        const k = (row.querySelector('.techspecs--row-specification')?.innerText || '').trim();
        let v = (row.querySelector('.techspecs--row-value')?.innerText || '').trim();
        if (!v) {
          const icon = row.querySelector('.techspecs--row-value i');
          if (icon) {
            const cls = (icon.getAttribute('class') || '').toLowerCase();
            if (cls.includes('fa-check')) v = 'Ja';
            else if (cls.includes('fa-times') || cls.includes('fa-close') || cls.includes('fa-xmark')) v = 'Nein';
          }
        }
        if (k && v) out[k] = v;
      }

      // Some pages include barcode/EAN as a standalone block.
      const eanTitle = Array.from(document.querySelectorAll('.barcode-container h2')).find(
        x => (x.textContent || '').trim().toLowerCase() === 'ean'
      );
      if (eanTitle) {
        const eanVal = (eanTitle.parentElement?.querySelector('div')?.innerText || '').trim();
        if (eanVal) out['EAN'] = eanVal;
      }

      return out;
    }
    """
    try:
        payload = page.evaluate(js)
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def specs_from_technical_section(page) -> dict[str, str]:
    js = """
    () => {
      const out = {};
      const names = ['Technische Daten', 'Technische Details', 'Technical Data', 'Specifications'];
      const norm = s => (s || '').trim().toLowerCase();
      const targets = names.map(x => x.toLowerCase());

      const tabs = Array.from(document.querySelectorAll('li, a, button, h2, h3'));
      const trigger = tabs.find(el => {
        const t = norm(el.textContent);
        return targets.some(x => t === x || t.startsWith(x));
      });

      if (trigger) {
        try { trigger.click(); } catch (e) {}
      }

      const headings = Array.from(document.querySelectorAll('h2,h3,h4,.tab_title'));
      const h = headings.find(el => {
        const t = norm(el.textContent);
        return targets.some(x => t === x || t.startsWith(x));
      });

      let root = h ? h.parentElement : document.body;
      const lines = [];

      if (root) {
        const dts = Array.from(root.querySelectorAll('dt'));
        const dds = Array.from(root.querySelectorAll('dd'));
        if (dts.length && dts.length === dds.length) {
          for (let i = 0; i < dts.length; i++) {
            const k = dts[i].innerText.trim();
            const v = dds[i].innerText.trim();
            if (k && v) out[k] = v;
          }
        }

        const rows = Array.from(root.querySelectorAll('table tr'));
        for (const r of rows) {
          const cells = Array.from(r.querySelectorAll('th,td')).map(c => c.innerText.trim()).filter(Boolean);
          if (cells.length === 2) out[cells[0]] = cells[1];
        }

        const blocks = Array.from(root.querySelectorAll('p,li,div,span'));
        for (const b of blocks) {
          const t = (b.innerText || '').trim();
          if (!t) continue;
          if (t.length > 400) continue;
          lines.push(...t.split('\n').map(x => x.trim()).filter(Boolean));
        }
      }

      return { out, lines };
    }
    """
    try:
        payload = page.evaluate(js)
    except Exception:
        return {}

    out = payload.get("out", {}) if isinstance(payload, dict) else {}
    lines = payload.get("lines", []) if isinstance(payload, dict) else []

    if not out and lines:
        out = parse_key_value_lines(lines)

    return out


def specs_from_text(full_text: str) -> dict[str, str]:
    if not full_text:
        return {}

    m = re.search(
        r"(?:^|\n)(Technische Daten|Technische Details|Technical Data|Specifications)\s*\n(.+)",
        full_text,
        re.IGNORECASE | re.DOTALL,
    )
    if not m:
        return {}

    block = m.group(2)
    stop = re.search(r"\n(?:Optionales Zubehör|Service|Downloads?|Ersatzteile|Produktinformationen)\b", block, re.IGNORECASE)
    if stop:
        block = block[: stop.start()]

    lines = [ln.strip() for ln in block.split("\n") if ln.strip()]
    return parse_key_value_lines(lines)


def is_maschinen_tab_page(page) -> bool:
    """
    Keep products that belong to the MASCHINEN branch on makita.de.
    We determine this from breadcrumb product-category roots.
    """
    try:
        breadcrumbs = page.eval_on_selector_all(
            "a.breadcrumb_link[href], .container_breadcrumbs a[href]",
            "els => els.map(e => ((e.getAttribute('href') || '') + ' ' + (e.innerText || '')).toLowerCase())",
        )
    except Exception:
        breadcrumbs = []

    hrefs = []
    for item in breadcrumbs:
        # "href + text" was concatenated; href is always first token.
        href = item.split(" ", 1)[0].strip().lower()
        if href:
            hrefs.append(href)

    product_roots = [h for h in hrefs if h.startswith("/products/")]
    if not product_roots:
        return False

    # First product breadcrumb root is the top category branch.
    top = product_roots[0]
    blocked_prefixes = (
        "/products/zubehör",
        "/products/zubehoer",
        "/products/handwerkzeuge",
        "/products/schutzausrüstung",
        "/products/schutzausruestung",
        "/products/taschen-gürtel-und-koffer",
        "/products/taschen-gurtel-und-koffer",
    )

    return not any(top.startswith(p) for p in blocked_prefixes)


def extract_category_from_breadcrumb(page) -> str | None:
    try:
        rows = page.eval_on_selector_all(
            "a.breadcrumb_link[href], .container_breadcrumbs a[href]",
            "els => els.map(e => ({href: (e.getAttribute('href') || '').toLowerCase(), text: (e.innerText || '').trim()}))",
        )
    except Exception:
        return None
    if not rows:
        return None
    product_links = [r for r in rows if (r.get("href") or "").startswith("/products/")]
    if not product_links:
        return None
    product_links.sort(key=lambda x: len(x.get("href", "")), reverse=True)
    text = (product_links[0].get("text") or "").strip()
    return text or None


def scrape_product(page, url: str, delay: float) -> dict | None:
    result = {"url": url, "name": None, "sku": None, "category": None, "technical_data": {}, "error": None}

    try:
        page.goto(url, timeout=50000, wait_until="domcontentloaded")
        time.sleep(1.5)

        for _ in range(4):
            page.keyboard.press("End")
            time.sleep(delay)
        page.keyboard.press("Home")
        time.sleep(delay)

        if not is_maschinen_tab_page(page):
            return None

        name = text_or_none(page, [".product-title", "h1[itemprop='name']", "h1", "[itemprop='name']"])
        full_text = page.evaluate("() => document.body.innerText") or ""

        result["name"] = name
        result["sku"] = extract_sku(url, full_text)
        result["category"] = extract_category_from_breadcrumb(page)

        specs = specs_from_makita_techspecs(page)
        if not specs:
            specs = specs_from_technical_section(page)
        if not specs:
            specs = specs_from_text(full_text)

        result["technical_data"] = sanitize_specs(specs)
    except Exception as exc:
        result["error"] = str(exc)

    log.info("%s [%s] -> %d spec fields", result.get("name") or "?", result.get("sku") or "?", len(result["technical_data"]))
    return result


def save_json(items: list[dict], path: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(items, f, indent=2, ensure_ascii=False)


def save_csv(items: list[dict], path: str) -> None:
    if not items:
        return

    spec_keys: list[str] = []
    for item in items:
        for k in item.get("technical_data", {}):
            if k not in spec_keys:
                spec_keys.append(k)

    base_fields = ["url", "name", "sku", "category", "error"]
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=base_fields + spec_keys, extrasaction="ignore")
        writer.writeheader()
        for item in items:
            row = {k: item.get(k) for k in base_fields}
            row.update(item.get("technical_data", {}))
            writer.writerow(row)


def main() -> None:
    parser = argparse.ArgumentParser(description="Scrape Makita power tools (SKU + technical data).")
    parser.add_argument("--max-products", type=int, default=None)
    parser.add_argument("--output", default="makita_powertools_with_category.json")
    parser.add_argument("--delay", type=float, default=0.6)
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()

    out_json = args.output
    out_csv = out_json[:-5] + ".csv" if out_json.endswith(".json") else out_json + ".csv"

    items: list[dict] = []
    done: set[str] = set()

    if args.resume and Path(out_json).exists():
        with open(out_json, "r", encoding="utf-8") as f:
            items = json.load(f)
        done = {x.get("url") for x in items if x.get("url")}

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise SystemExit("Install first: pip install playwright && playwright install chromium")

    urls = discover_product_urls(limit=None)

    log.info("Candidate product URLs from sitemap: %d", len(urls))

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=not args.headed)
        context = browser.new_context(viewport={"width": 1366, "height": 920})
        page = context.new_page()

        kept = 0
        for i, url in enumerate(urls, start=1):
            if args.max_products and kept >= args.max_products:
                break

            if url in done:
                continue

            log.info("[%d/%d] %s", i, len(urls), url)
            row = scrape_product(page, url, args.delay)
            if row is None:
                continue

            items.append(row)
            done.add(url)
            kept += 1

            if kept % 10 == 0:
                save_json(items, out_json)
                save_csv(items, out_csv)

        browser.close()

    save_json(items, out_json)
    save_csv(items, out_csv)
    log.info("Done. Saved %d Makita power tools", len(items))


if __name__ == "__main__":
    main()
