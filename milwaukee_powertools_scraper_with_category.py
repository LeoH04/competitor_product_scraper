#!/usr/bin/env python3
"""
Milwaukee power tools scraper.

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

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("milwaukee-scraper")

BASE_URL = "https://de.milwaukeetool.eu"
START_PATHS = (
    "/de-de/akku-werkzeuge/",
    "/de-de/akkus-ladegerate-generatoren/",
    "/de-de/akku-gartengerate/",
    "/de-de/messgerate/",
    "/de-de/baustellenreinigung/",
)
SCROLL_DELAY = 0.7
CATEGORY_LABELS = {
    "/de-de/akku-werkzeuge/": "Akku-Werkzeuge",
    "/de-de/akkus-ladegerate-generatoren/": "Akkus, Ladegeräte und Generatoren",
    "/de-de/akku-gartengeraete/": "Akku-Gartengeräte",
    "/de-de/messgeraete/": "Messgeräte",
    "/de-de/baustellenreinigung/": "Baustellenreinigung",
}
ALLOWED_CATEGORY_ROOTS = START_PATHS
BLOCKED_PATH_PARTS = (
    "/zubehor/",
    "/zubehör/",
    "/accessories/",
    "/hand-tools/",
    "/handwerkzeuge/",
    "/arbeitskleidung/",
    "/aufbewahrung/",
    "/persoenliche-schutzausruestung/",
    "/persönliche-schutzausrüstung/",
    "/messwerkzeuge/",
    "/lighting/",
)


def _is_milwaukee(url: str) -> bool:
    return "milwaukeetool.eu" in urlparse(url).netloc


def _blocked_path(path: str) -> bool:
    p = f"/{path.strip('/').lower()}/"
    return any(part in p for part in BLOCKED_PATH_PARTS)


def is_category_url(url: str) -> bool:
    if not _is_milwaukee(url):
        return False
    p = urlparse(url)
    path = p.path.lower()
    if _blocked_path(path):
        return False
    if is_product_url(url):
        return False
    return any(path.startswith(root) for root in ALLOWED_CATEGORY_ROOTS)


def is_product_url(url: str) -> bool:
    if not _is_milwaukee(url):
        return False
    p = urlparse(url)
    path = p.path.strip("/")
    lower = p.path.lower()
    if _blocked_path(lower):
        return False

    seg = [s for s in path.split("/") if s]
    # Typical DE product URL: /de-de/m18-force-logic-akku-presswerkzeug/m18-hcct/
    if len(seg) >= 3 and seg[0].lower() == "de-de":
        top = seg[1].lower()
        blocked_top = {
            "akku-werkzeuge",
            "gewerke",
            "zubehor",
            "zubehör",
            "service",
            "support",
            "header",
            "footer",
            "news-wissen",
            "akkus-ladegerate-generatoren",
            "akku-gartengerate",
            "messgerate",
            "baustellenreinigung",
        }
        if top in blocked_top:
            return False
        model = seg[-1].lower()
        has_digit = bool(re.search(r"\d", model))
        has_alpha = bool(re.search(r"[a-z]", model))
        if has_digit and has_alpha:
            return True
    return False


def canonical_product_url(url: str) -> str:
    clean = url.split("?")[0].split("#")[0]
    if clean.endswith("/") and len(urlparse(clean).path) > 1:
        return clean[:-1]
    return clean


def is_power_tool_page(page) -> bool:
    # Primary check: product metadata on the German site.
    try:
        raw = page.eval_on_selector("#salesforce_metadata", "el => el ? el.textContent : ''")
        if raw:
            meta = json.loads(raw)
            if meta.get("type") == "Product":
                return True
    except Exception:
        pass

    try:
        hrefs = page.eval_on_selector_all(
            "a[href]",
            "els => els.map(e => (e.getAttribute('href') || '').toLowerCase())",
        )
    except Exception:
        hrefs = []

    trail = " ".join(hrefs)
    if any(root in trail for root in ALLOWED_CATEGORY_ROOTS):
        blocked = [
            "/accessories",
            "/hand-tools",
            "/storage-solutions",
            "/safety-solutions",
            "/lighting",
            "/zubehor",
            "/zubehör",
        ]
        if not any(b in trail for b in blocked):
            return True

    try:
        txt = (page.evaluate("() => document.body.innerText") or "").lower()
    except Exception:
        return False
    if "zubeh" in txt:
        return False
    return "spezifikationen" in txt or "technische daten" in txt


def sanitize_specs(specs: dict[str, str]) -> dict[str, str]:
    cleaned: dict[str, str] = {}
    blocked_keys = {"sku", "model", "reviews", "support", "where to buy", "contact us"}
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


def parse_key_value_lines(lines: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in lines:
        line = line.strip()
        if not line or len(line) > 350:
            continue
        if ":" in line:
            a, b = line.split(":", 1)
            k, v = a.strip(), b.strip()
            if k and v and len(k) <= 160:
                out[k] = v
    return out


def specs_from_heading_block(page) -> dict[str, str]:
    js = """
    (titles) => {
      const out = {};
      const titleSet = new Set(titles.map(x => x.toLowerCase()));
      const norm = (s) => (s || '').trim().toLowerCase();

      const headings = Array.from(document.querySelectorAll('h1,h2,h3,h4,button,summary,[role="tab"]'));
      const h = headings.find(x => {
        const t = norm(x.textContent);
        if (!t) return false;
        for (const s of titleSet) {
          if (t === s || t.startsWith(s)) return true;
        }
        return false;
      });
      if (!h) return { out, lines: [] };

      try { h.click(); } catch (e) {}

      const lines = [];
      let el = h.nextElementSibling;
      while (el) {
        if (['H1','H2','H3','H4'].includes(el.tagName)) break;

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
        for (const row of rows) {
          const cells = Array.from(row.querySelectorAll('th,td')).map(c => c.innerText.trim()).filter(Boolean);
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
        "Technische Spezifikationen",
        "Specifications",
        "Technical Specifications",
        "Tech Specs",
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
        r"(?:^|\n)(Spezifikationen|Technische Daten|Technische Spezifikationen|Specifications|Technical Specifications|Tech Specs|Technical Data)\s*\n(.+)",
        full_text,
        re.IGNORECASE | re.DOTALL,
    )
    if not m:
        return {}

    block = m.group(2)
    stop = re.search(
        r"\n(?:Support|Related Products|Manuals|Downloads|Reviews?|Zubehör|Dokumente|Service)\b",
        block,
        re.IGNORECASE,
    )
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


def specs_from_relay_component(page) -> dict[str, str]:
    js = r"""
    () => {
      const out = {};
      const asText = (x) => (x === null || x === undefined) ? '' : String(x).trim();
      const add = (k, v) => {
        const key = asText(k);
        const val = asText(v);
        if (!key || !val) return;
        if (key.length > 160 || val.length > 400) return;
        out[key] = val;
      };

      let relayRaw = '';
      const relayNode = document.querySelector('#relay');
      if (relayNode) relayRaw = relayNode.textContent || '';
      if (!relayRaw) return out;
      relayRaw = relayRaw.trim();
      if (relayRaw.startsWith('window.Relay')) {
        const idx = relayRaw.indexOf('=');
        if (idx >= 0) relayRaw = relayRaw.slice(idx + 1).trim();
      }
      if (relayRaw.endsWith(';')) relayRaw = relayRaw.slice(0, -1).trim();

      let relay;
      try { relay = JSON.parse(relayRaw); } catch (e) { return out; }
      const comps = Array.isArray(relay.components) ? relay.components : [];

      const specComp = comps.find(c => (c && c.name === 'ProductSpecifications')) || null;
      if (!specComp) return out;

      let props = specComp.props;
      if (typeof props === 'string') {
        try { props = JSON.parse(props); } catch (e) { props = null; }
      }
      if (!props || typeof props !== 'object') return out;

      const seen = new WeakSet();
      const walk = (node, keyHint = '') => {
        if (!node) return;
        if (typeof node === 'string' || typeof node === 'number' || typeof node === 'boolean') return;
        if (typeof node !== 'object') return;
        if (seen.has(node)) return;
        seen.add(node);

        if (Array.isArray(node)) {
          for (const item of node) walk(item, keyHint);
          return;
        }

        const lowerKeys = Object.keys(node).map(k => k.toLowerCase());
        const specish =
          keyHint.includes('spec') ||
          keyHint.includes('spez') ||
          lowerKeys.some(k => k.includes('spec') || k.includes('spez'));

        const keyCandidates = ['name', 'label', 'title', 'key', 'displayname', 'specificationname'];
        const valCandidates = ['value', 'text', 'description', 'displayvalue', 'specificationvalue'];

        const k = keyCandidates.map(x => node[x]).find(v => asText(v));
        const v = valCandidates.map(x => node[x]).find(vv => asText(vv));
        if (specish && k && v) add(k, v);

        // Common variant shape: { title: "...", values: [{ value: "..." }] }
        if (specish && node.title && Array.isArray(node.values) && node.values.length) {
          const vals = node.values
            .map(vv => (vv && typeof vv === 'object' ? (vv.value ?? vv.text ?? '') : vv))
            .map(asText)
            .filter(Boolean);
          if (vals.length) add(node.title, vals.join(" | "));
        }

        for (const [k2, v2] of Object.entries(node)) {
          walk(v2, String(k2).toLowerCase());
        }
      };

      walk(props, 'productspecifications');
      return out;
    }
    """
    try:
        payload = page.evaluate(js)
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def specs_from_spezifikationen_tabs(page) -> dict[str, str]:
    # Dismiss cookie popup when present so tab clicks are not blocked.
    for sel in ["#cookie-onetrust-accept-all", "button:has-text('Alle Cookies akzeptieren')"]:
        try:
            btn = page.locator(sel).first
            if btn.count() and btn.is_visible():
                btn.click(timeout=1500)
                time.sleep(0.5)
                break
        except Exception:
            pass

    # Milwaukee DE uses an accordion section with id="spezifikationen".
    tab_selectors = [
        "section#spezifikationen [class*='LazyProductDetailsSectionstyles__HeaderInner']",
        "section#spezifikationen [class*='LazyProductDetailsSectionstyles__Toggle']",
        "section#spezifikationen h3:has-text('Spezifikationen')",
        "button:has-text('Spezifikationen')",
        "[role='tab']:has-text('Spezifikationen')",
    ]
    for sel in tab_selectors:
        try:
            tab = page.locator(sel).first
            if tab.count() and tab.is_visible():
                tab.scroll_into_view_if_needed()
                tab.click(timeout=2500)
                time.sleep(1.5)
                break
        except Exception:
            pass

    js_rows = """
    () => {
      const out = {};
      const isVisible = (el) => {
        if (!el) return false;
        const s = window.getComputedStyle(el);
        return s && s.visibility !== 'hidden' && s.display !== 'none' && el.offsetParent !== null;
      };
      const section = document.querySelector('section#spezifikationen');
      if (!section || !isVisible(section)) return out;
      const rows = Array.from(section.querySelectorAll('[class*="ProductSpecificationsstyles__Row"]'))
        .filter(isVisible);
      for (const r of rows) {
        const keyEl = r.querySelector('[class*="RowTitle"]');
        const valEl = r.querySelector('[class*="RowValue"]');
        const k = (keyEl?.textContent || '').trim();
        const v = (valEl?.textContent || '').trim();
        if (k && v) out[k] = v;
      }
      return out;
    }
    """

    specs: dict[str, str] = {}
    try:
        section = page.locator("section#spezifikationen").first
        if not section.count():
            return {}
        section.scroll_into_view_if_needed()
        time.sleep(0.8)

        # Ensure section is expanded and lazy content has loaded.
        for _ in range(4):
            headers = page.locator("section#spezifikationen [class*='ProductSpecificationsstyles__HeaderRow']")
            if headers.count() > 0:
                break
            for sel in [
                "section#spezifikationen [class*='LazyProductDetailsSectionstyles__HeaderInner']",
                "section#spezifikationen [class*='LazyProductDetailsSectionstyles__Toggle']",
                "section#spezifikationen h3:has-text('Spezifikationen')",
            ]:
                try:
                    el = page.locator(sel).first
                    if el.count() and el.is_visible():
                        el.click(timeout=2500)
                        time.sleep(1.0)
                        break
                except Exception:
                    pass
            time.sleep(1.0)

        # Click every tab/group under Spezifikationen and collect visible rows each time.
        headers = page.locator("section#spezifikationen [class*='ProductSpecificationsstyles__HeaderRow']")
        header_count = headers.count()
        for i in range(header_count):
            try:
                h = headers.nth(i)
                if h.is_visible():
                    h.click(timeout=2500)
                    try:
                        page.wait_for_function(
                            "() => document.querySelectorAll(\"section#spezifikationen [class*='ProductSpecificationsstyles__Row']\").length > 0",
                            timeout=4500,
                        )
                    except Exception:
                        pass
                    time.sleep(0.8)
            except Exception:
                pass

            try:
                payload = page.evaluate(js_rows)
                if isinstance(payload, dict):
                    specs.update(payload)
            except Exception:
                pass

        # One extra capture in case rows are already expanded initially.
        try:
            payload = page.evaluate(js_rows)
            if isinstance(payload, dict):
                specs.update(payload)
        except Exception:
            pass
    except Exception:
        return {}

    return specs


def extract_sku(url: str, text: str, metadata: dict | None = None) -> str | None:
    metadata = metadata or {}
    attrs = metadata.get("attributes", {}) if isinstance(metadata, dict) else {}
    for candidate in [attrs.get("articleNumber"), attrs.get("sku"), metadata.get("sku"), metadata.get("articleNumber")]:
        if candidate:
            return str(candidate).strip().upper()

    for p in [r"/products/details/[^/]+/(\d{3,}-\d{2,})", r"/(\d{3,}-\d{2,})$"]:
        m = re.search(p, url, re.IGNORECASE)
        if m:
            return m.group(1).upper()

    m = re.search(r"\b(?:SKU|Model(?:\s*Number)?|Cat\.?\s*No\.?)[^A-Z0-9]{0,8}([A-Z0-9\-]{3,})\b", text or "", re.IGNORECASE)
    if m:
        return m.group(1).upper()

    return None


def extract_category_from_breadcrumb(page) -> str | None:
    # Prefer visible localized breadcrumb text on German pages.
    try:
        rows = page.eval_on_selector_all(
            "nav[aria-label*='breadcrumb' i] a[href], .breadcrumb a[href]",
            "els => els.map(e => ({href: (e.getAttribute('href') || '').toLowerCase(), text: (e.textContent || '').trim()}))",
        )
    except Exception:
        return None
    if not rows:
        return None
    roots = ["/de-de/akku-werkzeuge/", "/de-de/akkus-ladegerate-generatoren/", "/de-de/akku-gartengerate/", "/de-de/messgerate/", "/de-de/baustellenreinigung/"]
    candidates = [r for r in rows if r.get("href") and any(r["href"].startswith(root) for root in roots)]
    if candidates:
        candidates.sort(key=lambda x: len(x.get("href", "")), reverse=True)
        txt = (candidates[0].get("text") or "").strip()
        if txt and not txt.lower().startswith("zurück"):
            return txt

    # Fallback to embedded metadata (often English).
    try:
        raw = page.eval_on_selector("#salesforce_metadata", "el => el ? el.textContent : ''")
        if raw:
            meta = json.loads(raw)
            related = meta.get("relatedCategoryIds") or []
            if isinstance(related, list) and related:
                last = str(related[-1]).strip()
                if last:
                    return last.split("|")[-1].strip() or last
    except Exception:
        pass
    return None


def extract_product_category_from_url(url: str) -> str | None:
    p = urlparse(url)
    seg = [s for s in p.path.strip("/").lower().split("/") if s]
    if len(seg) < 3 or seg[0] != "de-de":
        return None

    slug = seg[1]
    tokens = [t for t in slug.split("-") if t]
    if not tokens:
        return None

    # Drop common platform/marketing prefixes.
    drop_prefix = {
        "m12",
        "m18",
        "m28",
        "mx",
        "fuel",
        "one",
        "key",
        "onekey",
        "surge",
        "brushless",
        "packout",
        "force",
        "logic",
    }
    while tokens and (tokens[0] in drop_prefix or re.match(r"^m\d+[a-z]*$", tokens[0])):
        tokens.pop(0)

    if not tokens:
        return None

    # Prefer specific "akku-..." category segments when present.
    stop_tokens = {"fur", "fuer", "mit", "und", "oder"}
    cat_tokens: list[str] = []
    if "akku" in tokens:
        start = tokens.index("akku")
        for t in tokens[start:]:
            if t in stop_tokens:
                break
            if re.search(r"\d", t):
                break
            cat_tokens.append(t)
    else:
        for t in tokens:
            if t in stop_tokens:
                break
            if re.search(r"\d", t):
                break
            cat_tokens.append(t)

    if not cat_tokens:
        return None

    return "-".join(x.capitalize() for x in cat_tokens)


def scrape_product(page, url: str, delay: float, discovered_category: str | None = None) -> dict:
    result = {"url": url, "name": None, "sku": None, "category": None, "technical_data": {}, "error": None}
    try:
        page.goto(url, timeout=50000, wait_until="domcontentloaded")
        time.sleep(2)

        for _ in range(5):
            page.keyboard.press("End")
            time.sleep(delay)
        page.keyboard.press("Home")
        time.sleep(delay)

        if not is_power_tool_page(page):
            return {}

        metadata: dict = {}
        try:
            raw = page.eval_on_selector("#salesforce_metadata", "el => el ? el.textContent : ''")
            if raw:
                metadata = json.loads(raw)
        except Exception:
            metadata = {}

        name = text_or_none(page, ["h1", "[class*='product-title']", "[data-testid*='product-title']"]) or None
        full_text = page.evaluate("() => document.body.innerText") or ""
        if not name:
            attrs = metadata.get("attributes", {}) if isinstance(metadata, dict) else {}
            name = attrs.get("name") or metadata.get("name")

        result["name"] = name
        result["sku"] = extract_sku(url, full_text, metadata=metadata)
        result["category"] = extract_product_category_from_url(url) or discovered_category
        if not result["category"]:
            dom_category = extract_category_from_breadcrumb(page)
            if dom_category:
                result["category"] = dom_category

        specs = specs_from_spezifikationen_tabs(page)
        if not specs:
            specs = specs_from_heading_block(page)
        if not specs:
            specs = specs_from_dom(page)
        if not specs:
            specs = specs_from_relay_component(page)
        if not specs:
            specs = specs_from_text(full_text)
        if not specs:
            specs = specs_from_json_ld(page)

        result["technical_data"] = sanitize_specs(specs)
    except Exception as exc:
        result["error"] = str(exc)

    log.info("%s [%s] -> %d spec fields", result.get("name") or "?", result.get("sku") or "?", len(result["technical_data"]))
    return result


def discover_product_urls(page, max_products: int | None, delay: float) -> list[tuple[str, str | None]]:
    queue = [urljoin(BASE_URL, p) for p in START_PATHS]
    seen: set[str] = set()
    products: list[tuple[str, str | None]] = []
    product_set: set[str] = set()

    while queue:
        if max_products and len(products) >= max_products:
            break

        cat_url = queue.pop(0)
        if cat_url in seen:
            continue
        seen.add(cat_url)

        log.info("Category: %s", cat_url)
        try:
            page.goto(cat_url, timeout=45000, wait_until="domcontentloaded")
            time.sleep(2)
            for _ in range(5):
                page.keyboard.press("End")
                time.sleep(delay)

            links = page.eval_on_selector_all("a[href]", "els => [...new Set(els.map(e => e.href))]")

            new_cats = [u for u in links if is_category_url(u) and u not in seen and u not in queue]
            new_products: list[tuple[str, str | None]] = []
            for link in links:
                if is_product_url(link):
                    u = canonical_product_url(link)
                    if u not in product_set:
                        path = urlparse(cat_url).path.lower()
                        category = None
                        for root, label in CATEGORY_LABELS.items():
                            if path.startswith(root):
                                category = label
                                break
                        new_products.append((u, category))
                        product_set.add(u)

            queue.extend(new_cats)
            products.extend(new_products)
            log.info("  -> %d subcategories, %d products (total %d)", len(new_cats), len(new_products), len(products))
        except Exception as exc:
            log.warning("  crawl warning: %s", exc)

    return products[:max_products] if max_products else products


def save_json(items: list[dict], path: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=2)


def save_csv(items: list[dict], path: str) -> None:
    if not items:
        return

    keys: list[str] = []
    for item in items:
        for k in item.get("technical_data", {}):
            if k not in keys:
                keys.append(k)

    fields = ["url", "name", "sku", "category", "error"] + keys
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for item in items:
            row = {k: item.get(k) for k in ["url", "name", "sku", "category", "error"]}
            row.update(item.get("technical_data", {}))
            w.writerow(row)


def main() -> None:
    parser = argparse.ArgumentParser(description="Scrape Milwaukee power tools (SKU + technical data).")
    parser.add_argument("--max-products", type=int, default=None)
    parser.add_argument("--output", default="milwaukee_powertools_with_category.json")
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--delay", type=float, default=SCROLL_DELAY)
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

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=not args.headed)
        context = browser.new_context(viewport={"width": 1366, "height": 920})
        page = context.new_page()

        discovered = discover_product_urls(page, args.max_products, args.delay)
        log.info("Found %d product URLs", len(discovered))

        for i, pair in enumerate(discovered, start=1):
            url, discovered_category = pair
            if url in done:
                log.info("[%d/%d] skip %s", i, len(discovered), url)
                continue

            log.info("[%d/%d] %s", i, len(discovered), url)
            row = scrape_product(page, url, args.delay, discovered_category=discovered_category)
            done.add(url)
            if not row:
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
