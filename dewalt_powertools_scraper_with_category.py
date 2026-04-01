#!/usr/bin/env python3
"""
DEWALT power tools scraper.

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
log = logging.getLogger("dewalt-scraper")

BASE_URL = "https://www.dewalt.de"
START_PATHS = ("/produkte/elektrowerkzeuge", "/produkte/outdoor")
SCROLL_DELAY = 0.7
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


def is_category_url(url: str) -> bool:
    p = urlparse(url)
    allowed_roots = ("/produkte/elektrowerkzeuge", "/produkte/outdoor")
    return (
        "dewalt.de" in p.netloc
        and any(p.path.startswith(root) for root in allowed_roots)
        and "/produkt/" not in p.path
        and not p.fragment
    )


def is_product_url(url: str) -> bool:
    p = urlparse(url)
    return "dewalt.de" in p.netloc and p.path.startswith("/produkt/")


def is_power_tool_page(page, url: str) -> bool:
    try:
        hrefs = page.eval_on_selector_all(
            "#block-duplo-theme-breadcrumbs a[href], nav[aria-labelledby='system-breadcrumb'] a[href], .breadcrumbs a[href]",
            "els => els.map(e => (e.getAttribute('href') || '').toLowerCase())",
        )
    except Exception:
        hrefs = []

    has_power_tools = any(h.startswith("/produkte/elektrowerkzeuge") for h in hrefs)
    has_hand_tools = any(h.startswith("/produkte/handwerkzeuge") for h in hrefs)
    has_accessories = any(h.startswith("/produkte/zubehoer") for h in hrefs)
    has_workspace = any(h.startswith("/produkte/arbeitsplatz") for h in hrefs)
    has_outdoor = any(h.startswith("/produkte/outdoor") for h in hrefs)

    if (has_power_tools or has_outdoor) and not (has_hand_tools or has_accessories or has_workspace):
        return True

    try:
        full_text = (page.evaluate("() => document.body.innerText") or "").lower()
    except Exception:
        full_text = ""

    if has_hand_tools or has_accessories or has_workspace:
        return False

    # If breadcrumb data is sparse, fall back to a conservative text heuristic:
    # keep clear power-tool pages, reject likely accessory pages.
    if "/produkt/" not in url.lower():
        return False

    positives = [
        "bohrschrauber",
        "schlagbohr",
        "bohrhammer",
        "schrauber",
        "schlagschrauber",
        "winkelschleifer",
        "schleifer",
        "fräse",
        "oberfräse",
        "hobel",
        "kreissäge",
        "stichsäge",
        "säbelsäge",
        "tauchsäge",
        "kettensäge",
        "nagler",
        "tacker",
        "kompressor",
        "vibrationsplatte",
        "rüttelplatte",
        "staubsauger",
        "staubabsaug",
        "multifunktionswerkzeug",
        "trennschleifer",
        "rasenmäher",
        "heckenschere",
        "laubbläser",
        "freischneider",
        "trimmer",
        "kettensäge",
        "hammer drill",
        "drill",
        "grinder",
        "saw",
        "lawn mower",
        "hedge trimmer",
        "blower",
    ]
    negatives = [
        "zubehör",
        "saegeblatt",
        "sägeblatt",
        "trennscheibe",
        "schleifpapier",
        "bohrer-set",
        "bit-set",
        "bitsatz",
        "gürtelclip",
        "adapter",
        "ersatzteil",
    ]
    has_positive = any(x in full_text for x in positives)
    has_negative = any(x in full_text for x in negatives)
    if has_negative and not has_positive:
        return False
    return True


def sanitize_specs(specs: dict[str, str]) -> dict[str, str]:
    cleaned: dict[str, str] = {}
    blocked_keys = {
        "sku",
        "model",
        "model number",
        "support",
        "reviews",
        "buy now",
    }
    for k, v in specs.items():
        key = str(k).strip()
        val = str(v).strip()
        if not key or not val:
            continue
        if len(key) > 160 or len(val) > 400:
            continue
        if key.lower() in blocked_keys:
            continue
        cleaned[key] = val
    return cleaned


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
        "button:has-text('Alle Cookies akzeptieren')",
        "button:has-text('Akzeptieren')",
    ]:
        try:
            btn = page.locator(sel).first
            if btn.count() and btn.is_visible():
                btn.click(timeout=1500)
                time.sleep(0.4)
                return
        except Exception:
            pass


def prepare_product_page(page) -> None:
    dismiss_cookie_banner(page)
    try:
        page.wait_for_selector("h1, [class*='product-title'], main", timeout=12000)
    except Exception:
        pass


def parse_key_value_lines(lines: list[str]) -> dict[str, str]:
    specs: dict[str, str] = {}
    for line in lines:
        line = line.strip()
        if not line or len(line) > 350:
            continue
        if ":" in line:
            left, right = line.split(":", 1)
            k, v = left.strip(), right.strip()
            if k and v and len(k) <= 160:
                specs[k] = v
    return specs


def specs_from_heading_block(page) -> dict[str, str]:
    js = """
    (titles) => {
      const out = {};
      const norm = (s) => (s || '').trim().toLowerCase();
      const titleSet = new Set(titles.map(t => t.toLowerCase()));

      const headings = Array.from(document.querySelectorAll('h1,h2,h3,h4,button,summary,[role="tab"]'));
      const h = headings.find(x => {
        const t = norm(x.textContent);
        if (!t) return false;
        for (const target of titleSet) {
          if (t === target || t.startsWith(target)) return true;
        }
        return false;
      });
      if (!h) return { out, lines: [] };

      try { h.click(); } catch (e) {}

      let el = h.nextElementSibling;
      const lines = [];

      while (el) {
        const tag = el.tagName;
        if (['H1','H2','H3','H4'].includes(tag)) break;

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

        const txt = (el.innerText || '').trim();
        if (txt) lines.push(...txt.split('\n').map(x => x.trim()).filter(Boolean));

        el = el.nextElementSibling;
      }

      return { out, lines };
    }
    """

    titles = [
        "Spezifikationen",
        "Technische Daten",
        "Technische Details",
        "Specifications",
        "Technical Specifications",
        "Technical Data",
    ]
    try:
      payload = page.evaluate(js, titles)
    except Exception:
      return {}

    out = payload.get("out", {}) if isinstance(payload, dict) else {}
    lines = payload.get("lines", []) if isinstance(payload, dict) else []
    if not out and lines:
        out = parse_key_value_lines(lines)
    return out


def specs_from_dom(page) -> dict[str, str]:
    specs: dict[str, str] = {}

    try:
        dts = page.eval_on_selector_all("dt", "els => els.map(e => e.innerText.trim())")
        dds = page.eval_on_selector_all("dd", "els => els.map(e => e.innerText.trim())")
        for k, v in zip(dts, dds):
            if k and v:
                specs[k] = v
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

    return specs


def specs_from_accordion(page) -> dict[str, str]:
    js = """
    () => {
      const out = {};
      const wanted = ['spezifikationen', 'technische daten', 'technische details', 'specifications', 'technical data'];
      const selectors = ['.coh-accordion-title', '[role="tab"]', 'button', 'summary', 'h2', 'h3', 'h4'];
      const nodes = Array.from(document.querySelectorAll(selectors.join(',')));

      function addKV(k, v) {
        if (!k || !v) return;
        const key = String(k).trim();
        const val = String(v).trim();
        if (!key || !val) return;
        out[key] = val;
      }

      function parseFrom(root) {
        if (!root) return;
        const dts = Array.from(root.querySelectorAll('dt'));
        const dds = Array.from(root.querySelectorAll('dd'));
        if (dts.length && dts.length === dds.length) {
          for (let i = 0; i < dts.length; i++) addKV(dts[i].innerText, dds[i].innerText);
        }

        const rows = Array.from(root.querySelectorAll('tr'));
        for (const r of rows) {
          const cells = Array.from(r.querySelectorAll('th,td')).map(c => c.innerText.trim()).filter(Boolean);
          if (cells.length === 2) addKV(cells[0], cells[1]);
        }

        const lines = (root.innerText || '').split('\\n').map(x => x.trim()).filter(Boolean);
        for (const ln of lines) {
          if (ln.includes(':')) {
            const idx = ln.indexOf(':');
            addKV(ln.slice(0, idx), ln.slice(idx + 1));
          }
        }
      }

      for (const n of nodes) {
        const txt = (n.textContent || '').trim().toLowerCase();
        if (!txt) continue;
        if (!wanted.some(w => txt === w || txt.includes(w))) continue;

        try { n.click(); } catch (e) {}

        const controls = n.getAttribute('aria-controls');
        if (controls) parseFrom(document.getElementById(controls));
        parseFrom(n.nextElementSibling);
        parseFrom(n.parentElement ? n.parentElement.nextElementSibling : null);
        parseFrom(n.closest('.coh-accordion-item, .coh-container, section, article'));
      }
      return out;
    }
    """
    try:
        payload = page.evaluate(js)
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def specs_from_text(full_text: str) -> dict[str, str]:
    if not full_text:
        return {}

    m = re.search(
        r"(?:^|\n)(Spezifikationen|Technische Daten|Technische Details|Specifications|Technical Specifications|Technical Data)\s*\n(.+)",
        full_text,
        re.IGNORECASE | re.DOTALL,
    )
    if not m:
        return {}

    block = m.group(2)
    stop_match = re.search(r"\n(?:Unterst[üu]tzung|Support|Related Products|FAQs?|Reviews?)\b", block, re.IGNORECASE)
    if stop_match:
        block = block[:stop_match.start()]

    lines = [ln.strip() for ln in block.split("\n") if ln.strip()]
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


def extract_sku(url: str, full_text: str) -> str | None:
    m = re.search(r"/produkt/([^/]+)/", url, re.IGNORECASE)
    if m:
        return m.group(1).upper()

    for pattern in [
        r"\b(?:SKU|Model(?:\s*Number)?|CAT\s*NO\.?)[^A-Z0-9]{0,8}([A-Z0-9\-]{3,})\b",
    ]:
        x = re.search(pattern, full_text or "", re.IGNORECASE)
        if x:
            return x.group(1).upper()

    return None


def extract_category_from_breadcrumb(page) -> str | None:
    try:
        rows = page.eval_on_selector_all(
            "#block-duplo-theme-breadcrumbs a[href], nav[aria-labelledby='system-breadcrumb'] a[href], .breadcrumbs a[href]",
            "els => els.map(e => ({href: (e.getAttribute('href') || '').toLowerCase(), text: (e.textContent || '').trim()}))",
        )
    except Exception:
        return None
    if not rows:
        return None

    allowed = ["/produkte/elektrowerkzeuge", "/produkte/outdoor"]
    candidates = [r for r in rows if r.get("href") and any(r["href"].startswith(a) for a in allowed)]
    if not candidates:
        return None
    candidates.sort(key=lambda x: len(x.get("href", "")), reverse=True)
    text = (candidates[0].get("text") or "").strip()
    return text or None


def scrape_product(page, url: str, delay: float) -> dict:
    result = {"url": url, "name": None, "sku": None, "category": None, "technical_data": {}, "error": None}
    try:
        ok = goto_with_retries(page, url, attempts=3, timeout_ms=35000)
        if not ok:
            result["error"] = "navigation failed"
            return result
        prepare_product_page(page)
        time.sleep(2)

        for _ in range(5):
            page.keyboard.press("End")
            time.sleep(delay)
        page.keyboard.press("Home")
        time.sleep(delay)

        if not is_power_tool_page(page, url):
            return {}

        name = text_or_none(page, ["h1", "[class*='product-title']", "[data-testid*='product-title']"])
        full_text = page.evaluate("() => document.body.innerText") or ""

        result["name"] = name
        result["sku"] = extract_sku(url, full_text)
        result["category"] = extract_category_from_breadcrumb(page)

        specs = specs_from_heading_block(page)
        if not specs:
            specs = specs_from_accordion(page)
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


def discover_product_urls_static(max_products: int | None) -> list[str]:
    """
    Fallback crawler using raw HTML fetches when Playwright category navigation is unstable.
    """
    queue = [urljoin(BASE_URL, p) for p in START_PATHS]
    seen: set[str] = set()
    products: list[str] = []
    target = (max_products * 50) if max_products else None

    while queue:
        if target and len(products) >= target:
            break
        cat_url = queue.pop(0)
        if cat_url in seen:
            continue
        seen.add(cat_url)
        try:
            html = fetch_text(cat_url, timeout=35)
        except Exception as exc:
            log.warning("  static crawl warning: %s", exc)
            continue

        hrefs = re.findall(r'href=["\\\']([^"\\\']+)["\\\']', html, flags=re.IGNORECASE)
        links = [urljoin(BASE_URL, h.split("?")[0]) for h in hrefs]
        new_cats = [u for u in links if is_category_url(u) and u not in seen and u not in queue]
        new_products = [u for u in links if is_product_url(u) and u not in products]

        queue.extend(new_cats)
        products.extend(new_products)
        log.info("  -> [static] %d subcategories, %d products (total %d)", len(new_cats), len(new_products), len(products))

    def priority(u: str) -> tuple[int, str]:
        low = u.lower()
        accessory_markers = [
            "saegeblatt",
            "sägeblatt",
            "zubehoer",
            "zubehör",
            "adapter",
            "koffer",
            "akku",
            "ladegeraet",
            "ladegerät",
            "bohrer",
            "bit",
        ]
        return (1 if any(m in low for m in accessory_markers) else 0, u)

    products.sort(key=priority)
    return products[:target] if target else products


def discover_product_urls(page, max_products: int | None, delay: float) -> list[str]:
    queue = [urljoin(BASE_URL, p) for p in START_PATHS]
    seen: set[str] = set()
    products: list[str] = []
    target = (max_products * 50) if max_products else None

    while queue:
        if target and len(products) >= target:
            break

        cat_url = queue.pop(0)
        if cat_url in seen:
            continue
        seen.add(cat_url)

        log.info("Category: %s", cat_url)
        try:
            goto_with_retries(page, cat_url, attempts=3, timeout_ms=50000)
            time.sleep(1.7)
            for _ in range(4):
                page.keyboard.press("End")
                time.sleep(delay)

            links = page.eval_on_selector_all("a[href]", "els => [...new Set(els.map(e => e.href))]")
            new_cats = [u for u in links if is_category_url(u) and u not in seen]
            new_products = [u.split("?")[0] for u in links if is_product_url(u) and u.split("?")[0] not in products]

            queue.extend(new_cats)
            products.extend(new_products)
            log.info("  -> %d subcategories, %d products (total %d)", len(new_cats), len(new_products), len(products))
        except Exception as exc:
            log.warning("  crawl warning: %s", exc)

    if not products:
        log.info("Playwright category crawl returned 0 products. Falling back to static HTML crawl.")
        products = discover_product_urls_static(max_products)

    return products[:target] if target else products


def save_json(items: list[dict], path: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(items, f, indent=2, ensure_ascii=False)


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
    p = argparse.ArgumentParser(description="Scrape all DEWALT Germany power tools (SKU + technical data).")
    p.add_argument("--max-products", type=int, default=None)
    p.add_argument("--output", default="dewalt_powertools_with_category.json")
    p.add_argument("--headed", action="store_true")
    p.add_argument("--delay", type=float, default=SCROLL_DELAY)
    p.add_argument("--resume", action="store_true")
    args = p.parse_args()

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

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            headless=not args.headed,
            args=[
                "--disable-http2",
                "--disable-blink-features=AutomationControlled",
                "--disable-dev-shm-usage",
            ],
        )
        context = browser.new_context(
            viewport={"width": 1366, "height": 920},
            locale="de-DE",
            timezone_id="Europe/Berlin",
            user_agent=REQUEST_HEADERS["User-Agent"],
        )
        page = context.new_page()
        page.set_default_timeout(25000)
        page.set_default_navigation_timeout(35000)
        page.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")

        # DeWalt DE category pages can intermittently fail under browser automation.
        # Use static HTML crawling for URL discovery, then scrape product pages with Playwright.
        urls = discover_product_urls_static(args.max_products)
        log.info("Found %d product URLs", len(urls))

        for i, url in enumerate(urls, start=1):
            if url in done:
                log.info("[%d/%d] skip %s", i, len(urls), url)
                continue

            log.info("[%d/%d] %s", i, len(urls), url)
            row = scrape_product(page, url, args.delay)
            done.add(url)
            if not row:
                continue
            if row.get("error"):
                log.warning("skip due to product error: %s", row["error"])
                continue
            items.append(row)

            if i % 10 == 0:
                save_json(items, out_json)
                save_csv(items, out_csv)

        browser.close()

    save_json(items, out_json)
    save_csv(items, out_csv)
    log.info("Done. Saved %d products", len(items))


if __name__ == "__main__":
    main()
