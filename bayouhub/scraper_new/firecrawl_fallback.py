import re
import sys
import time
from urllib.parse import urljoin

import httpx

from logging_config import get_logger

logger = get_logger("firecrawl")

from config import FIRECRAWL_BASE_URL, FIRECRAWL_API_KEY
from analytics import record_browser_run

SKIP_DOMAINS = [
    'yelp.com', 'mapquest.com', 'facebook.com', 'instagram.com',
    'yellowpages.com', 'manta.com', 'linkedin.com',
    'chamberofcommerce.com', 'bbb.org', 'superpages.com',
    'merchantcircle.com', 'citysearch.com', 'angi.com', 'thumbtack.com',
    'bizjournals.com', 'hotfrog.com', 'cylex.us.com', 'infobel.com',
    'tupalo.com', 'restaurantji.com', 'local.yahoo.com',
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
]


def _is_directory_site(url: str) -> bool:
    """Check if a URL belongs to a known directory/aggregator site.

    Uses exact domain matching (consistent with scraper.py).
    """
    try:
        from urllib.parse import urlparse as _urlparse
        parsed = _urlparse(url.lower())
        domain = parsed.netloc.lower().replace('www.', '')
    except Exception:
        try:
            domain = url.split('//')[1].split('/')[0].lower().replace('www.', '')
        except (IndexError, AttributeError):
            return True
    if not domain:
        return True
    for skip in SKIP_DOMAINS:
        if domain == skip or domain.endswith('.' + skip):
            return True
    return False


async def _firecrawl_search(query: str, limit: int = 5) -> list:
    """Call Firecrawl /v1/search and return list of result dicts."""
    headers = {"Content-Type": "application/json"}
    if FIRECRAWL_API_KEY:
        headers["Authorization"] = f"Bearer {FIRECRAWL_API_KEY}"

    payload = {"query": query, "limit": limit}
    url = urljoin(FIRECRAWL_BASE_URL, "/v1/search")

    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(url, json=payload, headers=headers)
        resp.raise_for_status()
        data = resp.json()

    if not data.get("success"):
        return []

    # Handle both v1 and v2 response shapes
    results = data.get("data", [])
    if isinstance(results, dict) and "results" in results:
        results = results["results"]
    elif isinstance(results, dict) and "web" in results:
        results = results["web"]
    return results


async def _firecrawl_scrape(target_url: str) -> dict:
    """Call Firecrawl /v1/scrape and return result dict."""
    headers = {"Content-Type": "application/json"}
    if FIRECRAWL_API_KEY:
        headers["Authorization"] = f"Bearer {FIRECRAWL_API_KEY}"

    payload = {
        "url": target_url,
        "formats": ["markdown"],
        "onlyMainContent": False,
    }
    url = urljoin(FIRECRAWL_BASE_URL, "/v1/scrape")

    async with httpx.AsyncClient(timeout=60.0) as client:
        resp = await client.post(url, json=payload, headers=headers)
        resp.raise_for_status()
        data = resp.json()

    if not data.get("success"):
        return {}

    return data.get("data", {})


_BAD_EXTENSIONS = {
    '.jpg', '.jpeg', '.png', '.gif', '.svg', '.webp',
    '.css', '.js', '.pdf', '.mp4', '.ico', '.bmp', '.tiff',
}


def _is_valid_email(candidate: str) -> bool:
    """Validate email candidate — block image filenames and fake TLDs."""
    if not candidate:
        return False

    lower = candidate.lower()

    # Block image/media extensions
    for ext in _BAD_EXTENSIONS:
        if lower.endswith(ext):
            return False

    # Must contain exactly one @
    if candidate.count('@') != 1:
        return False

    local, domain = candidate.rsplit('@', 1)

    # Domain must have at least one dot
    if '.' not in domain:
        return False

    # TLD must be alphabetic and >= 2 chars
    tld = domain.rsplit('.', 1)[-1]
    if not tld.isalpha() or len(tld) < 2:
        return False

    # Local part must not be empty
    if not local or local.startswith('.') or local.endswith('.'):
        return False

    return True


def _extract_email(text: str) -> str:
    """Extract the best email from markdown/text with strict validation.

    Tries multiple patterns:
      1. mailto: links
      2. Common obfuscation: [at], (at), @ replaced by words
      3. Labels like 'Email:', 'E-mail:', 'Contact us at'
      4. Standard email regex (validated)
    Returns 'N/A' if nothing found.
    """
    if not text:
        return 'N/A'

    # Pattern 1: mailto: links
    mailto_match = re.search(r'mailto:([\w.+-]+@[\w-]+\.[\w.-]+)', text, re.IGNORECASE)
    if mailto_match and _is_valid_email(mailto_match.group(1)):
        return mailto_match.group(1)

    # Pattern 2: Common obfuscation patterns
    obf_patterns = [
        r'([\w.+-]+)\s*\[at\]\s*([\w-]+\.[\w.-]+)',
        r'([\w.+-]+)\s*\(at\)\s*([\w-]+\.[\w.-]+)',
        r'([\w.+-]+)\s*at\s*([\w-]+\.[\w.-]+)',
    ]
    for pat in obf_patterns:
        match = re.search(pat, text, re.IGNORECASE)
        if match:
            candidate = f"{match.group(1)}@{match.group(2)}"
            if _is_valid_email(candidate):
                return candidate

    # Pattern 3: Labels like "Email: contact@business.com"
    label_match = re.search(
        r'(?:email|e-mail|contact us|contact)\s*[:\-]\s*([\w.+-]+@[\w-]+\.[\w.-]+)',
        text, re.IGNORECASE,
    )
    if label_match and _is_valid_email(label_match.group(1)):
        return label_match.group(1)

    # Pattern 4: Standard email regex — find all and pick first valid
    for std_match in re.finditer(r'[\w.+-]+@[\w-]+\.[\w.-]+', text):
        candidate = std_match.group(0)
        if _is_valid_email(candidate):
            return candidate

    return 'N/A'


async def find_url_and_scrape(title: str, address: str, stop_event=None) -> dict:
    """Public API: find business website and capture content via Firecrawl.

    Returns {url, email, page_content, short_description, long_description, address}.
    """
    # Check stop event before launching expensive operation
    if stop_event is not None and stop_event.is_set():
        return {
            'url': 'N/A', 'email': 'N/A', 'page_content': 'N/A',
            'short_description': 'N/A', 'long_description': 'N/A',
            'address': address or 'N/A',
        }

    start = time.time()
    success = False
    found_url = 'N/A'
    page_content = 'N/A'
    email = 'N/A'

    query = f'{title} {address} official website'.strip()

    try:
        # Step 1: Search
        search_results = await _firecrawl_search(query, limit=5)

        for result in search_results:
            # Handle different result shapes
            if isinstance(result, dict):
                candidate_url = (
                    result.get("url")
                    or result.get("href")
                    or result.get("sourceURL")
                    or ""
                )
            else:
                continue

            candidate_url = candidate_url.strip().rstrip('/')
            if not candidate_url or not candidate_url.startswith('http'):
                continue
            if _is_directory_site(candidate_url):
                continue

            found_url = candidate_url
            break

        # Step 2: Scrape
        if found_url != 'N/A':
            scrape_data = await _firecrawl_scrape(found_url)
            markdown = (
                scrape_data.get("markdown")
                or scrape_data.get("content")
                or ""
            )
            if markdown:
                page_content = markdown
                email = _extract_email(markdown)
                success = True

    except Exception as e:
        logger.error(f"Error: {e}")

    duration_ms = (time.time() - start) * 1000
    record_browser_run(title, success=success, steps=0, duration_ms=duration_ms)

    return {
        'url': found_url,
        'email': email,
        'page_content': page_content,
        'short_description': 'N/A',
        'long_description': 'N/A',
        'address': address or 'N/A',
    }
