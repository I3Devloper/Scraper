import json
import re as _re
import sys
import time
from openai import OpenAI

from logging_config import get_logger, log_business_event

logger = get_logger("llm_client")

from config import (
    OPENROUTER_API_KEY, OPENROUTER_API_KEYS, MODELS,
    OPENROUTER_MODELS, GROQ_MODELS, GROQ_API_KEY, GROQ_BASE_URL, GROQ_TIMEOUT,
    MODEL_FAILURE_THRESHOLD, MODEL_COOLDOWN_SECONDS,
    MIN_LLM_INTERVAL, LLM_COOLDOWN_ON_429,
    NA_RETRY_COOLDOWN,
    SKIP_OPENROUTER_ON_401,
)
from analytics import record_llm_call


# ── Per-key health tracking ──────────────────────────────────────────────────
_key_health = {}
_openrouter_dead = False  # True when all OpenRouter keys have failed 401


def _mark_openrouter_dead():
    global _openrouter_dead
    _openrouter_dead = True
    logger.error("ALL OpenRouter keys dead — skipping OpenRouter models for this session")


def _is_openrouter_alive() -> bool:
    return not (_openrouter_dead and SKIP_OPENROUTER_ON_401)


def _key_id(model: str, key_index: int, is_groq: bool = False) -> str:
    provider = "groq" if is_groq else "openrouter"
    return f"{provider}#{key_index + 1}"


def _mark_key_dead(key_id: str, reason: str):
    _key_health[key_id] = {'dead': True, 'reason': reason, 'since': time.time()}
    dead_keys = sum(1 for v in _key_health.values() if v.get('dead'))
    total_keys = len(OPENROUTER_API_KEYS) if OPENROUTER_API_KEYS else 1
    if dead_keys >= total_keys and total_keys > 0:
        _mark_openrouter_dead()
    logger.error(f"Key {key_id} marked dead: {reason}")


def _is_key_alive(key_id: str) -> bool:
    return not _key_health.get(key_id, {}).get('dead', False)


def _extract_json(raw: str) -> str:
    """Extract raw JSON string from LLM response, handling markdown wrappers.

    Handles:
      - ```json\n{...}\n```
      - ```\n{...}\n```
      - Bare JSON {...}
    """
    if not raw:
        return ""
    text = raw.strip()
    # Look for fenced code block
    if text.startswith("```"):
        lines = text.splitlines()
        # Drop first line (```json or ```)
        cleaned_lines = []
        for line in lines[1:]:
            if line.strip().startswith("```"):
                break
            cleaned_lines.append(line)
        text = "\n".join(cleaned_lines).strip()
    return text


def _extract_partial_json(raw: str) -> dict:
    """Try to salvage partial JSON if the LLM was truncated mid-response."""
    if not raw:
        return {}
    # Try raw_decode which stops at first valid JSON object
    try:
        decoder = json.JSONDecoder()
        obj, idx = decoder.raw_decode(raw)
        if isinstance(obj, dict):
            return obj
    except (json.JSONDecodeError, ValueError):
        pass
    # Fallback: regex extract short_description and long_description
    result = {}
    # Match complete quoted values
    short_match = _re.search(r'"short_description"\s*[:=]\s*"([^"]*)"', raw)
    if short_match:
        result['short_description'] = short_match.group(1)
    long_match = _re.search(r'"long_description"\s*[:=]\s*"([^"]*)"', raw)
    if long_match:
        result['long_description'] = long_match.group(1)
    # Handle truncated string values (no closing ") — capture to end of line/string
    if 'long_description' not in result:
        trunc_match = _re.search(r'"long_description"\s*[:=]\s*"((?:[^"\\]|\\.)*)$', raw, _re.DOTALL)
        if trunc_match:
            candidate = trunc_match.group(1).rstrip()
            if len(candidate) >= 40:
                result['long_description'] = candidate
    if 'short_description' not in result:
        trunc_match = _re.search(r'"short_description"\s*[:=]\s*"((?:[^"\\]|\\.)*)$', raw, _re.DOTALL)
        if trunc_match:
            candidate = trunc_match.group(1).rstrip()
            if len(candidate) >= 10:
                result['short_description'] = candidate
    return result


DESCRIPTION_PROMPT = """You are a business description writer. Given content from a business website, generate:

1. short_description: 1-2 sentence summary of what the business does
2. long_description: Detailed paragraph (150-250 words) about the business, its services, location, and what makes it unique

Rules:
- If the content is not related to the business title, use the title and address to write something relevant
- If no useful information is found, return "N/A" for both fields
- Do not invent information not present in the content
- Write in a professional, marketing-friendly tone

Return ONLY a JSON object with these two fields."""

NO_WEBSITE_PROMPT = """You are a local business description writer.

Business: {title}
Address: {address}

This business does not have an official website. Here is everything we know from public sources:

{yelp_context}

Generate:
1. short_description: 1-2 sentence summary
2. long_description: 150-250 words about the business

Rules:
- Use ONLY the information provided above
- Do not invent facts not present in the sources
- If customer reviews mention specific dishes or specialties, highlight them
- Describe the atmosphere based on reviewer comments
- If information is sparse, write an honest, brief description
- Write in a professional, local-guide tone
- Return ONLY a JSON object with 'short_description' and 'long_description' fields"""

DDG_ONLY_PROMPT = """You are a local business description writer.

Business: {title}
Address: {address}

No official website or Yelp page was found. Here is what we found from web search results:

{search_context}

Generate:
1. short_description: 1-2 sentence summary
2. long_description: 150-250 words about the business

Rules:
- Use ONLY the information above
- If sparse, write a shorter but honest description
- Do not invent specific dishes, hours, or services not mentioned
- Write in a professional, local-guide tone
- Return ONLY a JSON object with 'short_description' and 'long_description' fields"""

_key_index = 0
session_requests = 0  # total OpenRouter requests this session

model_health = {m: {
    'failures': 0, 'last_failure': 0, 'successes': 0, 'requests': 0,
    'last_429': 0, 'last_used': 0, 'empty_count': 0, 'incompatible': False,
    'na_count': 0,
} for m in MODELS}
model_index = 0


def get_client(model: str = None):
    """Returns (OpenAI_client, key_id_string) or (None, key_id) if provider dead."""
    if model and model in GROQ_MODELS:
        key_id = _key_id(model, 0, is_groq=True)
        client = OpenAI(
            base_url=GROQ_BASE_URL,
            api_key=GROQ_API_KEY,
            timeout=GROQ_TIMEOUT,
            max_retries=1,
        )
        return (client, key_id)

    if not _is_openrouter_alive():
        return (None, "openrouter#dead")

    global _key_index
    keys = OPENROUTER_API_KEYS if OPENROUTER_API_KEYS else [OPENROUTER_API_KEY]
    # Skip dead keys
    alive_keys = [(i, k) for i, k in enumerate(keys) if _is_key_alive(_key_id(model, i))]
    if not alive_keys:
        # All keys dead — mark provider dead
        _mark_openrouter_dead()
        return (None, "openrouter#all-dead")

    key_index, key = alive_keys[_key_index % len(alive_keys)]
    _key_index += 1
    key_id = _key_id(model, key_index)
    client = OpenAI(
        base_url="https://openrouter.ai/api/v1",
        api_key=key,
        timeout=45,
        max_retries=1,
        default_headers={
            "HTTP-Referer": "https://la-datascraper.local",
            "X-Title": "LA DataScraper",
        },
    )
    return (client, key_id)


def is_model_healthy(model: str) -> bool:
    health = model_health[model]
    if health['incompatible']:
        return False
    if health['failures'] >= MODEL_FAILURE_THRESHOLD:
        elapsed = time.time() - health['last_failure']
        if elapsed < MODEL_COOLDOWN_SECONDS:
            return False
        health['failures'] = 0
    return True


def record_model_success(model: str):
    model_health[model]['failures'] = 0
    model_health[model]['empty_count'] = 0
    model_health[model]['successes'] += 1
    model_health[model]['requests'] += 1


def record_model_failure(model: str, is_429: bool = False):
    model_health[model]['failures'] += 1
    model_health[model]['last_failure'] = time.time()
    if is_429:
        model_health[model]['last_429'] = time.time()


def record_model_empty(model: str):
    model_health[model]['empty_count'] += 1
    if model_health[model]['empty_count'] >= 2:
        model_health[model]['incompatible'] = True
        logger.warning(f"Marked {model} incompatible (empty responses)")


def record_model_incompatible(model: str):
    model_health[model]['incompatible'] = True
    logger.warning(f"Marked {model} incompatible (format error)")


def _throttle_model(model: str):
    """Sleep if this model was used too recently."""
    last_used = model_health[model]['last_used']
    elapsed = time.time() - last_used
    if elapsed < MIN_LLM_INTERVAL:
        sleep_for = MIN_LLM_INTERVAL - elapsed
        time.sleep(sleep_for)
    model_health[model]['last_used'] = time.time()


def get_healthy_model() -> str:
    global model_index
    for _ in range(len(MODELS)):
        model = MODELS[model_index]
        model_index = (model_index + 1) % len(MODELS)
        if is_model_healthy(model):
            return model
    return MODELS[model_index]


def rotate_model():
    global model_index
    model_index = (model_index + 1) % len(MODELS)
    return MODELS[model_index]


def current_model():
    return MODELS[model_index]


MAX_LLM_CONTEXT_CHARS = 6000  # Hard cap to avoid 413 errors


def _truncate_context(page_summaries: str, max_chars: int = MAX_LLM_CONTEXT_CHARS) -> str:
    """Intelligently truncate page summaries to fit within LLM context limits.

    Priority: homepage content first, then contact page, then others.
    """
    if len(page_summaries) <= max_chars:
        return page_summaries

    sections = page_summaries.split("\n\n")
    # Identify priority sections
    homepage_sections = []
    contact_sections = []
    other_sections = []

    for section in sections:
        lower = section.lower()
        if '---' in section and any(k in lower for k in ['home', 'index', 'welcome', 'about']):
            homepage_sections.append(section)
        elif '---' in section and any(k in lower for k in ['contact', 'reach', 'location']):
            contact_sections.append(section)
        else:
            other_sections.append(section)

    result_parts = []
    current_len = 0

    # Add homepage sections in full
    for sec in homepage_sections:
        if current_len + len(sec) + 2 <= max_chars:
            result_parts.append(sec)
            current_len += len(sec) + 2
        else:
            # Truncate this section to fit
            remaining = max_chars - current_len - 2
            if remaining > 100:
                result_parts.append(sec[:remaining])
            break

    # Add contact sections
    for sec in contact_sections:
        if current_len + len(sec) + 2 <= max_chars:
            result_parts.append(sec)
            current_len += len(sec) + 2
        else:
            remaining = max_chars - current_len - 2
            if remaining > 100:
                result_parts.append(sec[:remaining])
            break

    # Fill remaining with other sections (truncated to 500 chars each)
    for sec in other_sections:
        if current_len + len(sec) + 2 <= max_chars:
            result_parts.append(sec)
            current_len += len(sec) + 2
        else:
            remaining = max_chars - current_len - 2
            if remaining > 100:
                result_parts.append(sec[:remaining])
            break

    return "\n\n".join(result_parts)


def summarize_pages(page_data_list: list) -> str:
    """Build a structured content block from extracted pages.

    Includes page metadata (title, h1, meta description) and full body text.
    Pages with meaningful content are labeled with their section/heading.
    """
    sections = []

    for i, page in enumerate(page_data_list):
        text = page.get('text', '')
        if not text or len(text.strip()) < 20:
            continue  # skip pages with no useful content

        # Build page label from metadata
        label_parts = []
        h1 = page.get('h1', '').strip()
        title = page.get('title', '').strip()
        meta_desc = page.get('meta_desc', '').strip()

        if h1:
            label_parts.append(h1)
        elif title:
            # Clean title — remove site name suffix like " | Company Name"
            clean_title = title.split(' | ')[0].split(' - ')[0].split(' — ')[0]
            label_parts.append(clean_title)

        label = label_parts[0] if label_parts else f'Page {i + 1}'

        # Build section
        section = f"--- {label} ---\n"
        if meta_desc and len(meta_desc) > 20:
            section += f"[Meta: {meta_desc}]\n"
        section += text

        sections.append(section)

    if not sections:
        return "No content available"

    return "\n\n".join(sections)


def get_healthy_model_from_list(models: list) -> str:
    for model in models:
        if is_model_healthy(model):
            return model
    return None


LONG_DESCRIPTION_PROMPT = """You are a business description writer.

Business: {title}
Address: {address}

Short description: {short_description}

Expand the short description above into a detailed paragraph (150-250 words) about the business, its services, location, and what makes it unique.

Rules:
- Use ONLY the information implied by the short description
- Do not invent facts not present
- Write in a professional, marketing-friendly tone

Return ONLY a JSON object with a single field: 'long_description'."""


def generate_descriptions(title: str, address: str, page_summaries: str) -> dict:
    if not page_summaries or len(page_summaries.strip()) < 20:
        return {'short_description': 'N/A', 'long_description': 'N/A'}

    # Truncate to avoid 413 errors
    page_summaries = _truncate_context(page_summaries)

    context = f"Business: {title}\nAddress: {address}\n\nPage content:\n{page_summaries}"

    # Phase 1: OpenRouter models (skip if provider is dead)
    if _is_openrouter_alive():
        result = _try_models(OPENROUTER_MODELS, context)
        if result:
            return result

    # Phase 2: Groq models (fallback)
    result = _try_models(GROQ_MODELS, context)
    if result:
        return result

    return {'short_description': 'N/A', 'long_description': 'N/A'}


def generate_no_website_descriptions(title: str, address: str, context: dict) -> dict:
    """Generate descriptions for businesses without a website using external data."""
    # Build human-readable context lines
    lines = []
    if context.get("categories"):
        lines.append(f"Categories: {context['categories']}")
    if context.get("price_range"):
        lines.append(f"Price Range: {context['price_range']}")
    if context.get("rating") and context.get("review_count"):
        lines.append(f"Yelp Rating: {context['rating']} stars ({context['review_count']} reviews)")
    if context.get("phone"):
        lines.append(f"Phone: {context['phone']}")
    if context.get("yelp_about"):
        lines.append(f"About (from Yelp): {context['yelp_about']}")
    if context.get("amenities"):
        lines.append(f"Amenities: {context['amenities']}")
    if context.get("hours"):
        lines.append(f"Hours: {context['hours']}")
    if context.get("reviews"):
        lines.append(f"Customer Reviews:\n{context['reviews']}")
    if context.get("google_description"):
        lines.append(f"Additional Info:\n{context['google_description']}")

    yelp_context = "\n".join(lines)
    if not yelp_context.strip():
        return {'short_description': 'N/A', 'long_description': 'N/A'}

    system = NO_WEBSITE_PROMPT.format(title=title, address=address, yelp_context="[see user message]")
    user_content = yelp_context

    # Phase 1: OpenRouter (skip if provider dead)
    if _is_openrouter_alive():
        result = _try_models(OPENROUTER_MODELS, user_content, system_prompt=system, title=title, address=address)
        if result:
            return result

    # Phase 2: Groq fallback
    result = _try_models(GROQ_MODELS, user_content, system_prompt=system, title=title, address=address)
    if result:
        return result

    return {'short_description': 'N/A', 'long_description': 'N/A'}


def generate_ddg_only_descriptions(title: str, address: str, search_context: str) -> dict:
    """Generate descriptions when only DDG search results are available."""
    if not search_context or len(search_context.strip()) < 50:
        return {'short_description': 'N/A', 'long_description': 'N/A'}

    # Truncate to avoid 413
    search_context = _truncate_context(search_context, max_chars=4000)

    system = DDG_ONLY_PROMPT.format(title=title, address=address, search_context="[see user message]")

    # Phase 1: OpenRouter (skip if provider dead)
    if _is_openrouter_alive():
        result = _try_models(OPENROUTER_MODELS, search_context, system_prompt=system, title=title, address=address)
        if result:
            return result

    # Phase 2: Groq fallback
    result = _try_models(GROQ_MODELS, search_context, system_prompt=system, title=title, address=address)
    if result:
        return result

    return {'short_description': 'N/A', 'long_description': 'N/A'}


def _try_models(models: list, context: str, system_prompt: str = None, title: str = "", address: str = "") -> dict:
    global session_requests
    tried = set()
    na_retries = 0

    NA_PATTERNS = {'N/A', 'NONE', 'NOT AVAILABLE', 'NOT APPLICABLE', 'NO INFO', 'UNKNOWN'}

    def _is_na_result(short_desc: str, long_desc: str) -> bool:
        def _na(text: str) -> bool:
            if not text:
                return True
            t = text.strip().upper()
            if not t:
                return True
            if t in NA_PATTERNS:
                return True
            if len(t) <= 3 and all(c in '.-*• ' for c in t):
                return True
            return False
        return _na(short_desc) and _na(long_desc)

    def _call_llm_for_long(original_model: str, short_desc: str, title: str, address: str) -> str:
        """Make a focused second call to generate only the long_description.

        Tries up to 3 different healthy models (avoids reusing the one that truncated).
        """
        prompt = LONG_DESCRIPTION_PROMPT.format(title=title, address=address, short_description=short_desc)
        tried_models = {original_model}
        candidates = [m for m in models if m not in tried_models and is_model_healthy(m)]
        candidates = candidates[:3]

        for attempt_model in [original_model] + candidates:
            if attempt_model in tried_models and attempt_model != original_model:
                continue
            tried_models.add(attempt_model)

            client, key_id = get_client(attempt_model)
            if client is None:
                logger.error(f"_call_llm_for_long: client is None for {attempt_model} ({key_id}) — provider dead")
                continue

            _throttle_model(attempt_model)
            try:
                resp = client.chat.completions.create(
                    model=attempt_model,
                    messages=[
                        {"role": "system", "content": prompt},
                        {"role": "user", "content": "Generate the long_description JSON."}
                    ],
                    response_format={"type": "json_object"},
                    timeout=30,
                    max_tokens=512,
                )
                content = resp.choices[0].message.content
                if content:
                    extracted = _extract_json(content)
                    obj = json.loads(extracted)
                    long_val = obj.get('long_description', 'N/A')
                    if long_val and long_val.upper() not in ('N/A', ''):
                        return long_val
                    logger.warning(f"_call_llm_for_long: got N/A long_description from {attempt_model} ({key_id})")
                else:
                    logger.warning(f"_call_llm_for_long: empty response from {attempt_model} ({key_id})")
            except json.JSONDecodeError as jde:
                logger.error(f"_call_llm_for_long: JSON parse error from {attempt_model} ({key_id}): {str(jde)[:80]}")
            except Exception as e:
                err_str = str(e)
                is_401 = '401' in err_str or 'unauthorized' in err_str.lower()
                if is_401:
                    _mark_key_dead(key_id, "401 in _call_llm_for_long")
                logger.error(f"_call_llm_for_long: error from {attempt_model} ({key_id}): {err_str[:80]}")
        return 'N/A'

    prompt_text = system_prompt if system_prompt else DESCRIPTION_PROMPT

    for _ in range(len(models)):
        model = get_healthy_model_from_list(models)
        if not model or model in tried:
            break
        tried.add(model)

        client, key_id = get_client(model)
        if client is None:
            # Provider is dead — skip this model
            continue
        _throttle_model(model)

        start = time.time()
        # Groq models have smaller context windows — truncate aggressively (use local copy)
        model_context = _truncate_context(context, max_chars=2000) if model in GROQ_MODELS else context

        try:
            response = client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": prompt_text},
                    {"role": "user", "content": model_context}
                ],
                response_format={"type": "json_object"},
                timeout=30,
                max_tokens=1024,
            )
            session_requests += 1
            model_health[model]['requests'] += 1
            content = response.choices[0].message.content
            if not content:
                logger.warning(f"Empty response from {model} ({key_id})")
                record_model_empty(model)
                record_model_failure(model)
                record_llm_call(model, success=False, latency_ms=(time.time() - start) * 1000)
                continue

            # Try full parse first
            try:
                result = json.loads(_extract_json(content))
            except json.JSONDecodeError:
                # Try partial extraction for truncated responses
                result = _extract_partial_json(content)
                if not result:
                    logger.error(f"Invalid JSON from {model} ({key_id}) — raw: {content[:200]!r}")
                    record_model_failure(model)
                    record_llm_call(model, success=False, latency_ms=(time.time() - start) * 1000)
                    continue

            short = result.get('short_description', 'N/A')
            long = result.get('long_description', 'N/A')

            # If short exists but long is missing/truncated, do a second focused call
            if short and short.upper() not in ('N/A', '') and (not long or long.upper() in ('N/A', '')):
                logger.info(f"Short desc OK but long missing from {model} ({key_id}), requesting long_description...")
                long = _call_llm_for_long(model, short, title, address)
                result['long_description'] = long

            if _is_na_result(short, long):
                na_retries += 1
                model_health[model]['na_count'] += 1
                record_llm_call(model, success=False, latency_ms=(time.time() - start) * 1000)
                logger.warning(f"Both desc N/A from {model} ({key_id}) (N/A #{na_retries}), trying next model...")
                time.sleep(NA_RETRY_COOLDOWN)
                continue

            record_model_success(model)
            record_llm_call(model, success=True, latency_ms=(time.time() - start) * 1000)
            time.sleep(2)
            return {
                'short_description': short if short else 'N/A',
                'long_description': long if long else 'N/A',
            }

        except Exception as e:
            err_str = str(e)
            is_401 = '401' in err_str or 'unauthorized' in err_str.lower() or 'user not found' in err_str.lower()
            is_429 = '429' in err_str or 'rate limit' in err_str.lower()
            is_413 = '413' in err_str or 'request too large' in err_str.lower() or 'too large' in err_str.lower()
            is_402 = '402' in err_str or 'payment required' in err_str.lower() or 'provider returned error' in err_str.lower()
            is_400 = '400' in err_str or 'bad request' in err_str.lower()

            if is_401:
                logger.error(f"401 Unauthorized from {model} ({key_id}) — marking key dead")
                _mark_key_dead(key_id, "401 Unauthorized")
                record_model_failure(model)
                record_llm_call(model, success=False, latency_ms=(time.time() - start) * 1000)
                continue

            if is_413:
                logger.error(f"413 Request too large from {model} ({key_id}) — context was {len(context)} chars")
                record_model_failure(model)
                record_llm_call(model, success=False, latency_ms=(time.time() - start) * 1000)
                # Don't retry with same model — context is already truncated
                continue

            if is_400:
                logger.error(f"Format error (400) from {model} ({key_id}) — marking incompatible")
                record_model_incompatible(model)
                record_model_failure(model)
                record_llm_call(model, success=False, latency_ms=(time.time() - start) * 1000)
                continue

            if is_429 or is_402:
                logger.warning(f"Rate limited: {model} ({key_id})")
                backoff = 2
                final_is_429 = True
                for attempt in range(3):
                    time.sleep(backoff)
                    try:
                        retry_client, retry_key = get_client(model)
                        response = retry_client.chat.completions.create(
                            model=model,
                            messages=[
                                {"role": "system", "content": prompt_text},
                                {"role": "user", "content": model_context}
                            ],
                            response_format={"type": "json_object"},
                            timeout=30,
                            max_tokens=1024,
                        )
                        session_requests += 1
                        model_health[model]['requests'] += 1
                        content = response.choices[0].message.content
                        if not content:
                            record_model_empty(model)
                            break
                        try:
                            result = json.loads(_extract_json(content))
                        except json.JSONDecodeError:
                            result = _extract_partial_json(content)
                            if not result:
                                break

                        short = result.get('short_description', 'N/A')
                        long = result.get('long_description', 'N/A')

                        # Salvage long_description if needed
                        if short and short.upper() not in ('N/A', '') and (not long or long.upper() in ('N/A', '')):
                            long = _call_llm_for_long(model, short, title, address)
                            result['long_description'] = long

                        if _is_na_result(short, long):
                            na_retries += 1
                            model_health[model]['na_count'] += 1
                            record_llm_call(model, success=False, latency_ms=(time.time() - start) * 1000)
                            logger.warning(f"Both desc N/A after 429 retry (N/A #{na_retries}), trying next model...")
                            time.sleep(NA_RETRY_COOLDOWN)
                            break

                        record_model_success(model)
                        record_llm_call(model, success=True, latency_ms=(time.time() - start) * 1000)
                        time.sleep(2)
                        return {
                            'short_description': short if short else 'N/A',
                            'long_description': long if long else 'N/A',
                        }
                    except Exception as retry_err:
                        retry_str = str(retry_err)
                        if '429' not in retry_str and 'rate limit' not in retry_str.lower():
                            logger.error(f"Error with {model} ({retry_key}) (retry {attempt + 1}): {retry_str[:80]}")
                            final_is_429 = False
                            break
                        logger.warning(f"Rate limited again: {model} ({retry_key}) (retry {attempt + 1})")
                        backoff *= 2
                record_model_failure(model, is_429=final_is_429)
                record_llm_call(model, success=False, latency_ms=(time.time() - start) * 1000)
                continue
            else:
                logger.error(f"Error with {model} ({key_id}): {err_str[:80]}")
            record_model_failure(model, is_429=is_429)
            record_llm_call(model, success=False, latency_ms=(time.time() - start) * 1000)
            continue

    return None


def get_model_stats() -> dict:
    stats = {}
    for model, health in model_health.items():
        total = health['successes'] + health['failures']
        if total > 0 or health['requests'] > 0:
            stats[model] = {
                'successes': health['successes'],
                'failures': health['failures'],
                'requests': health['requests'],
                'healthy': is_model_healthy(model),
                'last_429': health['last_429'],
                'incompatible': health['incompatible'],
                'empty_count': health['empty_count'],
                'na_count': health['na_count'],
            }
    stats['_session_total'] = session_requests
    return stats
