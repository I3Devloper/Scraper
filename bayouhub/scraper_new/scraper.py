import os
import csv
import sys
import asyncio
import json
import re
import random
from datetime import datetime

from logging_config import get_logger, log_business_event, setup_logging

logger = get_logger("scraper")

from config import (
    INPUT_CSV_PRIMARY, OUTPUT_CSV, FAILED_CSV, ERROR_RETRY_CSV,
    BATCH_LIMIT, MODELS, MAX_CRAWL_RETRIES,
    ENABLE_FIRECRAWL, SOCIALS_CSV,
)
from fetcher import discover_links, fetch_all_pages
from extractor import extract_all
from llm_client import summarize_pages, generate_descriptions, rotate_model, get_model_stats
from no_website_enricher import enrich_no_website
from layer2_search import find_business_url
from analytics import record_row_processed, record_no_website_enriched, start_session, end_session

# ── Session-level URL cache to avoid re-searching same business ──────────────
_url_cache = {}


def pick_best_email(page_data_list: list, fallback_email: str = 'N/A') -> str:
    if fallback_email and fallback_email != 'N/A':
        return fallback_email

    all_emails = []
    for page in page_data_list:
        all_emails.extend(page.get('emails', []))

    if not all_emails:
        return 'N/A'

    for email in all_emails:
        lower = email.lower()
        if any(kw in lower for kw in ['contact', 'info', 'hello', 'support', 'office']):
            return email

    return all_emails[0]


def pick_best_phone(page_data_list: list, fallback_phone: str = 'N/A') -> str:
    """Pick the best phone number from extracted page data. Prefers main contact numbers."""
    if fallback_phone and fallback_phone != 'N/A':
        return fallback_phone

    all_phones = []
    for page in page_data_list:
        all_phones.extend(page.get('phones', []))

    if not all_phones:
        return 'N/A'

    # Prefer phones appearing on contact/about pages (checked by page URL/title)
    # For now, return the first valid phone — dedup already done by extractor
    for phone in all_phones:
        digits = re.sub(r'\D', '', phone)
        if len(digits) >= 10:
            return phone

    return all_phones[0] if all_phones else 'N/A'


def pick_best_address(page_data_list: list, fallback_address: str = '') -> str:
    if fallback_address and fallback_address != 'N/A':
        return fallback_address

    for page in page_data_list:
        addr = page.get('address', '')
        if addr:
            return addr

    return 'N/A'


import threading
_socials_lock = threading.Lock()

def save_social_links(title: str, address: str, social_links: list):
    """Save extracted social media URLs to data/silver/socials.csv, preventing duplicates."""
    if not social_links:
        return

    platforms = {
        'Facebook': '',
        'Instagram': '',
        'Twitter': '',
        'LinkedIn': '',
        'YouTube': '',
        'TikTok': '',
        'Pinterest': ''
    }

    for url in social_links:
        url_lower = url.lower()
        if 'facebook.com' in url_lower:
            platforms['Facebook'] = url
        elif 'instagram.com' in url_lower:
            platforms['Instagram'] = url
        elif 'twitter.com' in url_lower or 'x.com' in url_lower:
            platforms['Twitter'] = url
        elif 'linkedin.com' in url_lower:
            platforms['LinkedIn'] = url
        elif 'youtube.com' in url_lower:
            platforms['YouTube'] = url
        elif 'tiktok.com' in url_lower:
            platforms['TikTok'] = url
        elif 'pinterest.com' in url_lower:
            platforms['Pinterest'] = url

    if not any(platforms.values()):
        return

    header = ['Listing Title', 'Listing Address', 'Facebook', 'Instagram', 'Twitter', 'LinkedIn', 'YouTube', 'TikTok', 'Pinterest']

    with _socials_lock:
        existing_rows = []
        updated = False

        if os.path.isfile(SOCIALS_CSV) and os.path.getsize(SOCIALS_CSV) > 0:
            try:
                with open(SOCIALS_CSV, 'r', newline='', encoding='utf-8') as f:
                    reader = csv.DictReader(f)
                    existing_rows = list(reader)
            except Exception as e:
                logger.error(f"Error reading socials.csv: {e}")

        # Check if the title + address already exists
        for row in existing_rows:
            r_title = row.get('Listing Title', '').strip().lower()
            r_addr = row.get('Listing Address', '').strip().lower()
            if r_title == title.strip().lower() and r_addr == address.strip().lower():
                for plat, val in platforms.items():
                    if val:
                        row[plat] = val
                updated = True
                break

        if not updated:
            new_row = {
                'Listing Title': title,
                'Listing Address': address,
                'Facebook': platforms['Facebook'],
                'Instagram': platforms['Instagram'],
                'Twitter': platforms['Twitter'],
                'LinkedIn': platforms['LinkedIn'],
                'YouTube': platforms['YouTube'],
                'TikTok': platforms['TikTok'],
                'Pinterest': platforms['Pinterest']
            }
            existing_rows.append(new_row)

        try:
            os.makedirs(os.path.dirname(SOCIALS_CSV), exist_ok=True)
            with open(SOCIALS_CSV, 'w', newline='', encoding='utf-8') as f:
                writer = csv.DictWriter(f, fieldnames=header)
                writer.writeheader()
                writer.writerows(existing_rows)
        except Exception as e:
            logger.error(f"Error writing socials.csv: {e}")


# =============================================================================
# URL VALIDATION
# =============================================================================

_DIRECTORY_DOMAINS = [
    'yellowpages.com', 'manta.com', 'bbb.org',
    'chamberofcommerce.com', 'superpages.com', 'merchantcircle.com',
    'citysearch.com', 'angi.com', 'thumbtack.com', 'bizjournals.com',
    'hotfrog.com', 'cylex.us.com', 'infobel.com', 'tupalo.com',
    'lafayettetravel.com', 'restaurantji.com', 'local.yahoo.com',
    'usarestaurants.info', 'findglocal.com', 'edan.io',
    'res-menu.net', 'cybo.com', 'menu-res.com', 'menupix.com',
    'goto-restaurants.com', 'hey-restaurants.com', 'allbiz.com',
    'mymenuweb.com', 'mapquest.com',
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

_SOCIAL_DOMAINS = [
    'facebook.com', 'instagram.com', 'twitter.com', 'x.com',
    'linkedin.com', 'tiktok.com', 'pinterest.com', 'youtube.com',
]


def _is_valid_business_url(url: str) -> bool:
    """Check if a URL looks like a real business website (not a directory or Yelp redirect)."""
    if not url or url.upper() in ('N/A', 'SCRAPE_FAILED', ''):
        return False
    url_lower = url.lower().strip()
    if not url_lower.startswith('http'):
        return False
    # Yelp redirect/ad URLs
    if 'yelp.com/adredir' in url_lower or 'yelp.com/biz/' in url_lower:
        return False
    # Directory / aggregator domains
    from urllib.parse import urlparse as _urlparse
    parsed = _urlparse(url_lower)
    netloc = parsed.netloc.lower().replace('www.', '')
    for skip_domain in _DIRECTORY_DOMAINS:
        if netloc == skip_domain or netloc.endswith('.' + skip_domain):
            return False
    # Social media pages are NOT official business websites —
    # treat as invalid so we search for the real website
    for social in _SOCIAL_DOMAINS:
        if netloc == social or netloc.endswith('.' + social):
            return False
    return True


def _strip_yelp_redirect(url: str) -> str:
    """Extract the real URL from a Yelp advertising redirect URL."""
    if not url:
        return ''
    import re as _re
    from urllib.parse import unquote as _unquote
    match = _re.search(r'url=([^&]+)', url)
    if match:
        return _unquote(match.group(1))
    return url




_EMAIL_RE = re.compile(
    r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$"
)
_URL_RE = re.compile(
    r"^https?://[^\s/$.?#].[^\s]*$", re.IGNORECASE
)


def sanitize_email(raw: str) -> str:
    """Validate and clean an email address. Returns 'N/A' if invalid."""
    if not raw or raw.upper() in ('N/A', 'SCRAPE_FAILED'):
        return raw
    # Some scrapers concatenate email + URL (e.g. email@domain.comwww.site.com)
    # Split on common URL prefixes and take the first valid email
    candidates = re.split(r'(https?://|www\.)', raw)
    for part in candidates:
        if not part or part.startswith('http') or part.startswith('www'):
            continue
        part = part.strip()
        if _EMAIL_RE.match(part):
            return part.lower()
    return 'N/A'


def sanitize_url(raw: str) -> str:
    """Validate and clean a URL. Returns 'N/A' if invalid."""
    if not raw or raw.upper() in ('N/A', 'SCRAPE_FAILED'):
        return raw
    raw = raw.strip()
    if _URL_RE.match(raw):
        return raw
    # Try adding https:// if missing
    if re.match(r"^www\.", raw, re.IGNORECASE):
        return "https://" + raw
    return 'N/A'


def _preserve_discovered_fields(original: dict, enriched: dict) -> dict:
    """Preserve URL and email from original result if enriched has N/A for them."""
    if not enriched:
        return original
    enriched = dict(enriched)
    for field in ('url', 'email'):
        val = enriched.get(field, 'N/A')
        orig_val = original.get(field, 'N/A') if original else 'N/A'
        if (not val or val.upper() in ('N/A', '')) and orig_val and orig_val.upper() not in ('N/A', ''):
            enriched[field] = orig_val
    return enriched


async def process_row_http(title: str, address: str, existing_url: str) -> dict:
    links = await discover_links(existing_url)
    if not links:
        # discover_links already tried all URL variations and failed —
        # don't waste time trying the same URLs again in fetch_all_pages.
        logger.warning(f"discover_links failed for {title} ({existing_url}) — skipping fetch_all_pages")
        pages_html = {}
    else:
        pages_html = await fetch_all_pages(links)

    if not pages_html:
        pages_html = {existing_url: ""}

    page_data_list = [extract_all(html, url) for url, html in pages_html.items()]

    # ── Playwright JS fallback: if total text is very short, re-render with browser ──
    total_text_len = sum(len(p.get('text', '')) for p in page_data_list)
    if total_text_len < 300:
        from fetcher import fetch_page_with_playwright
        try:
            pw_url, pw_html = await fetch_page_with_playwright(existing_url)
            if pw_html and len(pw_html) > len(pages_html.get(existing_url, "")):
                # Replace or add the Playwright-rendered page
                pages_html[pw_url] = pw_html
                page_data_list = [extract_all(html, url) for url, html in pages_html.items()]
        except Exception as e:
            logger.warning(f"Playwright fallback failed for {title}: {e}")

    summaries = summarize_pages(page_data_list)
    descriptions = generate_descriptions(title, address, summaries)

    best_email = pick_best_email(page_data_list)
    best_phone = pick_best_phone(page_data_list)
    best_address = pick_best_address(page_data_list, address)

    # Prefer JSON-LD URL over input URL if input URL is a known directory/Yelp redirect
    discovered_url = existing_url
    for page in page_data_list:
        jsonld_url = page.get('jsonld_url', '')
        if jsonld_url and _is_valid_business_url(jsonld_url):
            discovered_url = jsonld_url
            break
    if not _is_valid_business_url(discovered_url):
        discovered_url = existing_url

    # Save any extracted social media links
    all_socials = []
    for page in page_data_list:
        all_socials.extend(page.get('social', []))
    if all_socials:
        save_social_links(title, address, all_socials)

    return {
        'url': sanitize_url(discovered_url),
        'email': sanitize_email(best_email),
        'phone': best_phone,
        'address': best_address,
        'short_description': descriptions['short_description'],
        'long_description': descriptions['long_description'],
    }


# =============================================================================
# FIRECRAWL IMPLEMENTATION
# =============================================================================
async def process_row_browser(title: str, address: str, stop_event=None) -> dict:
    from firecrawl_fallback import find_url_and_scrape
    result = await find_url_and_scrape(title, address, stop_event=stop_event)
    
    page_content = result.get('page_content', '')
    found_url = result.get('url', '')
    if page_content and page_content != 'N/A' and found_url and found_url != 'N/A':
        from extractor import extract_social_links
        socials = extract_social_links(page_content, found_url)
        if socials:
            save_social_links(title, address, socials)

    return {
        'url': result['url'],
        'email': result['email'],
        'address': result['address'],
        'short_description': result['short_description'],
        'long_description': result['long_description'],
        'page_content': result.get('page_content', ''),
    }


def _write_scraper_state(state: dict):
    """Write lightweight state JSON for external dashboards."""
    state_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'scraper_state.json')
    try:
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump(state, f)
    except Exception as e:
        logger.error(f"Failed to write scraper state: {e}")


async def process_csv(
    csv_input_file: str,
    csv_output_file: str,
    start_line: int = 1,
    batch_limit: int = BATCH_LIMIT,
    progress_callback=None,
    status_callback=None,
    stop_event=None,
):
    """
    Core scraper loop. Callable from CLI or Streamlit.
    progress_callback(current, total)  -> update progress bar
    status_callback(msg)               -> update status text
    stop_event                         -> threading.Event to request graceful stop
    """
    header = [
        'Listing Title', 'Listing Email', 'Listing URL', 'Listing Address',
        'Listing Short Description', 'Listing Long Description'
    ]

    file_exists = os.path.isfile(csv_output_file) and os.path.getsize(csv_output_file) > 0
    has_header = False
    failed_rows = []
    rows_processed = 0

    # Truncate output file if resuming overlaps existing data
    if file_exists:
        with open(csv_output_file, 'r', newline='', encoding='utf-8') as f:
            reader = csv.reader(f)
            all_rows = list(reader)
            has_header = len(all_rows) > 0 and (all_rows[0] == header or len(all_rows[0]) == len(header))
        if start_line <= len(all_rows):
            with open(csv_output_file, 'w', newline='', encoding='utf-8') as f:
                writer = csv.writer(f)
                writer.writerows(all_rows[:start_line])
            has_header = True

    # Count total rows for progress denominator
    total_rows = 0
    if os.path.isfile(csv_input_file):
        with open(csv_input_file, 'r', encoding='utf-8') as f:
            total_rows = sum(1 for _ in csv.DictReader(f))

    session_id = start_session()
    llm_calls_session = 0
    http_fetches_session = 0
    browser_runs_session = 0
    layer_counts = {'yelp': 0, 'browser': 0, 'enriched': 0, 'failed': 0}

    with open(csv_output_file, 'a', newline='', encoding='utf-8') as outfile:
        writer = csv.writer(outfile)
        if not has_header:
            writer.writerow(header)

        with open(csv_input_file, 'r', encoding='utf-8') as infile:
            reader = csv.DictReader(infile)
            for count, row in enumerate(reader, start=1):
                if count < start_line:
                    continue

                # Add jittered delay between rows to avoid rate limiting
                if rows_processed > 0:
                    delay = random.uniform(2.0, 5.0)
                    if status_callback:
                        status_callback(f"⏳ Waiting {delay:.1f}s...")
                    await asyncio.sleep(delay)

                # Graceful stop check
                if stop_event is not None and stop_event.is_set():
                    if status_callback:
                        status_callback("🛑 Stop requested. Finishing current row...")
                    break

                if status_callback:
                    status_callback(f"[{count}] Processing: {row.get('Listing Title', 'N/A')}")
                if progress_callback:
                    progress_callback(count, total_rows)

                listing_title = row.get('Listing Title', 'N/A')
                listing_address = row.get('Listing Address', '').strip()
                existing_email = row.get('Listing Email', '').strip()
                existing_url = row.get('Listing URL', '').strip()
                existing_short_desc = row.get('Listing Short Description', '').strip()
                existing_long_desc = row.get('Listing Long Description', '').strip()

                needs_scraping = any(
                    not val or val.upper() == 'N/A'
                    for val in [existing_email, existing_url, existing_short_desc, existing_long_desc]
                )

                if not needs_scraping:
                    if status_callback:
                        status_callback(f"⏩ Skipping (data exists): {listing_title}")
                    writer.writerow([
                        listing_title, existing_email, existing_url,
                        listing_address, existing_short_desc, existing_long_desc
                    ])
                    outfile.flush()
                    rows_processed += 1
                    record_row_processed(listing_title, success=True)
                    continue

                fail_reason = ""
                layer = 'yelp'
                result = None

                for crawl_attempt in range(MAX_CRAWL_RETRIES):
                    if stop_event is not None and stop_event.is_set():
                        break

                    if status_callback and crawl_attempt > 0:
                        status_callback(f"🔄 Crawl retry {crawl_attempt + 1}/{MAX_CRAWL_RETRIES}: {listing_title}")

                    try:
                        if crawl_attempt == 0:
                            if _is_valid_business_url(existing_url):
                                # Clean Yelp redirect URLs before crawling
                                clean_url = _strip_yelp_redirect(existing_url)
                                if not _is_valid_business_url(clean_url):
                                    clean_url = existing_url
                                if status_callback:
                                    status_callback(f"⚡ HTTP: {listing_title} (existing URL)")
                                result = await process_row_http(listing_title, listing_address, clean_url)
                                http_fetches_session += 1
                                layer = 'yelp'
                            else:
                                cache_key = f"{listing_title}|{listing_address}"
                                discovered_url = _url_cache.get(cache_key)
                                if not discovered_url:
                                    logger.info(f"URL invalid for '{listing_title}', searching...")
                                    discovered_url = await find_business_url(listing_title, listing_address)
                                    if discovered_url:
                                        _url_cache[cache_key] = discovered_url
                                        logger.info(f"Found URL for '{listing_title}': {discovered_url}")
                                        log_business_event("url_discovered", business_name=listing_title, city=None, category=None, data={"url": discovered_url, "method": "ddg_search"})
                                    else:
                                        logger.warning(f"No URL found for '{listing_title}'")
                                        log_business_event("url_discovery_failed", business_name=listing_title, city=None, category=None, data={"method": "ddg_search"})
                                else:
                                    logger.info(f"Using cached URL for '{listing_title}': {discovered_url}")
                                if discovered_url:
                                    if status_callback:
                                        status_callback(f"🔍 DDG: {listing_title}")
                                    result = await process_row_http(listing_title, listing_address, discovered_url)
                                    http_fetches_session += 1
                                    layer = 'ddg'
                                if result is None:
                                    continue  # DDG failed → try Firecrawl (attempt 1)

                        elif crawl_attempt == 1:
                            if not ENABLE_FIRECRAWL:
                                # Firecrawl disabled — skip this attempt, go straight to enrichment
                                continue
                            if status_callback:
                                status_callback(f"🌐 Firecrawl: {listing_title}")
                            result = await process_row_browser(listing_title, listing_address, stop_event=stop_event)
                            browser_runs_session += 1
                            layer = 'browser'

                            page_content = result.get('page_content', '')
                            if page_content and page_content.upper() not in ('N/A', ''):
                                summaries = summarize_pages([{'text': page_content, 'url': result.get('url', '')}])
                                descriptions = generate_descriptions(listing_title, listing_address, summaries)
                                result['short_description'] = descriptions['short_description']
                                result['long_description'] = descriptions['long_description']

                            found_url = result.get('url', 'N/A')
                            if found_url and found_url.upper() != 'N/A':
                                try:
                                    http_result = await process_row_http(listing_title, listing_address, found_url)
                                    http_fetches_session += 1
                                    if not http_result.get('email') or http_result['email'].upper() == 'N/A':
                                        http_result['email'] = result.get('email', 'N/A')
                                    result = http_result
                                except Exception as e:
                                    if status_callback:
                                        status_callback(f"⚠️ HTTP enrichment failed on Firecrawl URL: {str(e)[:80]}")
                                    pass

                        # Check if we got useful descriptions — stop retrying
                        short_check = result.get('short_description', 'N/A')
                        long_check = result.get('long_description', 'N/A')
                        if (short_check and short_check.upper() != 'N/A' and short_check.strip() != '') or \
                           (long_check and long_check.upper() != 'N/A' and long_check.strip() != ''):
                            break

                    except Exception as e:
                        if status_callback:
                            status_callback(f"⚠️ Crawl attempt {crawl_attempt + 1} failed: {str(e)[:80]}")
                        if crawl_attempt < MAX_CRAWL_RETRIES - 1:
                            continue
                        fail_reason = f"All crawl attempts failed: {str(e)[:80]}"

                # ── Post-loop: write results ──────────────────────────────────
                if result is None:
                    result = {
                        'url': 'N/A', 'email': 'N/A', 'address': listing_address,
                        'short_description': 'N/A', 'long_description': 'N/A',
                    }

                short_check = result.get('short_description', 'N/A')
                long_check = result.get('long_description', 'N/A')
                all_desc_na = (not short_check or short_check.upper() == 'N/A' or short_check.strip() == '') and \
                              (not long_check or long_check.upper() == 'N/A' or long_check.strip() == '')

                if all_desc_na and not fail_reason:
                    fail_reason = f"All {MAX_CRAWL_RETRIES} crawl+LLM attempts returned N/A"

                if all_desc_na or fail_reason:
                    # ── NEW: Fallback enrichment for businesses with no website ──
                    enriched = None
                    try:
                        enriched = await enrich_no_website(
                            listing_title, listing_address, status_callback=status_callback
                        )
                    except Exception as e:
                        if status_callback:
                            status_callback(f"⚠️ Enrichment failed for {listing_title}: {str(e)[:80]}")

                    if enriched and enriched.get('short_description') and enriched.get('long_description'):
                        result = _preserve_discovered_fields(result, enriched)
                        short_check = result.get('short_description', 'N/A')
                        long_check = result.get('long_description', 'N/A')
                        all_desc_na = (not short_check or short_check.upper() == 'N/A' or short_check.strip() == '') and \
                                      (not long_check or long_check.upper() == 'N/A' or long_check.strip() == '')
                        if not all_desc_na:
                            layer = 'enriched'
                            record_no_website_enriched(listing_title)
                            fail_reason = ""
                            if status_callback:
                                status_callback(f"🎯 Enriched (no website): {listing_title}")
                    else:
                        logger.warning(f"Enrichment returned no descriptions for '{listing_title}'")

                if all_desc_na or fail_reason:
                    discovered_for_log = result.get('url', 'N/A') if result else 'N/A'
                    failed_rows.append([listing_title, listing_address])
                    record_row_processed(listing_title, success=False, reason=fail_reason or "N/A descriptions")
                    logger.error(f"FAILED [{count}]: {listing_title} — {fail_reason or 'N/A descriptions'} (URL: {discovered_for_log})")
                    log_business_event("enrichment_failed", business_name=listing_title, city=None, category=None, data={"reason": fail_reason or "N/A descriptions", "url": discovered_for_log})
                    if status_callback:
                        status_callback(f"❌ FAILED [{count}]: {listing_title} — {fail_reason or 'N/A descriptions'}")
                    writer.writerow([
                        listing_title, 'SCRAPE_FAILED', discovered_for_log if discovered_for_log and discovered_for_log.upper() not in ('N/A', '') else 'SCRAPE_FAILED',
                        listing_address, 'SCRAPE_FAILED', 'SCRAPE_FAILED'
                    ])
                    outfile.flush()
                    layer = 'failed'
                else:
                    raw_email = result['email'] if not existing_email or existing_email.upper() == 'N/A' else existing_email
                    raw_url = result['url'] if not existing_url or existing_url.upper() == 'N/A' else existing_url
                    final_email = sanitize_email(raw_email)
                    final_url = sanitize_url(raw_url)
                    final_short = result['short_description'] if not existing_short_desc or existing_short_desc.upper() == 'N/A' else existing_short_desc
                    final_long = result['long_description'] if not existing_long_desc or existing_long_desc.upper() == 'N/A' else existing_long_desc
                    final_address = result['address'] if not listing_address or listing_address.upper() == 'N/A' else listing_address

                    writer.writerow([
                        listing_title, final_email, final_url,
                        final_address, final_short, final_long
                    ])
                    outfile.flush()
                    if status_callback:
                        status_callback(f"✅ Saved: {listing_title}")
                    record_row_processed(listing_title, success=True, urls_found=(1 if final_url and final_url.upper() != 'N/A' else 0))
                    log_business_event("enrichment_success", business_name=listing_title, city=None, category=None, data={"url": final_url, "email": final_email, "layer": layer})

                rows_processed += 1
                layer_counts[layer] = layer_counts.get(layer, 0) + 1
                rotate_model()

                # Persist lightweight state for dashboard
                _write_scraper_state({
                    'current_row': count,
                    'total_rows': total_rows,
                    'rows_processed': rows_processed,
                    'failed_count': len(failed_rows),
                    'current_title': listing_title,
                    'model_stats': get_model_stats(),
                    'session_id': session_id,
                    'layer_stats': layer_counts,
                })

                if rows_processed >= batch_limit:
                    if status_callback:
                        status_callback(f"🚨 Batch limit reached ({batch_limit} rows). Stopping.")
                    break

    if failed_rows:
        file_exists = os.path.isfile(FAILED_CSV) and os.path.getsize(FAILED_CSV) > 0
        with open(FAILED_CSV, 'a', newline='', encoding='utf-8') as f:
            writer = csv.writer(f)
            if not file_exists:
                writer.writerow(['Listing Title', 'Listing Address'])
            writer.writerows(failed_rows)
        if status_callback:
            status_callback(f"📝 {len(failed_rows)} failed rows saved to {os.path.basename(FAILED_CSV)}")

    stats = get_model_stats()
    llm_calls_session = stats.get('_session_total', 0)
    end_session(session_id, rows_processed=rows_processed, rows_failed=len(failed_rows),
                llm_calls=llm_calls_session, http_fetches=http_fetches_session,
                browser_runs=browser_runs_session)

    if status_callback:
        status_callback(f"🎉 Done. Processed {rows_processed} rows.")
    return {'rows_processed': rows_processed, 'failed_rows': len(failed_rows), 'model_stats': stats}


async def retry_blank_urls(
    csv_input_file: str,
    csv_output_file: str,
    batch_limit: int = BATCH_LIMIT,
    progress_callback=None,
    status_callback=None,
    stop_event=None,
):
    """
    Re-scrape rows in the output CSV that have blank/N/A URLs.
    Replaces results in-place in the output CSV.
    """
    header = [
        'Listing Title', 'Listing Email', 'Listing URL', 'Listing Address',
        'Listing Short Description', 'Listing Long Description', 'Listing Phone'
    ]

    if not os.path.isfile(csv_output_file) or os.path.getsize(csv_output_file) == 0:
        if status_callback:
            status_callback("No output CSV found — nothing to retry.")
        return {'rows_processed': 0, 'failed_rows': 0, 'urls_found': 0, 'model_stats': get_model_stats()}

    # Load output CSV into memory
    with open(csv_output_file, 'r', encoding='utf-8') as f:
        reader = csv.DictReader(f)
        output_rows = list(reader)

    # Identify rows with blank/N/A URL
    retry_indices = []
    for idx, row in enumerate(output_rows):
        url = row.get('Listing URL', '').strip()
        if not url or url.upper() == 'N/A':
            retry_indices.append(idx)

    if not retry_indices:
        if status_callback:
            status_callback("No blank URLs found in output — nothing to retry.")
        return {'rows_processed': 0, 'failed_rows': 0, 'urls_found': 0, 'model_stats': get_model_stats()}

    if status_callback:
        status_callback(f"Found {len(retry_indices)} rows with blank URL. Starting retry...")

    # Build lookup from input CSV for extra context
    input_lookup = {}
    if os.path.isfile(csv_input_file):
        with open(csv_input_file, 'r', encoding='utf-8') as f:
            for row in csv.DictReader(f):
                key = (row.get('Listing Title', '').strip().lower(), row.get('Listing Address', '').strip().lower())
                input_lookup[key] = row

    session_id = start_session()
    failed_rows = []
    rows_processed = 0
    urls_found = 0
    total_to_retry = len(retry_indices)
    layer_counts = {'yelp': 0, 'browser': 0, 'enriched': 0, 'failed': 0}

    for loop_idx, output_idx in enumerate(retry_indices):
        if stop_event is not None and stop_event.is_set():
            if status_callback:
                status_callback("🛑 Stop requested. Finishing current row...")
            break

        if rows_processed >= batch_limit:
            if status_callback:
                status_callback(f"🚨 Batch limit reached ({batch_limit} rows). Stopping.")
            break

        row = output_rows[output_idx]
        listing_title = row['Listing Title']
        listing_address = row.get('Listing Address', '').strip()

        if progress_callback:
            progress_callback(loop_idx + 1, total_to_retry)
        if status_callback:
            status_callback(f"[{loop_idx + 1}/{total_to_retry}] Retrying: {listing_title}")

        fail_reason = ""
        layer = 'browser'
        result = None

        # Try DDG search first before heavy browser
        ddg_url = await find_business_url(listing_title, listing_address)
        if ddg_url:
            if status_callback:
                status_callback(f"🔍 DDG found URL for: {listing_title}")
            try:
                result = await process_row_http(listing_title, listing_address, ddg_url)
                layer = 'ddg'
                found_url = result.get('url', 'N/A')
                if found_url and found_url.upper() != 'N/A':
                    urls_found += 1
                    # Check if descriptions are good enough
                    short_check = result.get('short_description', 'N/A')
                    long_check = result.get('long_description', 'N/A')
                    if (short_check and short_check.upper() != 'N/A' and short_check.strip() != '') or \
                       (long_check and long_check.upper() != 'N/A' and long_check.strip() != ''):
                        result = result  # use DDG result directly
                    else:
                        result = None  # descriptions bad, fall through to browser
                else:
                    result = None
            except Exception as e:
                if status_callback:
                    status_callback(f"⚠️ DDG HTTP failed: {str(e)[:80]}")
                result = None

        if result is None:
            try:
                result = await process_row_browser(listing_title, listing_address, stop_event=stop_event)
                layer = 'browser'

                found_url = result.get('url', 'N/A')
                browser_email = result.get('email', 'N/A')
                browser_page_content = result.get('page_content', '')

                if found_url and found_url.upper() != 'N/A':
                    try:
                        if status_callback:
                            status_callback(f"⚡ HTTP with browser URL: {listing_title}")
                        http_result = await process_row_http(listing_title, listing_address, found_url)
                        if not http_result['email'] or http_result['email'].upper() == 'N/A':
                            http_result['email'] = browser_email
                        result = http_result
                    except Exception as e:
                        if status_callback:
                            status_callback(f"⚠️ HTTP fetch failed for browser URL: {str(e)[:80]}")
                        if browser_page_content and browser_page_content.upper() not in ('N/A', ''):
                            summaries = summarize_pages([{'text': browser_page_content, 'url': found_url}])
                            descriptions = generate_descriptions(listing_title, listing_address, summaries)
                            result['short_description'] = descriptions['short_description']
                            result['long_description'] = descriptions['long_description']
                else:
                    if browser_page_content and browser_page_content.upper() not in ('N/A', ''):
                        summaries = summarize_pages([{'text': browser_page_content, 'url': ''}])
                        descriptions = generate_descriptions(listing_title, listing_address, summaries)
                        result['short_description'] = descriptions['short_description']
                        result['long_description'] = descriptions['long_description']

                short_check = result.get('short_description', 'N/A')
                long_check = result.get('long_description', 'N/A')
                desc_is_na = (not short_check or short_check.upper() == 'N/A' or short_check.strip() == '') and \
                             (not long_check or long_check.upper() == 'N/A' or long_check.strip() == '')

                if desc_is_na:
                    try:
                        enriched = await enrich_no_website(listing_title, listing_address, status_callback=status_callback)
                        if enriched:
                            result = _preserve_discovered_fields(result, enriched)
                            layer = 'enriched'
                    except Exception as enrich_err:
                        if status_callback:
                            status_callback(f"⚠️ Enrichment failed for {listing_title}: {str(enrich_err)[:80]}")

                existing_email = row.get('Listing Email', '').strip()
                existing_short = row.get('Listing Short Description', '').strip()
                existing_long = row.get('Listing Long Description', '').strip()

                new_url = result['url']
                if new_url and new_url.upper() != 'N/A':
                    urls_found += 1

                row['Listing Email'] = result['email'] if not existing_email or existing_email.upper() == 'N/A' else existing_email
                row['Listing URL'] = new_url
                row['Listing Address'] = result['address'] if not listing_address or listing_address.upper() == 'N/A' else listing_address
                row['Listing Short Description'] = result['short_description'] if not existing_short or existing_short.upper() == 'N/A' else existing_short
                row['Listing Long Description'] = result['long_description'] if not existing_long or existing_long.upper() == 'N/A' else existing_long

                if status_callback:
                    status_callback(f"✅ Updated: {listing_title} → URL: {new_url}")
                record_row_processed(listing_title, success=True, urls_found=(1 if new_url and new_url.upper() != 'N/A' else 0))

            except Exception as e:
                err_str = str(e)
                fail_reason = f"Browser retry error: {err_str[:80]}"
                if status_callback:
                    status_callback(f"❌ {fail_reason}")
                failed_rows.append([listing_title, listing_address])
                record_row_processed(listing_title, success=False, reason=fail_reason)
                layer = 'failed'

        rows_processed += 1
        layer_counts[layer] = layer_counts.get(layer, 0) + 1
        rotate_model()

        _write_scraper_state({
            'current_row': loop_idx + 1,
            'total_rows': total_to_retry,
            'rows_processed': rows_processed,
            'failed_count': len(failed_rows),
            'current_title': listing_title,
            'model_stats': get_model_stats(),
            'session_id': session_id,
            'layer_stats': layer_counts,
        })

    # Write updated output CSV to temp file, then atomically replace
    import tempfile
    with tempfile.NamedTemporaryFile(mode='w', suffix='.csv', delete=False,
                                      dir=os.path.dirname(csv_output_file),
                                      newline='', encoding='utf-8') as tmp:
        writer = csv.DictWriter(tmp, fieldnames=header)
        writer.writeheader()
        writer.writerows(output_rows)
        tmp_path = tmp.name
    try:
        os.replace(tmp_path, csv_output_file)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise

    if failed_rows:
        file_exists = os.path.isfile(FAILED_CSV) and os.path.getsize(FAILED_CSV) > 0
        with open(FAILED_CSV, 'a', newline='', encoding='utf-8') as f:
            writer = csv.writer(f)
            if not file_exists:
                writer.writerow(['Listing Title', 'Listing Address'])
            writer.writerows(failed_rows)
        if status_callback:
            status_callback(f"📝 {len(failed_rows)} failed rows saved to {os.path.basename(FAILED_CSV)}")

    stats = get_model_stats()
    end_session(session_id, rows_processed=rows_processed, rows_failed=len(failed_rows),
                llm_calls=stats.get('_session_total', 0), http_fetches=0, browser_runs=rows_processed)

    if status_callback:
        status_callback(f"🎉 Retry complete. Processed {rows_processed} rows, found {urls_found} new URLs.")
    return {'rows_processed': rows_processed, 'failed_rows': len(failed_rows), 'urls_found': urls_found, 'model_stats': stats}


# =============================================================================
# ERROR_RETRY CSV RETRY LOGIC
# =============================================================================

def _is_failed_for_retry(val: str, field_name: str, retry_count: int = 0) -> bool:
    """Determine if a field value is considered failed for retry purposes."""
    if val is None:
        return True
    s = str(val).strip()
    if s == '' or s.upper() == 'SCRAPE_FAILED':
        return True
    # Email: N/A/blank is acceptable
    if field_name == 'email' and s.upper() in ('N/A', 'NA'):
        return False
    # URL: after 2 retries, blank/N/A is acceptable (no business website)
    if field_name == 'url' and retry_count >= 2 and s.upper() in ('N/A', 'NA'):
        return False
    if s.upper() in ('N/A', 'NA'):
        return True
    return False


def _build_failure_reason(row: dict, retry_count: int) -> str:
    """Build a human-readable failure reason string for an error_retry row."""
    reasons = []
    if _is_failed_for_retry(row.get('Listing Email', ''), 'email', retry_count):
        reasons.append('Email failed')
    if _is_failed_for_retry(row.get('Listing URL', ''), 'url', retry_count):
        if retry_count >= 3:
            reasons.append('no business website')
        else:
            reasons.append('URL failed')
    if _is_failed_for_retry(row.get('Listing Address', ''), 'address', retry_count):
        reasons.append('Address failed')
    if _is_failed_for_retry(row.get('Listing Short Description', ''), 'short_desc', retry_count):
        reasons.append('Short description failed')
    if _is_failed_for_retry(row.get('Listing Long Description', ''), 'long_desc', retry_count):
        reasons.append('Long description failed')
    return '; '.join(reasons)


def _row_passes(row: dict, retry_count: int) -> bool:
    """Check if an error_retry row has no remaining failed fields."""
    return (
        not _is_failed_for_retry(row.get('Listing Email', ''), 'email', retry_count) and
        not _is_failed_for_retry(row.get('Listing URL', ''), 'url', retry_count) and
        not _is_failed_for_retry(row.get('Listing Address', ''), 'address', retry_count) and
        not _is_failed_for_retry(row.get('Listing Short Description', ''), 'short_desc', retry_count) and
        not _is_failed_for_retry(row.get('Listing Long Description', ''), 'long_desc', retry_count)
    )


async def _retry_single_row(row: dict, retry_count: int, status_callback=None) -> dict:
    """Retry a single error_retry row. Returns updated row dict."""
    title = str(row.get('Listing Title', '')).strip()
    address = str(row.get('Listing Address', '')).strip()
    existing_url = str(row.get('Listing URL', '')).strip()
    existing_email = str(row.get('Listing Email', '')).strip()
    existing_short = str(row.get('Listing Short Description', '')).strip()
    existing_long = str(row.get('Listing Long Description', '')).strip()

    result = None

    # Phase 1: URL discovery (only if URL is failed and retry_count <= 3)
    url_is_failed = _is_failed_for_retry(existing_url, 'url', retry_count - 1)
    if url_is_failed and retry_count <= 3:
        # Try DDG search first before heavy browser
        ddg_url = await find_business_url(title, address)
        if ddg_url:
            try:
                if status_callback:
                    status_callback(f"🔍 DDG found URL for: {title}")
                result = await process_row_http(title, address, ddg_url)
                # Check if result has good descriptions
                short_check = result.get('short_description', 'N/A')
                long_check = result.get('long_description', 'N/A')
                if not ((short_check and short_check.upper() != 'N/A' and short_check.strip() != '') or
                        (long_check and long_check.upper() != 'N/A' and long_check.strip() != '')):
                    result = None  # descriptions bad, fall through to browser
            except Exception as e:
                if status_callback:
                    status_callback(f"⚠️ DDG HTTP retry failed: {str(e)[:80]}")
                result = None

        if result is None:
            try:
                if status_callback:
                    status_callback(f"🌐 Browser retry: {title}")
                result = await process_row_browser(title, address)
                browser_url = result.get('url', 'N/A')
                browser_email = result.get('email', 'N/A')
                browser_page_content = result.get('page_content', '')

                if browser_url and browser_url.upper() not in ('N/A', ''):
                    try:
                        if status_callback:
                            status_callback(f"⚡ HTTP with browser URL: {title}")
                        http_result = await process_row_http(title, address, browser_url)
                        if not http_result.get('email') or http_result['email'].upper() == 'N/A':
                            http_result['email'] = browser_email
                        result = http_result
                    except Exception as e:
                        if status_callback:
                            status_callback(f"⚠️ HTTP fetch failed for browser URL: {str(e)[:80]}")
                        if browser_page_content and browser_page_content.upper() not in ('N/A', ''):
                            summaries = summarize_pages([{'text': browser_page_content, 'url': browser_url}])
                            descriptions = generate_descriptions(title, address, summaries)
                            result['short_description'] = descriptions['short_description']
                            result['long_description'] = descriptions['long_description']
                else:
                    if status_callback:
                        status_callback(f"🎯 No-website enrichment retry: {title}")
                    try:
                        enriched = await enrich_no_website(title, address, status_callback=status_callback)
                        if enriched:
                            result = _preserve_discovered_fields(result, enriched)
                    except Exception as e:
                        if status_callback:
                            status_callback(f"⚠️ Enrichment retry failed: {str(e)[:80]}")
                        result = None
            except Exception as e:
                if status_callback:
                    status_callback(f"⚠️ Browser retry failed: {str(e)[:80]}")
                result = None

    # Phase 2: If URL already valid or no URL discovery attempted, try HTTP with existing URL
    if result is None and existing_url and existing_url.upper() not in ('N/A', ''):
        try:
            if status_callback:
                status_callback(f"⚡ HTTP retry: {title}")
            result = await process_row_http(title, address, existing_url)
        except Exception as e:
            if status_callback:
                status_callback(f"⚠️ HTTP retry failed: {str(e)[:80]}")
            result = None

    if result is None:
        result = {
            'url': existing_url if existing_url else 'N/A',
            'email': existing_email if existing_email else 'N/A',
            'address': address if address else 'N/A',
            'short_description': existing_short if existing_short else 'N/A',
            'long_description': existing_long if existing_long else 'N/A',
        }

    # Merge: only overwrite previously failed fields
    new_row = dict(row)
    if _is_failed_for_retry(existing_email, 'email', retry_count):
        new_row['Listing Email'] = result.get('email', existing_email)
    if _is_failed_for_retry(existing_url, 'url', retry_count):
        new_row['Listing URL'] = result.get('url', existing_url)
    if _is_failed_for_retry(existing_short, 'short_desc', retry_count):
        new_row['Listing Short Description'] = result.get('short_description', existing_short)
    if _is_failed_for_retry(existing_long, 'long_desc', retry_count):
        new_row['Listing Long Description'] = result.get('long_description', existing_long)
    if _is_failed_for_retry(address, 'address', retry_count):
        new_row['Listing Address'] = result.get('address', address)

    return new_row


async def retry_error_csv(
    csv_input_file: str = None,
    csv_output_file: str = None,
    csv_silver_v2_file: str = None,
    batch_limit: int = BATCH_LIMIT,
    progress_callback=None,
    status_callback=None,
    stop_event=None,
):
    """
    Re-scrape rows from error_retry.csv.
    Successful rows are appended to output and silver_v2.
    Still-failed rows are rewritten back to error_retry.csv with updated metadata.
    """
    header = [
        'Listing Title', 'Listing Email', 'Listing URL', 'Listing Address',
        'Listing Short Description', 'Listing Long Description'
    ]
    error_retry_header = header + ['Failure Reason', 'Timestamp', 'Retry Count']

    error_retry_path = ERROR_RETRY_CSV
    if csv_output_file is None:
        csv_output_file = OUTPUT_CSV
    if csv_silver_v2_file is None:
        csv_silver_v2_file = INPUT_CSV_PRIMARY

    if not os.path.isfile(error_retry_path) or os.path.getsize(error_retry_path) == 0:
        if status_callback:
            status_callback("No error_retry.csv found — nothing to retry.")
        return {'rows_processed': 0, 'succeeded': 0, 'still_failed': 0, 'no_website': 0, 'model_stats': get_model_stats()}

    # Read error_retry.csv
    with open(error_retry_path, 'r', encoding='utf-8') as f:
        reader = csv.DictReader(f)
        all_rows = list(reader)

    # Filter out empty/ghost rows and strip None keys from corrupted headers
    retry_rows = []
    for row in all_rows:
        # Defensive: strip None keys caused by header mismatch
        clean_row = {k: v for k, v in row.items() if k is not None}
        title = str(clean_row.get('Listing Title', '')).strip()
        if title:
            retry_rows.append(clean_row)

    if not retry_rows:
        if status_callback:
            status_callback("No valid rows found in error_retry.csv — nothing to retry.")
        return {'rows_processed': 0, 'succeeded': 0, 'still_failed': 0, 'no_website': 0, 'model_stats': get_model_stats()}

    if status_callback:
        status_callback(f"Found {len(retry_rows)} rows to retry in error_retry.csv")

    succeeded_rows = []
    still_failed_rows = []
    rows_processed = 0
    no_website_count = 0

    for idx, row in enumerate(retry_rows):
        if stop_event is not None and stop_event.is_set():
            if status_callback:
                status_callback("🛑 Stop requested. Finishing current row...")
            break

        if rows_processed >= batch_limit:
            if status_callback:
                status_callback(f"🚨 Batch limit reached ({batch_limit} rows). Stopping.")
            break

        title = str(row.get('Listing Title', '')).strip()
        if not title:
            continue

        if progress_callback:
            progress_callback(idx + 1, len(retry_rows))
        if status_callback:
            status_callback(f"[{idx + 1}/{len(retry_rows)}] Retrying: {title}")

        retry_count = int(str(row.get('Retry Count', '0')).strip() or '0')
        retry_count += 1

        try:
            updated_row = await _retry_single_row(row, retry_count, status_callback=status_callback)
        except Exception as e:
            if status_callback:
                status_callback(f"❌ Retry crashed for {title}: {str(e)[:80]}")
            updated_row = dict(row)
            retry_count = int(str(row.get('Retry Count', '0')).strip() or '0') + 1

        # Update retry count and metadata
        updated_row['Retry Count'] = str(retry_count)
        updated_row['Timestamp'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

        failure_reason = _build_failure_reason(updated_row, retry_count)
        updated_row['Failure Reason'] = failure_reason

        # Check if row passes
        if _row_passes(updated_row, retry_count):
            succeeded_rows.append(updated_row)
            if status_callback:
                status_callback(f"✅ Retry succeeded: {title}")
        else:
            still_failed_rows.append(updated_row)
            if 'no business website' in failure_reason:
                no_website_count += 1
            if status_callback:
                status_callback(f"❌ Retry still failed: {title} — {failure_reason}")

        rows_processed += 1
        rotate_model()
        _write_scraper_state({
            'current_row': idx + 1,
            'total_rows': len(retry_rows),
            'rows_processed': rows_processed,
            'succeeded': len(succeeded_rows),
            'still_failed': len(still_failed_rows),
            'current_title': title,
            'model_stats': get_model_stats(),
        })

    # Write succeeded rows to output and silver_v2 (merge, don't duplicate)
    if succeeded_rows:
        def _merge_into_target(target_path: str):
            """Read existing target CSV, merge succeeded rows by title|address,
            only overwriting fields that were previously failed. Rewrite atomically."""
            existing_rows = []
            if os.path.isfile(target_path) and os.path.getsize(target_path) > 0:
                with open(target_path, 'r', encoding='utf-8') as f:
                    existing_rows = list(csv.DictReader(f))

            # Strip None keys defensively
            existing_rows = [{k: v for k, v in r.items() if k is not None} for r in existing_rows]

            # Build lookup by title|address
            lookup = {}
            for r in existing_rows:
                key = f"{str(r.get('Listing Title', '')).strip().lower()}|{str(r.get('Listing Address', '')).strip().lower()}"
                if key:
                    lookup[key] = r

            appended_count = 0
            merged_count = 0
            for succ in succeeded_rows:
                succ_clean = {k: succ.get(k, '') for k in header}
                key = f"{str(succ_clean.get('Listing Title', '')).strip().lower()}|{str(succ_clean.get('Listing Address', '')).strip().lower()}"
                if key in lookup:
                    existing = lookup[key]
                    # Only overwrite fields that were previously failed
                    for field in header:
                        old_val = str(existing.get(field, '')).strip()
                        new_val = str(succ_clean.get(field, '')).strip()
                        if _is_failed_for_retry(old_val, field):
                            existing[field] = new_val
                    merged_count += 1
                else:
                    existing_rows.append(succ_clean)
                    appended_count += 1

            # Atomic rewrite
            import tempfile
            with tempfile.NamedTemporaryFile(mode='w', suffix='.csv', delete=False,
                                              dir=os.path.dirname(target_path),
                                              newline='', encoding='utf-8') as tmp:
                writer = csv.DictWriter(tmp, fieldnames=header)
                writer.writeheader()
                writer.writerows(existing_rows)
                tmp_path = tmp.name
            try:
                os.replace(tmp_path, target_path)
            except Exception:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)
                raise
            return appended_count, merged_count

        for target_path in [csv_output_file, csv_silver_v2_file]:
            if target_path:
                appended, merged = _merge_into_target(target_path)
                if status_callback:
                    status_callback(f"📝 {os.path.basename(target_path)}: {appended} appended, {merged} merged")
        if status_callback:
            status_callback(f"📝 {len(succeeded_rows)} succeeded rows written to output and silver_v2")

    # Atomically rewrite error_retry.csv with still-failed rows
    if still_failed_rows:
        import tempfile
        with tempfile.NamedTemporaryFile(mode='w', suffix='.csv', delete=False,
                                          dir=os.path.dirname(error_retry_path),
                                          newline='', encoding='utf-8') as tmp:
            writer = csv.DictWriter(tmp, fieldnames=error_retry_header)
            writer.writeheader()
            writer.writerows(still_failed_rows)
            tmp_path = tmp.name
        try:
            os.replace(tmp_path, error_retry_path)
        except Exception:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
            raise
        if status_callback:
            status_callback(f"📝 {len(still_failed_rows)} still-failed rows rewritten to error_retry.csv")
    else:
        # All cleared — empty the file with header only
        with open(error_retry_path, 'w', newline='', encoding='utf-8') as f:
            writer = csv.DictWriter(f, fieldnames=error_retry_header)
            writer.writeheader()
        if status_callback:
            status_callback("🎉 All error_retry rows resolved! error_retry.csv cleared.")

    stats = get_model_stats()
    if status_callback:
        status_callback(f"🎉 Retry complete. Processed {rows_processed} rows, {len(succeeded_rows)} succeeded, {len(still_failed_rows)} still failed.")

    return {
        'rows_processed': rows_processed,
        'succeeded': len(succeeded_rows),
        'still_failed': len(still_failed_rows),
        'no_website': no_website_count,
        'model_stats': stats,
    }


async def main(start_line: int = 1):
    script_dir = os.path.dirname(os.path.abspath(__file__))
    csv_output_file = os.path.join(script_dir, 'silver_output.csv')
    csv_input_file = os.path.join(script_dir, 'silver_filtered_from_3000.csv')

    def print_status(msg):
        print(msg)

    result = await process_csv(
        csv_input_file=csv_input_file,
        csv_output_file=csv_output_file,
        start_line=start_line,
        status_callback=print_status,
    )

    stats = result.get('model_stats', {})
    if stats:
        print("\n📊 Model Stats:")
        for model, s in stats.items():
            if model.startswith('_'):
                continue
            status = "✓" if s['healthy'] else "✗ cooldown"
            print(f"  {model}: {s['successes']} ok, {s['failures']} fail [{status}]")

    print(f"\n🎉 Done. Processed {result['rows_processed']} rows.")

    failed_count = result.get('failed_rows', 0)
    if failed_count:
        print(f"\n❌ {failed_count} row(s) failed — saved to scrape_failed_rows.csv")
        failed_path = os.path.join(script_dir, 'scrape_failed_rows.csv')
        if os.path.isfile(failed_path):
            print(f"   Review: {failed_path}")


if __name__ == "__main__":
    starting_line = int(input("Enter starting line: "))
    asyncio.run(main(starting_line))
