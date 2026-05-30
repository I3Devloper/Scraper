"""Fallback enrichment engine for businesses without an official website.

Tries to build a rich profile from:
  1. Yelp Fusion API (search + reviews + details)
  2. Yelp business page scrape (About section, amenities)
  3. DuckDuckGo knowledge search (snippets)
  4. DuckDuckGo fallback search (name + city only)
  5. DuckDuckGo result page scraping (top 3 results)

Then feeds everything to an LLM to generate short & long descriptions.
"""
import asyncio
import sys
import os
import json
import time
import random
from typing import Optional

from logging_config import get_logger, log_business_event

logger = get_logger("no_website_enricher")

import httpx
from bs4 import BeautifulSoup

from config import (
    USER_AGENT, REQUEST_TIMEOUT, YELP_API_KEYS
)
from llm_client import generate_no_website_descriptions, generate_ddg_only_descriptions

_yelp_key_index = 0
_yelp_dead_keys: set = set()


def _get_yelp_key() -> str:
    global _yelp_key_index
    keys = YELP_API_KEYS if YELP_API_KEYS else []
    alive = [(i, k) for i, k in enumerate(keys) if i not in _yelp_dead_keys]
    if not alive:
        return ""
    idx, key = alive[_yelp_key_index % len(alive)]
    _yelp_key_index += 1
    return key


def _mark_yelp_key_dead(key: str):
    keys = YELP_API_KEYS if YELP_API_KEYS else []
    for i, k in enumerate(keys):
        if k == key:
            _yelp_dead_keys.add(i)
            logger.error(f"Yelp key #{i+1} marked dead (401)")


def _extract_city(address: str) -> str:
    """Extract city, state from a US-style address.
    
    Examples:
      '123 Main St, Lafayette, LA 70501' → 'Lafayette, LA'
      'Lafayette, LA' → 'Lafayette, LA'
    """
    if not address:
        return ""
    parts = [p.strip() for p in address.split(",")]
    if len(parts) >= 2:
        # Take the last two parts (city and state)
        return ", ".join(parts[-2:])
    return address


async def _yelp_api_search(title: str, address: str) -> Optional[dict]:
    """Search Yelp Fusion API for a business by name + address."""
    key = _get_yelp_key()
    if not key:
        return None

    url = "https://api.yelp.com/v3/businesses/search"
    headers = {"Authorization": f"Bearer {key}"}
    params = {
        "term": title,
        "location": address,
        "limit": 3,
    }
    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
            resp = await client.get(url, headers=headers, params=params)
            resp.raise_for_status()
            data = resp.json()
            businesses = data.get("businesses", [])
            if not businesses:
                return None
            # Pick best match by name similarity + address proximity, not review count
            title_lower = title.lower()
            def _score(b):
                name_score = sum(1 for w in title_lower.split() if w in b.get("name", "").lower())
                # Prefer businesses in the same city
                biz_city = b.get("location", {}).get("city", "").lower()
                addr_lower = address.lower()
                city_score = 2 if biz_city and biz_city in addr_lower else 0
                return name_score + city_score
            businesses.sort(key=_score, reverse=True)
            return businesses[0]
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 401:
            _mark_yelp_key_dead(key)
            return None
        logger.error(f"Yelp API search failed for '{title}': {e}")
    except Exception as e:
        logger.error(f"Yelp API search failed for '{title}': {e}")
    return None


async def _yelp_api_reviews(business_id: str) -> list:
    """Fetch up to 3 reviews from Yelp Fusion API."""
    key = _get_yelp_key()
    if not key or not business_id:
        return []

    url = f"https://api.yelp.com/v3/businesses/{business_id}/reviews"
    headers = {"Authorization": f"Bearer {key}"}
    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
            resp = await client.get(url, headers=headers)
            resp.raise_for_status()
            data = resp.json()
            reviews = data.get("reviews", [])
            return [r.get("text", "").strip() for r in reviews if r.get("text")]
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 401:
            _mark_yelp_key_dead(key)
            return []
        logger.error(f"Yelp reviews API failed for '{business_id}': {e}")
    except Exception as e:
        logger.error(f"Yelp reviews API failed for '{business_id}': {e}")
    return []


async def _scrape_yelp_page(alias: str) -> dict:
    """Scrape the public Yelp business page for About and amenities."""
    if not alias:
        return {}

    url = f"https://www.yelp.com/biz/{alias}"
    try:
        async with httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT}, timeout=REQUEST_TIMEOUT
        ) as client:
            resp = await client.get(url)
            if resp.status_code != 200:
                return {}

            soup = BeautifulSoup(resp.text, "html.parser")
            result = {}

            # --- About section (multiple selector fallbacks) ---
            about_text = ""
            about_selectors = [
                'section[aria-label*="About"] p',
                'section h2:-soup-contains("About the Business") + div p',
                '[class*="about"] p',
                'p[class*="css-1p9ibgf"]',
                'p[class*="css-chan6m"]',
            ]
            for sel in about_selectors:
                el = soup.select_one(sel)
                if el:
                    text = el.get_text(strip=True)
                    if len(text) > 20:
                        about_text = text
                        break
            if about_text:
                result["about"] = about_text

            # --- Amenities / highlights ---
            amenities = []
            for li in soup.select("[class*='amenity'] li, [class*='highlight'] li"):
                text = li.get_text(strip=True)
                if text and len(text) < 100:
                    amenities.append(text)
            if amenities:
                result["amenities"] = list(set(amenities))[:10]

            # --- Price range ---
            price_el = soup.select_one("[class*='price-range']")
            if price_el:
                result["price"] = price_el.get_text(strip=True)

            # --- Hours ---
            hours = {}
            for row in soup.select("table[class*='hours'] tr, [class*='hours'] tr"):
                cells = row.find_all(["th", "td"])
                if len(cells) >= 2:
                    day = cells[0].get_text(strip=True)
                    time = cells[1].get_text(strip=True)
                    if day and time:
                        hours[day] = time
            if hours:
                result["hours"] = hours

            return result
    except Exception as e:
        logger.error(f"Yelp page scrape failed for '{alias}': {e}")
    return {}


async def _ddg_knowledge_search(title: str, address: str) -> str:
    """Search DuckDuckGo for knowledge-panel-style snippets."""
    query = f'"{title}" {address}'
    try:
        from duckduckgo_search import DDGS
        import asyncio
        await asyncio.sleep(random.uniform(1.0, 2.0))
        loop = asyncio.get_event_loop()
        results = await loop.run_in_executor(None, lambda: list(DDGS().text(query, max_results=5)))
        snippets = [r.get("body", "").strip() for r in results if len(r.get("body", "").strip()) > 30]
        return "\n".join(snippets[:3])
    except Exception as e:
        logger.error(f"DDG search failed for '{title}': {e}")
    return ""


async def _ddg_fallback_search(title: str, city: str) -> list:
    """Broad DuckDuckGo search using name + city only."""
    query = f'"{title}" {city} review' if city else f'"{title}" review'
    try:
        from duckduckgo_search import DDGS
        import asyncio
        await asyncio.sleep(random.uniform(1.5, 3.0))
        loop = asyncio.get_event_loop()
        results = await loop.run_in_executor(None, lambda: list(DDGS().text(query, max_results=10)))
        return [
            {"title": r.get("title", ""), "href": r.get("href", ""), "body": r.get("body", "")}
            for r in results
            if len(r.get("body", "").strip()) > 20 and r.get("href", "").startswith("http")
        ]
    except Exception as e:
        logger.error(f"DDG fallback search failed for '{title}': {e}")
    return []


def _score_text_relevance(text: str, target_title: str) -> int:
    """Score how relevant a paragraph is to the target business.
    
    Higher score = more likely to be about this specific business.
    """
    if not text or not target_title:
        return 0
    
    text_lower = text.lower()
    title_lower = target_title.lower()
    
    score = 0
    
    # Exact business name match (high weight)
    if title_lower in text_lower:
        score += 20
    
    # Partial word matches
    title_words = [w for w in title_lower.split() if len(w) > 3]
    for word in title_words:
        if word in text_lower:
            score += 5
    
    # Restaurant / food keywords (indicates it's about the business, not a directory)
    food_keywords = ["menu", "dish", "serves", "cuisine", "restaurant", "eatery", 
                     "dining", "chef", "specializes", "popular", "ordered", "ate"]
    for kw in food_keywords:
        if kw in text_lower:
            score += 3
    
    # Penalize generic directory text
    directory_keywords = ["yellow pages", "directory", "bbb.org", "chamber of commerce",
                          "list of", "top 10", "best restaurants in"]
    for kw in directory_keywords:
        if kw in text_lower:
            score -= 15
    
    return max(score, 0)


async def _scrape_ddg_result_page(url: str) -> str:
    """Scrape a single DDG result page and extract meaningful text."""
    try:
        async with httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT}, timeout=REQUEST_TIMEOUT
        ) as client:
            resp = await client.get(url, follow_redirects=True)
            if resp.status_code != 200:
                return ""
            
            soup = BeautifulSoup(resp.text, "html.parser")
            
            # Remove boilerplate
            for tag in soup.find_all(["script", "style", "nav", "footer", "header"]):
                tag.decompose()
            
            # Extract paragraphs
            paragraphs = []
            for p in soup.find_all("p"):
                text = p.get_text(strip=True)
                if len(text) > 40 and len(text) < 800:
                    paragraphs.append(text)
            
            # Also try article/main content divs
            for selector in ["article", "main", "[class*='content']", "[class*='article']"]:
                container = soup.select_one(selector)
                if container:
                    for p in container.find_all("p"):
                        text = p.get_text(strip=True)
                        if len(text) > 40 and len(text) < 800 and text not in paragraphs:
                            paragraphs.append(text)
                    break
            
            return "\n".join(paragraphs[:15])
    except Exception as e:
        logger.error(f"Failed to scrape DDG result {url}: {e}")
    return ""


async def _scrape_ddg_results(results: list, target_title: str) -> str:
    """Scrape top 3 DDG result pages and extract the most relevant text.
    
    Returns concatenated text from the best-scoring paragraphs.
    """
    if not results:
        return ""
    
    all_texts = []
    
    # Scrape up to 3 pages
    scrape_tasks = []
    for r in results[:3]:
        scrape_tasks.append(_scrape_ddg_result_page(r["href"]))
    
    scraped_texts = await asyncio.gather(*scrape_tasks)
    
    for text in scraped_texts:
        if not text:
            continue
        paragraphs = [p.strip() for p in text.split("\n") if len(p.strip()) > 40]
        for para in paragraphs:
            score = _score_text_relevance(para, target_title)
            if score >= 10:  # Threshold: must be fairly relevant
                all_texts.append(para)
    
    if not all_texts:
        return ""
    
    # Deduplicate and limit length
    seen = set()
    unique_texts = []
    for t in all_texts:
        # Simple dedup: first 60 chars as fingerprint
        fp = t[:60].lower()
        if fp not in seen:
            seen.add(fp)
            unique_texts.append(t)
    
    return "\n\n".join(unique_texts[:10])


def _is_na_result(descriptions: dict) -> bool:
    short = descriptions.get("short_description", "N/A")
    long = descriptions.get("long_description", "N/A")
    short_na = not short or short.upper() == "N/A" or short.strip() == ""
    long_na = not long or long.upper() == "N/A" or long.strip() == ""
    return short_na and long_na


async def enrich_no_website(
    title: str,
    address: str,
    status_callback=None,
) -> Optional[dict]:
    """Enrich a business that has no discoverable website.

    Returns a dict compatible with process_row_http/process_row_browser:
      {url, email, address, short_description, long_description}
    or None if enrichment failed.
    """
    if status_callback:
        status_callback(f"🎯 No-website enrichment: {title}")

    # ------------------------------------------------------------------
    # Step 1: Yelp API search
    # ------------------------------------------------------------------
    biz = await _yelp_api_search(title, address)
    if biz:
        # --- Yelp path (existing logic) ---
        biz_id = biz.get("id", "")
        alias = biz.get("alias", "")
        categories = [c.get("title", "") for c in biz.get("categories", [])]
        price = biz.get("price", "")
        rating = biz.get("rating", "")
        review_count = biz.get("review_count", "")
        phone = biz.get("display_phone", "")

        # Yelp reviews + page details (parallel)
        reviews_task = _yelp_api_reviews(biz_id)
        page_task = _scrape_yelp_page(alias)
        reviews, page_data = await asyncio.gather(reviews_task, page_task)

        # DuckDuckGo knowledge snippets
        ddg_snippets = await _ddg_knowledge_search(title, address)

        context = {
            "title": title,
            "address": address,
            "yelp_about": page_data.get("about", ""),
            "categories": ", ".join(categories),
            "amenities": ", ".join(page_data.get("amenities", [])),
            "price_range": price or page_data.get("price", ""),
            "hours": json.dumps(page_data.get("hours", {})) if page_data.get("hours") else "",
            "rating": str(rating) if rating else "",
            "review_count": str(review_count) if review_count else "",
            "phone": phone,
            "reviews": "\n".join(reviews),
            "google_description": ddg_snippets,
        }

        context = {k: v for k, v in context.items() if v and str(v).strip()}

        if any(v for k, v in context.items() if k not in ("title", "address")):
            descriptions = generate_no_website_descriptions(title, address, context)
            if descriptions and not _is_na_result(descriptions):
                if status_callback:
                    status_callback(f"✅ Enriched (no website): {title}")
                return {
                    "url": "N/A",
                    "email": "N/A",
                    "address": address or biz.get("location", {}).get("display_address", [""])[0] or "N/A",
                    "short_description": descriptions["short_description"],
                    "long_description": descriptions["long_description"],
                }

    # ------------------------------------------------------------------
    # Step 2: Yelp not found — try DDG fallback search
    # ------------------------------------------------------------------
    if status_callback:
        status_callback(f"🔍 DDG fallback search: {title}")

    city = _extract_city(address)
    ddg_results = await _ddg_fallback_search(title, city)

    # Try generating from DDG snippets first
    if ddg_results:
        snippet_text = "\n".join([r["body"] for r in ddg_results[:5]])
        if len(snippet_text.strip()) >= 50:
            descriptions = generate_ddg_only_descriptions(title, address, snippet_text)
            if descriptions and not _is_na_result(descriptions):
                if status_callback:
                    status_callback(f"✅ Enriched (DDG snippets): {title}")
                return {
                    "url": "N/A",
                    "email": "N/A",
                    "address": address or "N/A",
                    "short_description": descriptions["short_description"],
                    "long_description": descriptions["long_description"],
                }

    # ------------------------------------------------------------------
    # Step 3: Snippets not enough — scrape result pages
    # ------------------------------------------------------------------
    if status_callback:
        status_callback(f"\U0001f310 Scraping DDG result pages: {title}")

    scraped_text = await _scrape_ddg_results(ddg_results, title)

    if scraped_text and len(scraped_text.strip()) >= 100:
        descriptions = generate_ddg_only_descriptions(title, address, scraped_text)
        if descriptions and not _is_na_result(descriptions):
            if status_callback:
                status_callback(f"\u2705 Enriched (DDG pages): {title}")
            return {
                "url": "N/A",
                "email": "N/A",
                "address": address or "N/A",
                "short_description": descriptions["short_description"],
                "long_description": descriptions["long_description"],
            }

    # ------------------------------------------------------------------
    # All enrichment methods exhausted
    # ------------------------------------------------------------------
    if status_callback:
        status_callback(f"⚠️ No external data found for: {title}")
    return None
