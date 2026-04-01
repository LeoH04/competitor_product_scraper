#!/usr/bin/env python3
"""
Bosch Professional (DE) scraper for Elektrowerkzeuge + Messtechnik.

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
import html
import json
import logging
import re
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("bosch-scraper")

BASE_URL = "https://www.bosch-professional.com"
START_PATHS = (
    "/de/de/handwerk-industrie-101271-ocs-c/",  # Elektrowerkzeuge
    "/de/de/messtechnik-101298-ocs-c/",  # Messtechnik
)
SCROLL_DELAY = 0.7

BLOCKED_CATEGORY_MARKERS = (
    "-ocs-ac/",
    "/zubehoere-",
    "/zubehör-",
    "/arbeitskleidung-",
    "/handwerkzeuge-",
    "/bohrer-",
    "/saegeblaetter-",
    "/schrauberbits-",
    "/sets-",
    "/vde-",
)

BLOCKED_PRODUCT_MARKERS = (
    "zubehoer",
    "zubehör",
    "accessories",
    "arbeitskleidung",
    "handwerkzeuge",
    "bohrer",
    "saegeblatt",
    "sägeblatt",
    "schrauberbit",
)


def canonical_url(url: str) -> str:
    clean = url.split("?")[0].split("#")[0]
    if clean.endswith("/") and len(urlparse(clean).path) > 1:
        return clean[:-1]
    return clean


def is_bosch_de_url(url: str) -> bool:
    p = urlparse(url)
    return "bosch-professional.com" in p.netloc and p.path.startswith("/de/de/")


def is_category_url(url: str) -> bool:
    if not is_bosch_de_url(url):
        return False
    u = canonical_url(url).lower() + "/"
    if "-ocs-c/" not in u:
        return False
    if any(x in u for x in BLOCKED_CATEGORY_MARKERS):
        return False
    return True


def is_product_url(url: str) -> bool:
    if not is_bosch_de_url(url):
        return False
    p = urlparse(canonical_url(url))
    if not p.path.lower().startswith("/de/de/products/"):
        return False
    if any(x in p.path.lower() for x in ("/product-lines/", "/buy-") ):
        return False
    return True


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


def goto_with_retries(page, url: str, attempts: int = 3, timeout_ms: int = 50000) -> bool:
    last_exc: Exception | None = None
    waits = ["domcontentloaded", "load", "commit"]
    for i in range(attempts):
        try:
            page.goto(url, timeout=timeout_ms, wait_until=waits[min(i, len(waits) - 1)])
            return True
        except Exception as exc:
            last_exc = exc
            time.sleep(1.2 + i)
    if last_exc:
        raise last_exc
    return False


def dismiss_cookie_banner(page) -> None:
    for sel in [
        "#onetrust-accept-btn-handler",
        "button:has-text('Alle akzeptieren')",
        "button:has-text('Akzeptieren')",
        "button:has-text('Accept all')",
    ]:
        try:
            btn = page.locator(sel).first
            if btn.count() and btn.is_visible():
                btn.click(timeout=2000)
                time.sleep(0.5)
                return
        except Exception:
            pass


def click_more_buttons(page) -> None:
    selectors = [
        "section.o-technical_data button:has-text('Mehr anzeigen')",
        "section.o-technical_data a:has-text('Mehr anzeigen')",
        "button:has-text('Mehr anzeigen')",
        "a:has-text('Mehr anzeigen')",
        "button:has-text('Mehr laden')",
        "a:has-text('Mehr laden')",
        "button:has-text('Show more')",
        "a:has-text('Show more')",
        "button:has-text('Load more')",
        "a:has-text('Load more')",
    ]

    for _ in range(8):
        clicked = False
        for sel in selectors:
            try:
                loc = page.locator(sel)
                c = loc.count()
                if c == 0:
                    continue
                for i in range(c):
                    btn = loc.nth(i)
                    if btn.is_visible():
                        btn.click(timeout=2000)
                        time.sleep(0.8)
                        clicked = True
            except Exception:
                pass
        if not clicked:
            break


def parse_key_value_lines(lines: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in lines:
        line = line.strip()
        if not line or len(line) > 350:
            continue
        if ":" in line:
            left, right = line.split(":", 1)
            k, v = left.strip(), right.strip()
            if k and v and len(k) <= 160:
                out[k] = v
    return out


def sanitize_specs(specs: dict[str, str]) -> dict[str, str]:
    cleaned: dict[str, str] = {}
    blocked = {
        "sku",
        "model",
        "modell",
        "artikelnummer",
        "support",
        "zubehör",
        "accessories",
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


def specs_from_bosch_technical_section(page) -> dict[str, str]:
    js = r"""
    () => {
      const out = {};
      const add = (k, v) => {
        const key = (k || '').toString().trim();
        const val = (v || '').toString().trim();
        if (!key || !val) return;
        out[key] = val;
      };

      const norm = s => (s || '').toString().trim().toLowerCase();
      const triggers = Array.from(document.querySelectorAll('button,a,summary,[role="tab"],h2,h3'));
      for (const t of triggers) {
        const txt = norm(t.textContent);
        if (!txt) continue;
        if (txt === 'technische daten' || txt.startsWith('technische daten') || txt.includes('spezifikation')) {
          try { t.click(); } catch (e) {}
        }
      }

      const clickMore = () => {
        const candidates = Array.from(document.querySelectorAll('button,a')).filter(el => {
          const txt = norm(el.textContent);
          return txt === 'mehr anzeigen' || txt === 'mehr laden' || txt === 'show more' || txt === 'load more';
        });
        let changed = false;
        for (const c of candidates) {
          try {
            const section = c.closest('section,article,div');
            if (section && section.className && section.className.toString().toLowerCase().includes('technical')) {
              c.click();
              changed = true;
              continue;
            }
            if (document.querySelector('section.o-technical_data') && document.querySelector('section.o-technical_data').contains(c)) {
              c.click();
              changed = true;
              continue;
            }
          } catch (e) {}
        }
        return changed;
      };

      for (let i = 0; i < 6; i++) {
        if (!clickMore()) break;
      }

      const tech = document.querySelector('section.o-technical_data') ||
                   document.querySelector('[id*="technical"][class*="technical"]') ||
                   document.querySelector('[class*="technical_data"]');

      if (tech) {
        const rows = Array.from(tech.querySelectorAll('.table__body-row'));
        for (const row of rows) {
          const cells = Array.from(row.querySelectorAll('.table__body-cell, .table__cell, [class*="body-cell"]'))
            .map(c => (c.textContent || '').trim())
            .filter(Boolean);
          if (cells.length >= 2) add(cells[0], cells[1]);
        }

        const trs = Array.from(tech.querySelectorAll('tr'));
        for (const tr of trs) {
          const cells = Array.from(tr.querySelectorAll('th,td')).map(c => (c.textContent || '').trim()).filter(Boolean);
          if (cells.length === 2) add(cells[0], cells[1]);
        }

        const dts = Array.from(tech.querySelectorAll('dt'));
        const dds = Array.from(tech.querySelectorAll('dd'));
        if (dts.length && dts.length === dds.length) {
          for (let i = 0; i < dts.length; i++) add(dts[i].textContent, dds[i].textContent);
        }
      }

      return out;
    }
    """
    try:
        payload = page.evaluate(js)
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def specs_from_dom(page) -> dict[str, str]:
    specs: dict[str, str] = {}

    try:
        rows = page.eval_on_selector_all(
            "section.o-technical_data .table__body-row",
            "rows => rows.map(r => Array.from(r.querySelectorAll('.table__body-cell')).map(c => c.innerText.trim()).filter(Boolean))",
        )
        for row in rows:
            if len(row) >= 2 and row[0] and row[1]:
                specs[row[0]] = row[1]
    except Exception:
        pass

    if specs:
        return specs

    try:
        rows = page.eval_on_selector_all(
            "table tr",
            "rows => rows.map(r => Array.from(r.querySelectorAll('th,td')).map(c => c.innerText.trim()).filter(Boolean))",
        )
        for row in rows:
            if len(row) == 2 and row[0] and row[1]:
                specs[row[0]] = row[1]
    except Exception:
        pass

    if specs:
        return specs

    try:
        dts = page.eval_on_selector_all("dt", "els => els.map(e => e.innerText.trim())")
        dds = page.eval_on_selector_all("dd", "els => els.map(e => e.innerText.trim())")
        for k, v in zip(dts, dds):
            if k and v:
                specs[k] = v
    except Exception:
        pass

    return specs


def specs_from_text(full_text: str) -> dict[str, str]:
    if not full_text:
        return {}

    m = re.search(
        r"(?:^|\n)(Technische Daten|Spezifikationen|Technische Eigenschaften von Produkten)\s*\n(.+)",
        full_text,
        re.IGNORECASE | re.DOTALL,
    )
    if not m:
        return {}

    block = m.group(2)
    stop = re.search(r"\n(?:Lieferumfang|Vorteile|Funktionen|Downloads|Dokumente|Support|Bewertungen)\b", block, re.IGNORECASE)
    if stop:
        block = block[:stop.start()]

    lines = [ln.strip() for ln in block.split("\n") if ln.strip()]
    return parse_key_value_lines(lines)


def specs_from_json_ld(page) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        blocks = page.eval_on_selector_all('script[type="application/ld+json"]', "els => els.map(e => e.textContent)")
    except Exception:
        return out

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
                    out[k] = f"{v} {u}".strip() if u else v

    return out


def extract_sku(url: str, full_text: str) -> str | None:
    p = urlparse(url)
    last = p.path.rstrip("/").split("/")[-1]
    m = re.search(r"-([0-9A-Z]{8,})$", last, re.IGNORECASE)
    if m:
        return m.group(1).upper()

    m = re.search(r"\b(?:Bestellnummer|Artikelnummer|SKU|Model(?:\s*Number)?)\b[^A-Z0-9]{0,12}([A-Z0-9\-]{6,})", full_text or "", re.IGNORECASE)
    if m:
        return m.group(1).upper()

    return None


def extract_breadcrumb_categories(page) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    try:
        blocks = page.eval_on_selector_all('script[type="application/ld+json"]', "els => els.map(e => e.textContent)")
    except Exception:
        return out

    for raw in blocks:
        try:
            data = json.loads(raw)
        except Exception:
            continue

        items = data if isinstance(data, list) else [data]
        for item in items:
            if not isinstance(item, dict):
                continue
            if str(item.get("@type", "")).lower() != "breadcrumblist":
                continue

            for li in item.get("itemListElement", []):
                if not isinstance(li, dict):
                    continue
                node = li.get("item")
                if not isinstance(node, dict):
                    continue
                href = str(node.get("@id", "")).strip().lower()
                name = html.unescape(str(node.get("name", "")).strip())
                if href and name and "-ocs-c/" in href:
                    out.append({"href": href, "name": name})
    return out


def extract_category_from_breadcrumb(page) -> str | None:
    rows = extract_breadcrumb_categories(page)
    if not rows:
        return None

    cats = []
    for r in rows:
        href = r.get("href") or ""
        txt = (r.get("name") or "").strip()
        if "-ocs-c/" in href and txt:
            low = txt.lower()
            if any(b in low for b in BLOCKED_PRODUCT_MARKERS):
                continue
            cats.append(r)

    if not cats:
        return None

    return (cats[-1].get("name") or "").strip() or None


def is_allowed_product_page(page, url: str) -> bool:
    low_url = url.lower()
    if any(x in low_url for x in ("/product-lines/", "-ocs-ac/")):
        return False

    crumbs = extract_breadcrumb_categories(page)
    if not crumbs:
        return True

    first_href = (crumbs[0].get("href") or "").lower()
    allowed_roots = (
        "/de/de/handwerk-industrie-101271-ocs-c/",
        "/de/de/messtechnik-101298-ocs-c/",
    )
    if not any(first_href.endswith(root) or root in first_href for root in allowed_roots):
        return False

    txt = " ".join((c.get("name") or "").lower() for c in crumbs)
    if any(marker in txt for marker in BLOCKED_PRODUCT_MARKERS):
        return False

    return True


def scrape_product(page, url: str, delay: float) -> dict:
    result = {"url": url, "name": None, "sku": None, "category": None, "technical_data": {}, "error": None}
    try:
        ok = goto_with_retries(page, url, attempts=3, timeout_ms=50000)
        if not ok:
            result["error"] = "navigation failed"
            return result

        dismiss_cookie_banner(page)
        try:
            page.wait_for_selector("h1, main", timeout=12000)
        except Exception:
            pass

        for _ in range(5):
            page.keyboard.press("End")
            time.sleep(delay)

        click_more_buttons(page)

        if not is_allowed_product_page(page, url):
            return {}

        name = text_or_none(page, ["h1", "[class*='product-title']", "[class*='headline'] h1"])
        full_text = page.evaluate("() => document.body.innerText") or ""

        result["name"] = name
        result["sku"] = extract_sku(url, full_text)
        result["category"] = extract_category_from_breadcrumb(page)

        specs = specs_from_bosch_technical_section(page)
        if not specs:
            specs = specs_from_dom(page)
        if not specs:
            specs = specs_from_text(full_text)
        if not specs:
            specs = specs_from_json_ld(page)

        result["technical_data"] = sanitize_specs(specs)
    except Exception as exc:
        result["error"] = str(exc)

    log.info("%s [%s] -> %d spec fields", result.get("name") or "?", result.get("sku") or "?", len(result["technical_data"]))
    return result


def extract_links_from_content(page) -> list[str]:
    js = """
    () => {
      const all = new Set();
      const main = document.querySelector('main') || document.querySelector('#content');
      if (!main) return [];

      for (const a of main.querySelectorAll('a[href]')) {
        all.add(a.href);
      }
      return Array.from(all);
    }
    """
    try:
        return page.evaluate(js) or []
    except Exception:
        return []


def discover_product_urls(page, max_products: int | None, delay: float) -> list[str]:
    queue = [urljoin(BASE_URL, p) for p in START_PATHS]
    seen_categories: set[str] = set()
    products: list[str] = []
    target = (max_products * 8) if max_products else None

    while queue:
        if target and len(products) >= target:
            break

        cat_url = canonical_url(queue.pop(0))
        if cat_url in seen_categories:
            continue
        seen_categories.add(cat_url)

        log.info("Category: %s", cat_url)
        try:
            goto_with_retries(page, cat_url, attempts=3, timeout_ms=60000)
            dismiss_cookie_banner(page)
            time.sleep(1.2)

            for _ in range(8):
                page.keyboard.press("End")
                time.sleep(delay)
            click_more_buttons(page)

            links = [canonical_url(u) for u in extract_links_from_content(page)]

            new_categories = [u for u in links if is_category_url(u) and u not in seen_categories and u not in queue]
            new_products = [u for u in links if is_product_url(u) and u not in products]

            queue.extend(new_categories)
            products.extend(new_products)

            log.info("  -> %d subcategories, %d products (total %d)", len(new_categories), len(new_products), len(products))
        except Exception as exc:
            log.warning("  crawl warning: %s", exc)

    if max_products:
        return products[:max_products]
    return products


def save_json(products: list[dict], path: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(products, f, indent=2, ensure_ascii=False)
    log.info("Saved %d products -> %s", len(products), path)


def save_csv(products: list[dict], path: str) -> None:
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
    p = argparse.ArgumentParser(description="Scrape Bosch DE products (Elektrowerkzeuge + Messtechnik) with specs.")
    p.add_argument("--max-products", type=int, default=None)
    p.add_argument("--output", default="bosch_powertools_with_category.json")
    p.add_argument("--delay", type=float, default=SCROLL_DELAY)
    p.add_argument("--headed", action="store_true")
    p.add_argument("--resume", action="store_true", help="Resume from output JSON if it already exists.")
    return p


def main() -> None:
    args = build_parser().parse_args()
    output_json = args.output
    output_csv = output_json[:-5] + ".csv" if output_json.endswith(".json") else output_json + ".csv"

    products: list[dict] = []
    done_urls: set[str] = set()

    if args.resume and Path(output_json).exists():
        with open(output_json, "r", encoding="utf-8") as f:
            products = json.load(f)
        done_urls = {p.get("url") for p in products if p.get("url")}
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

        urls = discover_product_urls(page, args.max_products, args.delay)
        log.info("Found %d product URLs", len(urls))

        for i, url in enumerate(urls, start=1):
            if url in done_urls:
                log.info("[%d/%d] skip %s", i, len(urls), url)
                continue

            log.info("[%d/%d] %s", i, len(urls), url)
            product = scrape_product(page, url, args.delay)
            if product:
                products.append(product)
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
