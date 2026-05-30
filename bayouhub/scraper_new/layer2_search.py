"""Layer 2: DuckDuckGo search for finding business website URLs."""
import asyncio
import re
import sys
import time
import random
from typing import Optional

from logging_config import get_logger

logger = get_logger("layer2_search")

# Import shared skip-domains from config
try:
    from config import DIRECTORY_SKIP_DOMAINS as SKIP_DOMAINS
except ImportError:
    SKIP_DOMAINS = []


def _domain_from_url(url: str) -> str:
    """Extract the domain from a URL for comparison."""
    try:
        from urllib.parse import urlparse as _urlparse
        parsed = _urlparse(url.lower())
        return parsed.netloc.lower().replace('www.', '')
    except Exception:
        try:
            return url.split('//')[1].split('/')[0].lower().replace('www.', '')
        except (IndexError, AttributeError):
            return url.lower()


def _is_directory_site(url: str) -> bool:
    """Check if a URL belongs to a known directory/aggregator site.

    Uses exact domain matching (consistent with scraper.py).
    """
    domain = _domain_from_url(url)
    if not domain:
        return True
    for skip in SKIP_DOMAINS:
        if domain == skip or domain.endswith('.' + skip):
            return True
    return False


def _extract_city(address: str) -> str:
    """Extract 'City, ST' from a US address. Falls back to full address."""
    if not address:
        return ""
    parts = [p.strip() for p in address.split(",")]
    if len(parts) >= 2:
        # Last two parts are usually city, state
        city_state = ", ".join(parts[-2:])
        # Strip ZIP if present
        city_state = re.sub(r'\s+\d{5}(-\d{4})?$', '', city_state)
        return city_state
    return address


async def ddg_library_search(title: str, address: str, city_only: bool = False) -> Optional[str]:
    """Find business website via DuckDuckGo library. Fast (<2s), no browser needed."""
    try:
        from duckduckgo_search import DDGS
    except ImportError:
        logger.error("DuckDuckGo search library not found. Run: pip install duckduckgo-search")
        return None

    city = _extract_city(address)
    if city_only:
        city_part = f' {city}' if city else ''
        queries = [
            f'{title}{city_part} official website',
            f'{title}{city_part}',
        ]
    else:
        address_part = f' {address}' if address and address.strip() else ''
        queries = [
            f'{title}{address_part} official website',
            f'{title}{address_part}',
        ]

    loop = asyncio.get_event_loop()

    for query in queries:
        try:
            await asyncio.sleep(random.uniform(1.0, 2.5))

            def _search():
                with DDGS() as ddgs:
                    return list(ddgs.text(query, max_results=5))

            results = await loop.run_in_executor(None, _search)

            candidates = []
            for r in results:
                url = r.get('href', '').strip().rstrip('/')
                if not url or not url.startswith('http'):
                    continue
                if _is_directory_site(url):
                    continue
                domain = _domain_from_url(url)
                title_words = title.lower().split()
                score = sum(1 for w in title_words if w in domain)
                candidates.append((score, url))

            if candidates:
                candidates.sort(key=lambda x: x[0], reverse=True)
                return candidates[0][1]
        except Exception as e:
            logger.warning(f"DDG library search failed for '{title}': {e}")
            continue

    return None


async def playwright_ddg_search(title: str, address: str, city_only: bool = False) -> Optional[str]:
    """Find business website via Playwright + DuckDuckGo. Slower but reliable (~3-4s).

    Uses a headless Chromium browser to search DDG and extract the first
    non-directory result link.
    """
    from playwright.async_api import async_playwright

    city = _extract_city(address)
    if city_only:
        city_part = f' {city}' if city else ''
        queries = [f'{title}{city_part} official website']
    else:
        address_part = f' {address}' if address and address.strip() else ''
        queries = [f'{title}{address_part} official website']

    browser = None
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)

            for query in queries:
                page = await browser.new_page()
                await page.goto('https://duckduckgo.com/', wait_until='domcontentloaded')
                await page.fill('input[name="q"]', query)
                await page.press('input[name="q"]', 'Enter')
                await asyncio.sleep(2)

                links = await page.query_selector_all('[data-testid="result-title-a"]')
                for link in links[:5]:
                    url = await link.get_attribute('href')
                    if not url or not url.startswith('http'):
                        continue
                    if _is_directory_site(url):
                        continue
                    await browser.close()
                    browser = None
                    return url
                await page.close()

            await browser.close()
            browser = None
    except Exception as e:
        logger.warning(f"Playwright DDG search failed for '{title}': {e}")
        pass
    finally:
        if browser:
            try:
                await browser.close()
            except Exception:
                pass

    return None


async def find_business_url(title: str, address: str) -> Optional[str]:
    """Layer 2: Find business website URL via DuckDuckGo (library then Playwright fallback).

    Tries address-based search first, then city-only fallback.
    Google scraping removed — it is reliably blocked in production.
    """
    # ── Phase 1: Address-based Search ──
    url = await ddg_library_search(title, address, city_only=False)
    if url:
        return url

    url = await playwright_ddg_search(title, address, city_only=False)
    if url:
        return url

    # ── Phase 2: City-only Fallback Search ──
    city = _extract_city(address)
    if city and city.strip() and city != address:
        url = await ddg_library_search(title, address, city_only=True)
        if url:
            return url

        url = await playwright_ddg_search(title, address, city_only=True)
        if url:
            return url

    return None
