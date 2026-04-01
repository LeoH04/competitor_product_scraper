#!/usr/bin/env python3
"""
Einhell Germany scraper for Akkusystem, Werkzeug, Garten.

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
from urllib.parse import urljoin, urlparse
from urllib.request import Request, urlopen

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("einhell-scraper")

BASE_URL = "https://www.einhell.de"
START_PATHS = ("/akkusystem/", "/werkzeug/", "/garten/")
SITEMAP_INDEX = "https://www.einhell.de/sitemap.xml"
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


def _is_einhell(url: str) -> bool:
    return "einhell.de" in urlparse(url).netloc


def is_product_url(url: str) -> bool:
    if not _is_einhell(url):
        return False
    p = urlparse(url)
    return bool(re.match(r"^/p/\d+-[^/]+/?$", p.path, re.IGNORECASE))


def is_category_url(url: str) -> bool:
    if not _is_einhell(url):
        return False
    p = urlparse(url)
    if is_product_url(url):
        return False
    return any(p.path.startswith(root) for root in START_PATHS)


def canonical_url(url: str) -> str:
    clean = url.split("?")[0].split("#")[0]
    if clean.endswith("/") and len(urlparse(clean).path) > 1:
        return clean[:-1]
    return clean


def extract_locs(xml_text: str) -> list[str]:
    return re.findall(r"<loc>(.*?)</loc>", xml_text, flags=re.IGNORECASE)


def discover_product_urls(max_products: int | None = None) -> list[str]:
    log.info("Loading sitemap index: %s", SITEMAP_INDEX)
    index_xml = fetch_text(SITEMAP_INDEX)
    sitemap_urls = extract_locs(index_xml)
    if not sitemap_urls:
        raise RuntimeError("No sitemap URLs found")

    seen: set[str] = set()
    products: list[str] = []
    target = (max_products * 120) if max_products else None

    for sm in sitemap_urls:
        log.info("Reading sitemap: %s", sm)
        try:
            xml = fetch_text(sm, timeout=35)
        except Exception as exc:
            log.warning("  sitemap read warning: %s", exc)
            continue

        for loc in extract_locs(xml):
            u = canonical_url(loc)
            if not is_product_url(u):
                continue
            if u in seen:
                continue
            seen.add(u)
            products.append(u)
            if target and len(products) >= target:
                return products

    return products


def dismiss_cookie_banner(page) -> None:
    for sel in [
        "#CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll",
        "button:has-text('Alle akzeptieren')",
        "button:has-text('Akzeptieren')",
    ]:
        try:
            b = page.locator(sel).first
            if b.count() and b.is_visible():
                b.click(timeout=2000)
                time.sleep(0.4)
                return
        except Exception:
            pass


def text_or_none(page, selectors: list[str]) -> str | None:
    for sel in selectors:
        try:
            el = page.query_selector(sel)
            if el:
                txt = el.inner_text().strip()
                if txt:
                    return txt
        except Exception:
            pass
    return None


def extract_sku(url: str, full_text: str) -> str | None:
    m = re.search(r"/p/(\d+)-", url, re.IGNORECASE)
    if m:
        return m.group(1)
    m = re.search(r"\bArt\.-Nr\.\s*:\s*(\d+)\b", full_text or "", re.IGNORECASE)
    if m:
        return m.group(1)
    return None


def sanitize_specs(specs: dict[str, str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in specs.items():
        key = str(k).strip()
        val = str(v).strip()
        if not key or not val:
            continue
        if len(key) > 180 or len(val) > 420:
            continue
        out[key] = val
    return out


def specs_from_technical_details(page) -> dict[str, str]:
    # Einhell product pages expose a dedicated section #technical-details
    # with div-based table rows (.tr -> two .td cells).
    js = """
    () => {
      const out = {};
      const root = document.querySelector('#technical-details');
      if (!root) return out;

      const rows = Array.from(root.querySelectorAll('.tr, .table .tr'));
      for (const row of rows) {
        const cells = Array.from(row.querySelectorAll('.td'))
          .map(c => (c.innerText || '').trim())
          .filter(Boolean);
        if (cells.length >= 2) {
          out[cells[0]] = cells[1];
        }
      }

      // Fallback: classic table rows
      const trs = Array.from(root.querySelectorAll('tr'));
      for (const tr of trs) {
        const cells = Array.from(tr.querySelectorAll('th,td'))
          .map(c => (c.innerText || '').trim())
          .filter(Boolean);
        if (cells.length === 2) out[cells[0]] = cells[1];
      }

      return out;
    }
    """
    try:
        payload = page.evaluate(js)
        if isinstance(payload, dict) and payload:
            return payload
    except Exception:
        pass
    return {}


def specs_from_text(full_text: str) -> dict[str, str]:
    if not full_text:
        return {}
    m = re.search(r"(?:^|\n)Technische Daten\s*\n(.+)", full_text, re.IGNORECASE | re.DOTALL)
    if not m:
        return {}
    block = m.group(1)
    stop = re.search(r"\n(?:Produktdetails|Akkusystem|Downloads|Zubehör|Ersatzteile|Service)\b", block, re.IGNORECASE)
    if stop:
        block = block[: stop.start()]

    lines = [ln.strip() for ln in block.split("\n") if ln.strip()]
    out: dict[str, str] = {}
    for ln in lines:
        if "\t" in ln:
            a, b = ln.split("\t", 1)
            if a.strip() and b.strip():
                out[a.strip()] = b.strip()
        elif ":" in ln:
            a, b = ln.split(":", 1)
            if a.strip() and b.strip():
                out[a.strip()] = b.strip()
    return out


def extract_category_from_breadcrumb(page) -> str | None:
    js = """
    () => {
      const links = Array.from(document.querySelectorAll('.module-breadcrumb a[href], [class*="breadcrumb"] a[href]'))
        .map(a => ({
          href: (a.getAttribute('href') || '').toLowerCase(),
          text: (a.textContent || '').trim()
        }))
        .filter(x => x.href && x.text && !x.text.toLowerCase().startsWith('zurück'));

      const roots = ['/akkusystem/', '/werkzeug/', '/garten/'];
      // Prefer the deepest category breadcrumb under the 3 allowed roots.
      const matches = links
        .filter(x => roots.some(r => x.href.startsWith(r)))
        .sort((a, b) => b.href.length - a.href.length);

      if (matches.length) {
        return matches[0].text;
      }
      return null;
    }
    """
    try:
        v = page.evaluate(js)
        if isinstance(v, str) and v.strip():
            return v.strip()
    except Exception:
        pass
    return None


def in_target_categories(page) -> bool:
    js = """
    () => {
      const links = Array.from(document.querySelectorAll('.module-breadcrumb a[href], [class*="breadcrumb"] a[href]'))
        .map(a => (a.getAttribute('href') || '').toLowerCase());
      const roots = ['/akkusystem/', '/werkzeug/', '/garten/'];
      return links.some(h => roots.some(r => h.startsWith(r)));
    }
    """
    try:
        return bool(page.evaluate(js))
    except Exception:
        return False


def scrape_product(page, url: str) -> dict | None:
    result = {"url": url, "name": None, "sku": None, "category": None, "technical_data": {}, "error": None}
    try:
        page.goto(url, timeout=50000, wait_until="domcontentloaded")
        time.sleep(1.8)
        dismiss_cookie_banner(page)

        if not in_target_categories(page):
            return None
        result["category"] = extract_category_from_breadcrumb(page)

        # Ensure anchor section is rendered.
        try:
            page.locator("a[href='#technical-details']").first.click(timeout=2000)
            time.sleep(0.5)
        except Exception:
            pass
        try:
            page.locator("#technical-details").first.scroll_into_view_if_needed()
            time.sleep(0.8)
        except Exception:
            pass

        name = text_or_none(page, ["h1", ".pdp-headline h1", ".heading.alpha", ".heading.beta"])
        full_text = page.evaluate("() => document.body.innerText") or ""

        result["name"] = name
        result["sku"] = extract_sku(url, full_text)

        specs = specs_from_technical_details(page)
        if not specs:
            specs = specs_from_text(full_text)

        result["technical_data"] = sanitize_specs(specs)
    except Exception as exc:
        result["error"] = str(exc)

    log.info("%s [%s] -> %d spec fields", result.get("name") or "?", result.get("sku") or "?", len(result["technical_data"]))
    return result


def save_json(items: list[dict], path: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=2)


def save_csv(items: list[dict], path: str) -> None:
    if not items:
        return

    keys: list[str] = []
    for it in items:
        for k in it.get("technical_data", {}):
            if k not in keys:
                keys.append(k)

    fields = ["url", "name", "sku", "category", "error"] + keys
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for it in items:
            row = {k: it.get(k) for k in ["url", "name", "sku", "category", "error"]}
            row.update(it.get("technical_data", {}))
            w.writerow(row)


def main() -> None:
    parser = argparse.ArgumentParser(description="Scrape Einhell DE products (Akkusystem, Werkzeug, Garten).")
    parser.add_argument("--max-products", type=int, default=None)
    parser.add_argument("--output", default="einhell_powertools_with_category.json")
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

    urls = discover_product_urls(args.max_products)
    log.info("Found %d product URLs", len(urls))

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=not args.headed)
        context = browser.new_context(
            viewport={"width": 1366, "height": 920},
            locale="de-DE",
            timezone_id="Europe/Berlin",
            user_agent=REQUEST_HEADERS["User-Agent"],
        )
        page = context.new_page()

        kept = 0
        for i, url in enumerate(urls, start=1):
            if args.max_products and kept >= args.max_products:
                break
            if url in done:
                continue
            log.info("[%d/%d] %s", i, len(urls), url)
            row = scrape_product(page, url)
            if row is None:
                continue
            done.add(url)
            if not row:
                continue
            items.append(row)
            kept += 1
            if i % 10 == 0:
                save_json(items, out_json)
                save_csv(items, out_csv)

        browser.close()

    save_json(items, out_json)
    save_csv(items, out_csv)
    log.info("Done. Saved %d products", len(items))


if __name__ == "__main__":
    main()
