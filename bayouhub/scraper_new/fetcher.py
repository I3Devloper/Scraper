import asyncio
import sys
import httpx
import random
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse

from logging_config import get_logger

logger = get_logger("fetcher")

from config import USER_AGENT, REQUEST_TIMEOUT, MAX_CONCURRENT_PAGES, MAX_PAGES_PER_SITE, SKIP_PATTERNS, HEADLESS_FIRST
from analytics import record_http_fetch

# ... (rest of the code remains similar but with added delays)
PRIORITY_KEYWORDS = {
    'about': 10, 'contact': 9, 'service': 8, 'product': 7,
    'team': 6, 'location': 5, 'hours': 5, 'gallery': 4,
    'review': 4, 'testimonial': 4, 'home': 3, 'index': 3,
}

CONTACT_PAGE_PATHS = [
    '/contact', '/contact-us', '/contact_us', '/reach-us',
    '/get-in-touch', '/about/contact', '/about-us/contact',
    '/support', '/help', '/locations', '/location',
    '/our-locations', '/find-us', '/directions',
]

HEADING_SELECTORS = 'h1, h2, h3, [class*="title"], [class*="heading"]'


def _link_priority(href: str, link_text: str) -> int:
    """Score a link by how important its content likely is."""
    combined = (href + ' ' + link_text).lower().strip()
    if not combined:
        return 1
    for kw, score in PRIORITY_KEYWORDS.items():
        if kw in combined:
            return score
    return 1


def should_skip(url: str) -> bool:
    url_lower = url.lower()
    return any(pattern in url_lower for pattern in SKIP_PATTERNS)


def is_same_domain(url: str, base_domain: str) -> bool:
    return urlparse(url).netloc == base_domain


def _generate_url_variations(url: str) -> list:
    """Generate URL variations for retry (http/https, www/non-www)."""
    parsed = urlparse(url)
    if not parsed.scheme or not parsed.netloc:
        return [url]

    variations = []
    schemes = ['https', 'http']
    base_netloc = parsed.netloc.lower().replace('www.', '')

    for scheme in schemes:
        variations.append(f"{scheme}://{base_netloc}{parsed.path}")
        if not base_netloc.startswith('www.'):
            variations.append(f"{scheme}://www.{base_netloc}{parsed.path}")

    # Deduplicate while preserving order; ensure original is first
    seen = set()
    result = []
    for v in variations:
        if v not in seen:
            seen.add(v)
            result.append(v)
    if url in seen:
        result = [url] + [v for v in result if v != url]
    else:
        result.insert(0, url)
    return result


async def fetch_page(client: httpx.AsyncClient, url: str) -> tuple:
    success = False
    ssl_failed = False
    variations = _generate_url_variations(url)
    
    # Random jittered delay before starting any fetch to avoid burst blocks
    await asyncio.sleep(random.uniform(0.5, 1.5))

    for attempt_url in variations:
        try:
            # Small delay between variations
            if attempt_url != variations[0]:
                await asyncio.sleep(random.uniform(0.2, 0.5))
                
            response = await client.get(attempt_url, follow_redirects=True, timeout=REQUEST_TIMEOUT)
            if response.status_code == 200:
                success = True
                return (str(response.url), response.text)
            elif response.status_code == 429:
                logger.warning(f"Rate limited (429) for {attempt_url}. Waiting 5s...")
                await asyncio.sleep(5)
        except Exception as e:
            err_str = str(e).lower()
            is_ssl = 'ssl' in err_str or 'certificate' in err_str or 'sslv3' in err_str
            if is_ssl:
                ssl_failed = True
            logger.error(f"Error fetching {attempt_url}: {e}")

    # ── SSL fallback: retry with certificate verification disabled ──
    if ssl_failed:
        try:
            async with httpx.AsyncClient(verify=False, follow_redirects=True,
                                          headers={"User-Agent": client.headers.get("User-Agent", "")},
                                          timeout=REQUEST_TIMEOUT) as noverify_client:
                resp = await noverify_client.get(url, follow_redirects=True, timeout=REQUEST_TIMEOUT)
                if resp.status_code == 200:
                    success = True
                    logger.info(f"SSL skip succeeded for {url}")
                    return (str(resp.url), resp.text)
        except Exception as e:
            logger.error(f"SSL skip also failed for {url}: {e}")

    record_http_fetch(url, success)
    return (url, "")


async def discover_links(homepage_url: str) -> list:
    # Use a fresh client with slightly different headers for discovery
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.5",
        "Referer": "https://www.google.com/",
    }
    async with httpx.AsyncClient(headers=headers) as client:
        final_url, html = await fetch_page(client, homepage_url)
        if not html:
            return []

        base_domain = urlparse(final_url).netloc
        soup = BeautifulSoup(html, 'html.parser')
        links_with_priority = []

        for a in soup.find_all('a', href=True):
            href = a['href'].strip()
            if not href or href.startswith('#'):
                continue

            abs_url = urljoin(final_url, href)
            if not abs_url.startswith(('http://', 'https://')):
                continue

            if not is_same_domain(abs_url, base_domain):
                continue

            if should_skip(abs_url):
                continue

            cleaned_url = abs_url.split('#')[0]
            link_text = a.get_text(strip=True)
            priority = _link_priority(href, link_text)
            links_with_priority.append((priority, cleaned_url))

        # Sort by priority (highest first), deduplicate
        links_with_priority.sort(key=lambda x: x[0], reverse=True)
        seen = set()
        sorted_links = []
        for _, url in links_with_priority:
            if url not in seen:
                seen.add(url)
                sorted_links.append(url)

        # Always prepend contact-related pages (they may not be linked from homepage)
        contact_urls = []
        for path in CONTACT_PAGE_PATHS:
            candidate = urljoin(final_url, path)
            if candidate not in seen and candidate.startswith('http'):
                contact_urls.append(candidate)
                seen.add(candidate)

        if contact_urls:
            # Check which contact URLs actually exist (return 200)
            # Use smaller semaphore and sequential-ish check for contacts to avoid 429
            contact_semaphore = asyncio.Semaphore(2)
            async def _check_contact(c_url):
                async with contact_semaphore:
                    try:
                        # Random delay within semaphore
                        await asyncio.sleep(random.uniform(0.3, 0.8))
                        resp = await client.head(c_url, follow_redirects=True, timeout=8)
                        if resp.status_code == 200:
                            return c_url
                    except Exception:
                        pass
                    return None
            live_contacts = await asyncio.gather(*[_check_contact(c) for c in contact_urls])
            valid_contacts = [c for c in live_contacts if c is not None]

            # Prepend valid contact URLs to the crawl list (they get highest priority)
            result = valid_contacts + sorted_links
        else:
            result = sorted_links

        return result[:MAX_PAGES_PER_SITE]


async def fetch_all_pages(urls: list) -> dict:
    results = {}
    semaphore = asyncio.Semaphore(MAX_CONCURRENT_PAGES)

    async def fetch_with_semaphore(client, url):
        async with semaphore:
            # Random delay before each sub-page fetch
            await asyncio.sleep(random.uniform(0.5, 2.0))
            final_url, html = await fetch_page(client, url)
            if html:
                results[final_url] = html

    async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}) as client:
        tasks = [fetch_with_semaphore(client, url) for url in urls]
        await asyncio.gather(*tasks)

    return results


async def fetch_page_with_playwright(url: str, timeout_ms: int = 45000) -> tuple:
    """Fetch page using Playwright headless browser with enhanced stealth.

    Falls back to empty string if Playwright fails.
    Returns (final_url, html).
    """
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return (url, "")

    browser = None
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(
                headless=not HEADLESS_FIRST,
                args=[
                    '--disable-blink-features=AutomationControlled',
                    '--no-sandbox',
                    '--disable-setuid-sandbox',
                    '--disable-infobars',
                    '--window-size=1920,1080',
                    '--disable-web-security',
                    '--disable-features=IsolateOrigins,site-per-process'
                ]
            )
            # Randomize browser fingerprint slightly
            user_agents = [
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            ]
            context = await browser.new_context(
                user_agent=random.choice(user_agents),
                viewport={'width': random.randint(1280, 1920), 'height': random.randint(720, 1080)},
                locale='en-US',
                timezone_id='America/Chicago'
            )
            page = await context.new_page()
            
            # Enhanced stealth script
            await page.add_init_script("""
                Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
                Object.defineProperty(navigator, 'languages', { get: () => ['en-US', 'en'] });
                Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
                Object.defineProperty(navigator, 'hardwareConcurrency', { get: () => 8 });
                Object.defineProperty(navigator, 'deviceMemory', { get: () => 8 });
                window.chrome = { runtime: {} };
                const originalQuery = window.navigator.permissions.query;
                window.navigator.permissions.query = (parameters) => (
                    parameters.name === 'notifications' ?
                        Promise.resolve({ state: Notification.permission }) :
                        originalQuery(parameters)
                );
            """)

            # Randomize navigation delay
            await asyncio.sleep(random.uniform(1, 3))
            
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                # Extra wait for JS content
                await asyncio.sleep(random.uniform(3, 5))
                html = await page.content()
                final_url = str(page.url)
            except Exception as inner_e:
                logger.warning(f"Playwright timeout/error for {url}: {inner_e}")
                html = ""
                final_url = url
                
            await browser.close()
            browser = None
            return (final_url, html)
    except Exception as e:
        logger.error(f"Playwright setup failed for {url}: {e}")
    finally:
        if browser:
            try:
                await browser.close()
            except Exception:
                pass
    return (url, "")

