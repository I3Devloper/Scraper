"""Layer 2: DuckDuckGo search for finding business website URLs.

Tries library first (fast HTTP), falls back to Playwright (reliable browser).
No API key required for either method.
"""
import asyncio
import re
import sys
import time
import random
from typing import Optional

from logging_config import get_logger

logger = get_logger("layer2_search")

SKIP_DOMAINS = [
    'yelp.com', 'mapquest.com', 'facebook.com', 'instagram.com',
    'yellowpages.com', 'manta.com', 'linkedin.com', 'bbb.org',
    'chamberofcommerce.com', 'superpages.com', 'merchantcircle.com',
    'citysearch.com', 'angi.com', 'thumbtack.com', 'bizjournals.com',
    'hotfrog.com', 'cylex.us.com', 'infobel.com', 'tupalo.com',
    'lafayettetravel.com', 'restaurantji.com', 'local.yahoo.com',
    'usarestaurants.info', 'findglocal.com', 'edan.io',
    'res-menu.net', 'cybo.com', 'menu-res.com', 'menupix.com',
    'goto-restaurants.com', 'hey-restaurants.com', 'allbiz.com',
    'mymenuweb.com',
    # Search engines / portal loops
    'google.com', 'duckduckgo.com', 'bing.com', 'yahoo.com',
    # New directory/aggregator sites
    'wheree.com', 'menu-world.com', 'menu-world.org',
    'restaurantguru.com', 'restaurantjump.com', 'restaurantnearme.com',
    'restaurant360.com', 'restaurant-near-me.com',
    # Delivery / ordering platforms
    'doordash.com', 'order.online', 'ubereats.com', 'grubhub.com',
    'seamless.com', 'postmates.com', 'menufy.com', 'ezcater.com',
    # Review / travel aggregators
    'tripadvisor.com', 'foursquare.com',
    # More directory/aggregator sites found in logs
    'macaronikid.com', 'zoominfo.com', 'groupon.com', 'opentable.com',
    'yellowbook.com', 'dexknows.com', 'local.com', 'whitepages.com',
    'zillow.com', 'trulia.com', 'realtor.com',
]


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
    """Find business website via DuckDuckGo library. Fast (<2s), no browser needed.

    Uses direct HTTP requests through the duckduckgo-search library.
    Checks ALL results (up to 5) and returns the best non-directory URL.
    """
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

    for query in queries:
        try:
            # Random delay before search to avoid 429
            await asyncio.sleep(random.uniform(1.0, 2.5))
            with DDGS() as ddgs:
                results = list(ddgs.text(query, max_results=5))

            # Score and rank all results — prefer business-like URLs
            candidates = []
            for r in results:
                url = r.get('href', '').strip().rstrip('/')
                if not url or not url.startswith('http'):
                    continue
                if _is_directory_site(url):
                    continue
                # Prefer URLs that look like the business name
                domain = _domain_from_url(url)
                title_words = title.lower().split()
                score = sum(1 for w in title_words if w in domain)
                candidates.append((score, url))

            if candidates:
                # Return the URL with the highest title-word match score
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


async def google_library_search(title: str, address: str, city_only: bool = False) -> Optional[str]:
    """Find business website via Google search (HTTP fallback)."""
    try:
        import httpx
        from bs4 import BeautifulSoup
    except ImportError:
        return None

    city = _extract_city(address)
    if city_only:
        city_part = f' {city}' if city else ''
        queries = [f'{title}{city_part} official website']
    else:
        address_part = f' {address}' if address and address.strip() else ''
        queries = [f'{title}{address_part} official website']

    try:
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            )
        }
        async with httpx.AsyncClient(headers=headers, timeout=10, follow_redirects=True) as client:
            for query in queries:
                # Random delay
                await asyncio.sleep(random.uniform(1.0, 2.0))
                resp = await client.get(
                    "https://www.google.com/search",
                    params={"q": query, "num": 10}
                )
                if resp.status_code != 200:
                    continue

                soup = BeautifulSoup(resp.text, "html.parser")
                for a in soup.find_all("a"):
                    href = a.get("href", "")
                    if href.startswith("/url?q="):
                        real_url = href.split("/url?q=")[1].split("&")[0]
                        if real_url.startswith("http") and not _is_directory_site(real_url):
                            return real_url
                    elif href.startswith("http") and not _is_directory_site(href):
                        return href
    except Exception as e:
        logger.warning(f"Google search failed for '{title}': {e}")
    return None


async def find_business_url(title: str, address: str) -> Optional[str]:
    """Layer 2: Find business website URL.

    Tries primary address-based search first across all providers.
    If no URL is found, falls back to city-only search as a separate step.
    """
    # ── Phase 1: Address-based Search ──
    url = await ddg_library_search(title, address, city_only=False)
    if url:
        return url

    url = await google_library_search(title, address, city_only=False)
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

        url = await google_library_search(title, address, city_only=True)
        if url:
            return url

        url = await playwright_ddg_search(title, address, city_only=True)
        if url:
            return url

    return None
