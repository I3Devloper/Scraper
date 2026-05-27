"""Diagnostic script for Step 3 pipeline.

Run this to trace exactly where a business with a known website fails.
Usage: python diagnose_step3.py "Business Name" "Address" [optional_url]
"""
import asyncio
import sys
import os

# Add parent to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), 'bayouhub', 'scraper_new'))

from logging_config import get_logger, setup_logging

logger = get_logger("diagnose")

from layer2_search import find_business_url, ddg_library_search, google_library_search
from fetcher import fetch_page, discover_links, _generate_url_variations
from extractor import extract_all, extract_text, extract_meta
from llm_client import summarize_pages, generate_descriptions


async def diagnose(title: str, address: str, existing_url: str = ""):
    print("=" * 70)
    print(f"DIAGNOSTIC: {title}")
    print(f"Address: {address}")
    print(f"Existing URL: {existing_url or '(none)'}")
    print("=" * 70)

    # ── Layer 1: URL Validation ──────────────────────────────────────
    print("\n[1] URL VALIDATION")
    from scraper import _is_valid_business_url, _strip_yelp_redirect
    if existing_url:
        is_valid = _is_valid_business_url(existing_url)
        print(f"  _is_valid_business_url('{existing_url}'): {is_valid}")
        if 'yelp.com/adredir' in existing_url.lower():
            stripped = _strip_yelp_redirect(existing_url)
            print(f"  Stripped Yelp redirect: {stripped}")
            print(f"  Stripped URL valid: {_is_valid_business_url(stripped)}")
    else:
        print("  No existing URL — will need discovery")

    # ── Layer 2: URL Discovery ───────────────────────────────────────
    print("\n[2] URL DISCOVERY")
    print("  Trying DDG library search...")
    ddg_url = await ddg_library_search(title, address)
    print(f"  DDG library result: {ddg_url or 'NONE'}")

    print("  Trying Google search...")
    google_url = await google_library_search(title, address)
    print(f"  Google result: {google_url or 'NONE'}")

    discovered_url = existing_url
    if not _is_valid_business_url(existing_url):
        discovered_url = await find_business_url(title, address)
        print(f"  find_business_url() returned: {discovered_url or 'NONE'}")
    else:
        print(f"  Using existing URL: {existing_url}")

    if not discovered_url:
        print("\n  ❌ FAILURE: No URL discovered. Pipeline stops here.")
        print("  → Fix: Add city-only fallback in layer2_search")
        print("  → Fix: Add more search providers (Bing, Brave)")
        return

    # ── Layer 3: HTTP Fetch ────────────────────────────────────────
    print(f"\n[3] HTTP FETCH: {discovered_url}")
    import httpx
    from config import USER_AGENT, REQUEST_TIMEOUT

    # Test without variations first
    async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}) as client:
        final_url, html = await fetch_page(client, discovered_url)

    if not html:
        print(f"  ❌ Fetch failed for {discovered_url}")
        # Show variations that would be tried
        variations = _generate_url_variations(discovered_url)
        print(f"  Would try variations: {variations}")

        # Manual test each variation
        for v in variations:
            try:
                async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}) as client:
                    resp = await client.get(v, follow_redirects=True, timeout=REQUEST_TIMEOUT)
                    print(f"  {v}: HTTP {resp.status_code}, len={len(resp.text)}")
            except Exception as e:
                print(f"  {v}: ERROR {type(e).__name__}: {str(e)[:80]}")
        print("  → Fix: Try different User-Agent, add proxy rotation, or use Playwright for JS sites")
        return

    print(f"  ✅ Fetched: {final_url} ({len(html)} bytes)")

    # ── Layer 4: Content Extraction ──────────────────────────────────
    print("\n[4] CONTENT EXTRACTION")
    extracted = extract_all(html, final_url)
    text = extracted.get('text', '')
    print(f"  Extracted text length: {len(text)} chars")
    print(f"  Emails found: {len(extracted.get('emails', []))}")
    print(f"  Phones found: {len(extracted.get('phones', []))}")
    print(f"  JSON-LD URL: {extracted.get('jsonld_url', 'N/A')}")
    print(f"  JSON-LD description: {extracted.get('jsonld_description', 'N/A')[:100]}")

    if len(text) < 100:
        print(f"  ⚠️ Text very short (< 100 chars). This will fail generate_descriptions().")
        print(f"  First 200 chars: {text[:200]!r}")
        print("  → Fix: Use Playwright/JS rendering, or reduce text threshold")
    else:
        print(f"  First 300 chars:\n  {text[:300]}")

    # ── Layer 5: Link Discovery ──────────────────────────────────────
    print("\n[5] LINK DISCOVERY")
    links = await discover_links(final_url)
    print(f"  Discovered {len(links)} links")
    for i, link in enumerate(links[:5]):
        print(f"    {i+1}. {link}")

    # ── Layer 6: Page Summary & LLM ──────────────────────────────────
    print("\n[6] LLM DESCRIPTION GENERATION")
    if len(text) < 100:
        print("  ❌ Skipped: text too short for generate_descriptions()")
        return

    page_data = [extracted]
    summaries = summarize_pages(page_data)
    print(f"  Summaries length: {len(summaries)} chars")
    print(f"  First 300 chars:\n  {summaries[:300]}")

    if len(summaries.strip()) < 100:
        print("  ❌ Summaries < 100 chars. generate_descriptions() will return N/A.")
        print("  → Fix: Lower threshold or use LLM even with short context")
        return

    print("  Calling generate_descriptions()...")
    descriptions = generate_descriptions(title, address, summaries)
    short = descriptions.get('short_description', 'N/A')
    long = descriptions.get('long_description', 'N/A')
    print(f"  Short: {short[:100]}")
    print(f"  Long: {long[:200]}")

    if short.upper() == 'N/A' and long.upper() == 'N/A':
        print("  ❌ LLM returned N/A for both descriptions")
        print("  → Fix: Improve prompt, add examples, or use better model")
    else:
        print("  ✅ SUCCESS")

    print("\n" + "=" * 70)


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print("Usage: python diagnose_step3.py 'Business Name' 'Address' [optional_url]")
        print("Example: python diagnose_step3.py \"Joe's Pizza\" \"Lafayette, LA\"")
        sys.exit(1)

    title = sys.argv[1]
    address = sys.argv[2]
    existing_url = sys.argv[3] if len(sys.argv) > 3 else ""
    asyncio.run(diagnose(title, address, existing_url))
