#!/usr/bin/env python3
"""
Power tools scraper (Hilti-oriented) for SKU + technical data.

Usage:
  pip install playwright
  playwright install chromium

  python powertools_scraper.py
  python powertools_scraper.py --max-products 50 --output hilti_tools.json
  python powertools_scraper.py --category-code CLS_POWER_TOOLS_7125 --headed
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

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("powertools-scraper")

TECH_SECTION_TITLES = [
    "Technische Daten",
    "Technical data",
    "Specifications",
    "Spec data",
]

DEFAULT_BASE_URL = "https://www.hilti.de"
DEFAULT_CATEGORY_CODES = ["CLS_POWER_TOOLS_7125"]
DEFAULT_DELAY_SECONDS = 0.8


def is_product_url(url: str, host: str) -> bool:
    p = urlparse(url)
    if host not in p.netloc:
        return False
    if p.query or p.fragment:
        return False
    # Hilti product detail pages usually end in /r<id> or /<id>
    return bool(re.search(r"/(?:r)?\d{4,12}$", p.path))


def is_category_url(url: str, host: str) -> bool:
    p = urlparse(url)
    return (
        host in p.netloc
        and p.path.startswith("/c/")
        and not p.query
        and not p.fragment
        and not re.search(r"/(?:r)?\d{4,12}$", p.path)
    )


def text_or_none(page, selectors: list[str]) -> str | None:
    for sel in selectors:
        try:
            el = page.query_selector(sel)
            if el:
                value = el.inner_text().strip()
                if value:
                    return value
        except Exception:
            pass
    return None


def parse_key_value_lines(lines: list[str]) -> dict[str, str]:
    specs: dict[str, str] = {}
    clean = [ln.strip() for ln in lines if ln and ln.strip() and not re.match(r"^\d+\.\s", ln.strip())]

    i = 0
    while i < len(clean) - 1:
        k = clean[i]
        v = clean[i + 1]
        if 1 <= len(k) <= 150 and 1 <= len(v) <= 300 and not k.startswith("http") and not v.startswith("http"):
            specs[k] = v
            i += 2
        else:
            i += 1

    return specs


def specs_from_heading_block(page) -> dict[str, str]:
    js = """
    (titles) => {
      const out = {};
      const norm = (s) => (s || '').trim().toLowerCase();
      const titleSet = new Set(titles.map(t => t.toLowerCase()));

      const headings = Array.from(document.querySelectorAll('h1,h2,h3,h4,summary,button,[class*=heading]'));
      const tech = headings.find(h => {
        const t = norm(h.textContent);
        if (!t) return false;
        if (titleSet.has(t)) return true;
        for (const x of titleSet) {
          if (t.startsWith(x)) return true;
        }
        return false;
      });

      if (!tech) return out;

      // Expand collapsible sections if heading is clickable.
      try { tech.click(); } catch (e) {}

      let el = tech.nextElementSibling;
      const lines = [];

      while (el) {
        const tag = el.tagName;
        if (['H1', 'H2', 'H3', 'H4'].includes(tag)) break;

        const dts = Array.from(el.querySelectorAll('dt'));
        const dds = Array.from(el.querySelectorAll('dd'));
        if (dts.length && dts.length === dds.length) {
          for (let i = 0; i < dts.length; i++) {
            const k = dts[i].innerText.trim();
            const v = dds[i].innerText.trim();
            if (k && v) out[k] = v;
          }
        }

        const rows = Array.from(el.querySelectorAll('tr'));
        for (const r of rows) {
          const cells = Array.from(r.querySelectorAll('th,td')).map(c => c.innerText.trim()).filter(Boolean);
          if (cells.length === 2) out[cells[0]] = cells[1];
        }

        const text = (el.innerText || '').trim();
        if (text) {
          lines.push(...text.split('\n').map(x => x.trim()).filter(Boolean));
        }

        el = el.nextElementSibling;
      }

      return { out, lines };
    }
    """

    try:
        payload = page.evaluate(js, TECH_SECTION_TITLES)
    except Exception:
        return {}

    out = payload.get("out", {}) if isinstance(payload, dict) else {}
    lines = payload.get("lines", []) if isinstance(payload, dict) else []

    if not out and lines:
        out = parse_key_value_lines(lines)

    return out


def specs_from_page_text(text: str) -> dict[str, str]:
    if not text:
        return {}

    titles = "|".join(re.escape(t) for t in TECH_SECTION_TITLES)
    stop = r"(?:Technische Dokumente|Dokumente|Vorteile|Anwendungen|Zugeh[oö]rige Produkte|Services|Highlights|Downloads)"

    m = re.search(rf"(?:^|\n)(?:{titles})\s*\n(.*?)(?=\n{stop}\b)", text, re.IGNORECASE | re.DOTALL)
    if not m:
        m = re.search(rf"(?:^|\n)(?:{titles})\s*\n(.+)", text, re.IGNORECASE | re.DOTALL)
        if not m:
            return {}

    lines = m.group(1).split("\n")
    return parse_key_value_lines(lines)


def specs_from_json_ld(page) -> dict[str, str]:
    specs: dict[str, str] = {}
    try:
        blocks = page.eval_on_selector_all('script[type="application/ld+json"]', "els => els.map(e => e.textContent)")
    except Exception:
        return specs

    for raw in blocks:
        try:
            data = json.loads(raw)
        except Exception:
            continue

        items = data if isinstance(data, list) else data.get("@graph", [data])
        for item in items:
            if "Product" not in str(item.get("@type", "")):
                continue
            for prop in item.get("additionalProperty", []):
                k = str(prop.get("name", "")).strip()
                v = str(prop.get("value", "")).strip()
                u = str(prop.get("unitText", "")).strip()
                if k and v:
                    specs[k] = f"{v} {u}".strip() if u else v

    return specs


def specs_from_embedded_state(page) -> dict[str, str]:
    """
    Extract technical attributes from embedded state blobs (e.g. Apollo cache).
    Hilti frequently ships specs in script JSON under `technicalAttributes`.
    """
    js = r"""
    () => {
      const toSpecs = (data) => {
        const out = {};
        const seen = new Set();
        const stack = [data];

        while (stack.length) {
          const node = stack.pop();
          if (!node || typeof node !== 'object') continue;
          if (seen.has(node)) continue;
          seen.add(node);

          if (Array.isArray(node.technicalAttributes)) {
            for (const attr of node.technicalAttributes) {
              if (!attr || typeof attr !== 'object') continue;
              const k = (attr.name || attr.id || '').toString().trim();
              const v = (attr.formattedValue || attr.value || '').toString().trim();
              if (k && v) out[k] = v;
            }
          }

          if (Array.isArray(node)) {
            for (const item of node) stack.push(item);
          } else {
            for (const value of Object.values(node)) stack.push(value);
          }
        }

        return out;
      };

      const parseCandidate = (txt) => {
        const candidates = [txt];
        const m = txt.match(/=\s*({[\s\S]*})\s*;?\s*$/);
        if (m && m[1]) candidates.push(m[1]);

        for (const c of candidates) {
          try {
            const parsed = JSON.parse(c);
            const out = toSpecs(parsed);
            if (Object.keys(out).length) return out;
          } catch (e) {}
        }
        return {};
      };

      const scripts = Array.from(document.scripts || []);
      for (const s of scripts) {
        const txt = (s.textContent || '').trim();
        if (!txt || !txt.includes('technicalAttributes')) continue;
        const out = parseCandidate(txt);
        if (Object.keys(out).length) return out;
      }

      return {};
    }
    """
    try:
        return page.evaluate(js) or {}
    except Exception:
        return {}


def extract_sku(text: str, url: str) -> str | None:
    patterns = [
        r"#(\d{5,12})",
        r"(?:SKU|Artikel(?:nummer)?|Bestell(?:nummer)?|item\s*number)[^\d]{0,10}(\d{4,12})",
    ]
    for p in patterns:
        m = re.search(p, text, re.IGNORECASE)
        if m:
            return m.group(1)

    m = re.search(r"/(?:r)?(\d{4,12})$", url)
    return m.group(1) if m else None


def extract_category_from_breadcrumb(page) -> str | None:
    try:
        rows = page.eval_on_selector_all(
            "nav a[href], .breadcrumb a[href], [class*='breadcrumb'] a[href]",
            "els => els.map(e => ({href: (e.getAttribute('href') || ''), text: (e.textContent || '').trim()}))",
        )
    except Exception:
        return None
    if not rows:
        return None
    cats = [r for r in rows if "/c/" in (r.get("href") or "") and (r.get("text") or "").strip()]
    if not cats:
        return None
    cats.sort(key=lambda x: len(x.get("href", "")), reverse=True)
    txt = (cats[0].get("text") or "").strip()
    return txt or None


def scrape_product(page, url: str, delay: float) -> dict:
    result = {"url": url, "name": None, "sku": None, "category": None, "technical_data": {}, "error": None}

    try:
        page.goto(url, timeout=45000, wait_until="domcontentloaded")
        time.sleep(1.8)

        for _ in range(5):
            page.keyboard.press("End")
            time.sleep(delay)
        page.keyboard.press("Home")
        time.sleep(delay)

        result["name"] = text_or_none(page, ["h1[class*='product']", "[class*='product-title']", "h1"])

        full_text = page.evaluate("() => document.body.innerText")
        result["sku"] = extract_sku(full_text or "", url)
        result["category"] = extract_category_from_breadcrumb(page)

        specs = specs_from_heading_block(page)
        if not specs:
            specs = specs_from_embedded_state(page)
        if not specs:
            specs = specs_from_page_text(full_text or "")
        if not specs:
            specs = specs_from_json_ld(page)

        result["technical_data"] = specs
    except Exception as exc:
        result["error"] = str(exc)

    log.info("%s [%s] - %d fields", result.get("name") or "?", result.get("sku") or "?", len(result["technical_data"]))
    return result


def discover_product_urls(page, base_url: str, category_codes: list[str], max_products: int | None, delay: float) -> list[str]:
    host = urlparse(base_url).netloc
    queue = [urljoin(base_url, f"/c/{code}") for code in category_codes]
    visited: set[str] = set()
    product_urls: list[str] = []

    while queue:
        if max_products and len(product_urls) >= max_products:
            break

        cat_url = queue.pop(0)
        if cat_url in visited:
            continue
        visited.add(cat_url)

        log.info("Category: %s", cat_url)
        try:
            page.goto(cat_url, timeout=30000, wait_until="domcontentloaded")
            time.sleep(2)
            for _ in range(5):
                page.keyboard.press("End")
                time.sleep(delay)

            links = page.eval_on_selector_all("a[href]", "els => [...new Set(els.map(e => e.href))]")
            new_cats = [u for u in links if is_category_url(u, host) and u not in visited]
            new_products = [u for u in links if is_product_url(u, host) and u not in product_urls]
            queue.extend(new_cats)
            product_urls.extend(new_products)

            log.info("  -> %d subcategories, %d products (total: %d)", len(new_cats), len(new_products), len(product_urls))
        except Exception as exc:
            log.warning("  Crawl warning: %s", exc)

    if max_products:
        return product_urls[:max_products]
    return product_urls


def save_json(products: list[dict], path: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(products, f, indent=2, ensure_ascii=False)
    log.info("Saved %d products -> %s", len(products), path)


def save_csv(products: list[dict], path: str) -> None:
    if not products:
        return

    keys: list[str] = []
    for p in products:
        for k in p.get("technical_data", {}):
            if k not in keys:
                keys.append(k)

    base = ["url", "name", "sku", "category", "error"]
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=base + keys, extrasaction="ignore")
        w.writeheader()
        for p in products:
            row = {k: p.get(k) for k in base}
            row.update(p.get("technical_data", {}))
            w.writerow(row)

    log.info("Saved CSV -> %s", path)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Scrape SKU + technical data for power tools.")
    p.add_argument("--base-url", default=DEFAULT_BASE_URL)
    p.add_argument("--category-code", action="append", dest="category_codes", default=[])
    p.add_argument("--max-products", type=int, default=None)
    p.add_argument("--output", default="hilti_powertools_with_category.json")
    p.add_argument("--delay", type=float, default=DEFAULT_DELAY_SECONDS)
    p.add_argument("--headed", action="store_true")
    p.add_argument("--resume", action="store_true", help="Resume from output JSON if it already exists.")
    return p


def main() -> None:
    args = build_parser().parse_args()
    category_codes = args.category_codes or DEFAULT_CATEGORY_CODES
    output_json = args.output
    output_csv = output_json[:-5] + ".csv" if output_json.endswith(".json") else output_json + ".csv"

    products: list[dict] = []
    done_urls: set[str] = set()

    if args.resume and Path(output_json).exists():
        with open(output_json, "r", encoding="utf-8") as f:
            products = json.load(f)
        done_urls = {p["url"] for p in products if "url" in p}
        log.info("Resuming with %d existing products", len(done_urls))

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        log.error("Install dependencies: pip install playwright && playwright install chromium")
        raise SystemExit(1)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=not args.headed)
        context = browser.new_context(
            viewport={"width": 1280, "height": 900},
            extra_http_headers={
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
                )
            },
        )
        page = context.new_page()

        # Best-effort cookie consent click.
        try:
            page.goto(args.base_url, timeout=25000, wait_until="domcontentloaded")
            time.sleep(1.5)
            for sel in [
                "button#didomi-notice-agree-button",
                "button:has-text('Alle akzeptieren')",
                "button:has-text('Akzeptieren')",
                "button:has-text('Accept all')",
                "#onetrust-accept-btn-handler",
            ]:
                btn = page.query_selector(sel)
                if btn:
                    btn.click()
                    time.sleep(0.5)
                    break
        except Exception:
            pass

        urls = discover_product_urls(page, args.base_url, category_codes, args.max_products, args.delay)
        log.info("Found %d product URLs", len(urls))

        for i, url in enumerate(urls, start=1):
            if url in done_urls:
                log.info("[%d/%d] skip %s", i, len(urls), url)
                continue

            log.info("[%d/%d] %s", i, len(urls), url)
            products.append(scrape_product(page, url, args.delay))
            done_urls.add(url)

            if i % 10 == 0:
                save_json(products, output_json)
                save_csv(products, output_csv)

        browser.close()

    save_json(products, output_json)
    save_csv(products, output_csv)
    log.info("Done")


if __name__ == "__main__":
    main()
