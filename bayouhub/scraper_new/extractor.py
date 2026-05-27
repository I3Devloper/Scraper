import re
import json
import html as html_mod
import warnings
import trafilatura
from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning
from urllib.parse import urljoin

warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)

EMAIL_REGEX = r'[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,6}(?=[^a-zA-Z]|$)'
PHONE_REGEX = r'(?<!\d)[\+]?[(]?[0-9]{3}[)]?[-\s\.]?[0-9]{3}[-\s\.]?[0-9]{4}(?!\d)'

SOCIAL_DOMAINS = [
    'facebook.com', 'instagram.com', 'twitter.com', 'x.com',
    'linkedin.com', 'youtube.com', 'pinterest.com', 'tiktok.com',
]

BOILERPLATE_PATTERNS = [
    'cookie', 'privacy policy', 'terms of service', 'terms & conditions',
    'all rights reserved', 'subscribe to our newsletter', 'follow us on',
    '\u00a9 ', 'copyright', 'accept cookies', 'cookie consent', 'gdpr',
    'sign up for', 'join our mailing list', 'unsubscribe',
]

PRIORITY_SECTIONS = [
    'about', 'contact', 'service', 'product', 'team', 'location',
    'hours', 'gallery', 'portfolio', 'review', 'testimonial',
]


def _meta_text(tag) -> str:
    content = tag.get('content', '') if tag else ''
    return content.strip() if content else ''


def _decode_email_entities(text: str) -> str:
    """Decode common HTML entity email obfuscation patterns."""
    if not text:
        return text
    text = html_mod.unescape(text)
    text = text.replace(' [at] ', '@').replace('[at]', '@')
    text = text.replace(' [dot] ', '.').replace('[dot]', '.')
    text = text.replace(' (at) ', '@').replace('(at)', '@')
    text = text.replace(' (dot) ', '.').replace('(dot)', '.')
    return text


def _is_valid_phone_digits(digits: str) -> bool:
    """Validate a 10-digit phone number."""
    if len(digits) == 11 and digits.startswith('1'):
        digits = digits[1:]
    if len(digits) != 10:
        return False
    if digits[0] in ('0', '1') or digits[3] in ('0', '1'):
        return False
    return True


# =============================================================================
# SCHEMA.ORG JSON-LD EXTRACTION
# =============================================================================

def _extract_jsonld_items(soup) -> list:
    """Parse all JSON-LD blocks and flatten @graph arrays. Returns list of item dicts."""
    items = []
    for script in soup.find_all('script', type='application/ld+json'):
        try:
            data = json.loads(script.string)
            if isinstance(data, dict):
                if '@graph' in data and isinstance(data['@graph'], list):
                    items.extend(data['@graph'])
                else:
                    items.append(data)
            elif isinstance(data, list):
                items.extend(data)
        except (json.JSONDecodeError, AttributeError, TypeError):
            continue
    return items


def _extract_jsonld_address(item: dict) -> str:
    """Extract postal address from a JSON-LD item."""
    addr = item.get('address', {})
    if isinstance(addr, dict):
        return (addr.get('streetAddress', '') + ', ' +
                addr.get('addressLocality', '') + ', ' +
                addr.get('addressRegion', '') + ' ' +
                addr.get('postalCode', '')).strip(' ,')
    elif isinstance(addr, str):
        return addr
    return ''


def extract_jsonld_structured_data(html: str) -> dict:
    """Extract business info from all schema.org JSON-LD blocks.

    Returns a dict with keys: email, phone, url, description, name, address, price_range.
    Values are the best match across all JSON-LD items found.
    """
    soup = BeautifulSoup(html, 'html.parser')
    items = _extract_jsonld_items(soup)

    if not items:
        return {}

    result = {}

    # Target @types that represent a business or organization
    business_types = {
        'organization', 'localbusiness', 'restaurant', 'store', 'foodestablishment',
        'corporation', 'company', 'medicalbusiness', 'dentist', 'physician',
        'homeandconstructionbusiness', 'automotivebusiness', 'healthandbeautybusiness',
        'entertainmentbusiness', 'sportsactivitylocation', 'lodgingbusiness',
        'professionalservice', 'place', 'postaladdress',
    }

    for item in items:
        item_type = str(item.get('@type', '')).lower()

        # Email — from any business type
        email = item.get('email', '')
        if email and '@' in email:
            result.setdefault('email', email)

        # Phone
        telephone = item.get('telephone', '') or item.get('phone', '')
        if telephone:
            digits = re.sub(r'\D', '', telephone)
            if _is_valid_phone_digits(digits):
                result.setdefault('phone', telephone)

        # URL — prefer the business's own URL
        url = item.get('url', '') or item.get('sameAs', '')
        if isinstance(url, list):
            url = url[0] if url else ''
        if url and url.startswith('http'):
            result.setdefault('url', url)

        # Description
        desc = item.get('description', '')
        if desc and len(desc) > 30:
            result.setdefault('description', desc)

        # Name
        name = item.get('name', '')
        if name:
            result.setdefault('name', name)

        # Price range
        price = item.get('priceRange', '')
        if price:
            result.setdefault('price_range', price)

        # Address — only if item type matches business types
        if item_type in business_types:
            addr = _extract_jsonld_address(item)
            if addr and ',' in addr and len(addr) > 10:
                result.setdefault('address', addr)

        # Also check if address is on item itself (some schemas put it at top level)
        if 'address' in item and 'address' not in result:
            addr = _extract_jsonld_address(item)
            if addr and ',' in addr and len(addr) > 10:
                result['address'] = addr

    return result


# =============================================================================
# METADATA EXTRACTION
# =============================================================================

def extract_meta(html: str) -> dict:
    soup = BeautifulSoup(html, 'html.parser')
    return {
        'title': soup.title.string.strip() if soup.title and soup.title.string else '',
        'meta_desc': _meta_text(
            soup.find('meta', attrs={'name': 'description'})
            or soup.find('meta', attrs={'property': 'og:description'})
            or soup.find('meta', attrs={'name': 'og:description'})
        ),
        'og_title': _meta_text(soup.find('meta', attrs={'property': 'og:title'})),
        'og_site_name': _meta_text(soup.find('meta', attrs={'property': 'og:site_name'})),
        'h1': soup.h1.get_text(strip=True) if soup.h1 else '',
    }


# =============================================================================
# TEXT EXTRACTION
# =============================================================================

def clean_text(text: str) -> str:
    if not text:
        return ''
    lines = text.split('\n')
    cleaned = []
    for line in lines:
        stripped = line.strip()
        if len(stripped) < 15:
            continue
        lower = stripped.lower()
        if any(bp in lower for bp in BOILERPLATE_PATTERNS):
            continue
        if lower.startswith('\u00a9') or lower.startswith('&copy;'):
            continue
        cleaned.append(stripped)
    return '\n'.join(cleaned)


def preprocess_and_clean_html(html: str) -> str:
    """Preprocess and clean raw HTML by removing navigation, forms, scripts, cookies, and boilerplate."""
    if not html:
        return ""
    try:
        soup = BeautifulSoup(html, 'html.parser')
        # Remove common non-content tags
        for el in soup.find_all(['script', 'style', 'noscript', 'iframe', 'svg', 'path', 'link', 'form']):
            el.decompose()
            
        # Target classes/IDs associated with headers, navigation, footers, and GDPR/Cookies
        patterns = re.compile(
            r'(nav|menu|footer|header|cookie|gdpr|banner|popup|modal|newsletter|social-share|share-buttons)',
            re.IGNORECASE
        )
        
        # Decompose elements matching these class names or IDs
        for el in soup.find_all(attrs={'class': patterns}):
            el.decompose()
        for el in soup.find_all(attrs={'id': patterns}):
            el.decompose()
            
        return str(soup)
    except Exception as e:
        return html


def extract_text(html: str) -> str:
    cleaned_html = preprocess_and_clean_html(html)
    text = trafilatura.extract(cleaned_html, include_links=False, include_images=False,
                               include_tables=True, favor_precision=True)
    if not text:
        soup = BeautifulSoup(cleaned_html, 'html.parser')
        text = soup.get_text(separator='\n', strip=True)
    return clean_text(text) if text else ""


# =============================================================================
# EMAIL EXTRACTION
# =============================================================================

def _email_from_body_text(soup) -> list:
    """Extract emails from visible page text."""
    body = soup.get_text()
    decoded = _decode_email_entities(body)
    return list(set(re.findall(EMAIL_REGEX, decoded)))


def _email_from_mailto_links(soup) -> list:
    """Extract emails from mailto: href attributes."""
    emails = []
    for a in soup.find_all('a', href=True):
        href = a['href'].strip()
        if href.startswith('mailto:'):
            email = href[7:].split('?')[0].strip()
            decoded = _decode_email_entities(email)
            found = re.findall(EMAIL_REGEX, decoded)
            emails.extend(found)
    return list(set(emails))


def _email_from_labels(soup) -> list:
    """Extract emails from labels like 'Email: contact@business.com'."""
    emails = []
    text = soup.get_text()
    # Patterns: Email:, E-mail:, Contact:, Contact us at
    label_patterns = [
        r'(?:email|e-mail|contact)\s*(?:us\s*at)?\s*[:\-]?\s*([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,6})',
        r'(?:send\s*(?:us\s*)?(?:an\s*)?email\s*(?:to)?)[:\s]*([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,6})',
    ]
    for pattern in label_patterns:
        matches = re.finditer(pattern, text, re.IGNORECASE)
        for m in matches:
            emails.append(m.group(1))
    return list(set(emails))


def _email_from_obfuscation(soup) -> list:
    """Extract emails from obfuscated patterns: [at], (at), at, dot."""
    emails = []
    text = soup.get_text()
    # Pattern: name [at] domain [dot] tld
    obf_patterns = [
        r'([a-zA-Z0-9._%+-]+)\s*\[at\]\s*([a-zA-Z0-9.-]+)\s*\[dot\]\s*([a-zA-Z]{2,6})',
        r'([a-zA-Z0-9._%+-]+)\s*\(at\)\s*([a-zA-Z0-9.-]+)\s*\(dot\)\s*([a-zA-Z]{2,6})',
        r'([a-zA-Z0-9._%+-]+)\s+at\s+([a-zA-Z0-9.-]+)\s+dot\s+([a-zA-Z]{2,6})',
    ]
    for pattern in obf_patterns:
        matches = re.finditer(pattern, text, re.IGNORECASE)
        for m in matches:
            email = f"{m.group(1)}@{m.group(2)}.{m.group(3)}"
            emails.append(email)
    return list(set(emails))


def _email_from_jsonld(soup) -> list:
    """Extract emails from schema.org JSON-LD (including nested objects)."""
    items = _extract_jsonld_items(soup)
    emails = []

    def _scan_item(item):
        if isinstance(item, dict):
            for key, val in item.items():
                if key.lower() in ('email', 'contactpoint') and isinstance(val, str) and '@' in val:
                    found = re.findall(EMAIL_REGEX, val)
                    emails.extend(found)
                elif isinstance(val, dict):
                    _scan_item(val)
                elif isinstance(val, list):
                    for v in val:
                        _scan_item(v)
        elif isinstance(item, list):
            for v in item:
                _scan_item(v)

    for item in items:
        _scan_item(item)
    return list(set(emails))


def extract_emails(html: str) -> list:
    """Extract emails from body text, mailto: links, labels, obfuscation, and JSON-LD."""
    soup = BeautifulSoup(html, 'html.parser')

    all_emails = []
    all_emails.extend(_email_from_body_text(soup))
    all_emails.extend(_email_from_mailto_links(soup))
    all_emails.extend(_email_from_labels(soup))
    all_emails.extend(_email_from_obfuscation(soup))
    all_emails.extend(_email_from_jsonld(soup))

    valid = []
    for e in set(all_emails):
        lower = e.lower()
        if any(lower.endswith(ext) for ext in ['.png', '.jpg', '.gif', '.svg', '.css', '.js', '.webp']):
            continue
        if len(e) > 60:
            continue
        valid.append(e)
    return valid


# =============================================================================
# PHONE EXTRACTION
# =============================================================================

def _phone_from_body_text(soup) -> list:
    """Extract phones from visible text."""
    body = soup.get_text()
    return list(set(re.findall(PHONE_REGEX, body)))


def _phone_from_tel_links(soup) -> list:
    """Extract phones from tel: href attributes."""
    phones = []
    for a in soup.find_all('a', href=True):
        href = a['href'].strip()
        if href.startswith('tel:'):
            number = href[4:].strip()
            digits = re.sub(r'\D', '', number)
            if _is_valid_phone_digits(digits):
                phones.append(number)
    return list(set(phones))


def _phone_from_jsonld(soup) -> list:
    """Extract phones from schema.org JSON-LD."""
    items = _extract_jsonld_items(soup)
    phones = []
    for item in items:
        telephone = item.get('telephone', '') or item.get('phone', '')
        if telephone:
            phones.append(telephone)
    return list(set(phones))


def extract_phones(html: str) -> list:
    """Extract phones from body text, tel: links, and JSON-LD."""
    soup = BeautifulSoup(html, 'html.parser')

    all_phones = []
    all_phones.extend(_phone_from_body_text(soup))
    all_phones.extend(_phone_from_tel_links(soup))
    all_phones.extend(_phone_from_jsonld(soup))

    valid = []
    for p in set(all_phones):
        digits = re.sub(r'\D', '', p)
        if _is_valid_phone_digits(digits):
            valid.append(p.strip())
    return valid


# =============================================================================
# ADDRESS EXTRACTION
# =============================================================================

def extract_address(html: str) -> str:
    soup = BeautifulSoup(html, 'html.parser')

    # Schema.org JSON-LD (primary source)
    for item in _extract_jsonld_items(soup):
        if 'address' in item:
            addr = _extract_jsonld_address(item)
            if addr and ',' in addr and len(addr) > 10:
                return addr

    # Microdata fallback
    for el in soup.find_all(attrs={'itemprop': 'address'}):
        text = el.get_text(strip=True)
        if text and len(text) > 10:
            return text

    for el in soup.find_all(attrs={'itemprop': 'streetAddress'}):
        text = el.get_text(strip=True)
        if text and len(text) > 5:
            return text

    return ""


# =============================================================================
# SOCIAL LINKS
# =============================================================================

def extract_social_links(html: str, base_url: str) -> list:
    soup = BeautifulSoup(html, 'html.parser')
    social = []
    for a in soup.find_all('a', href=True):
        href = a['href']
        if any(domain in href for domain in SOCIAL_DOMAINS):
            full_url = urljoin(base_url, href)
            if full_url not in social:
                social.append(full_url)
    
    if not social:
        # Regex fallback for plain text / markdown
        pattern = r'https?://[^\s)\]]+'
        urls = re.findall(pattern, html)
        for url in urls:
            url_clean = url.rstrip('.,;:"\'()[]{}')
            if any(domain in url_clean.lower() for domain in SOCIAL_DOMAINS):
                full_url = urljoin(base_url, url_clean)
                if full_url not in social:
                    social.append(full_url)
    return social


# =============================================================================
# MAIN EXTRACTOR
# =============================================================================

def extract_all(html: str, url: str) -> dict:
    meta = extract_meta(html)
    jsonld = extract_jsonld_structured_data(html)

    return {
        'url': url,
        'title': meta['title'],
        'h1': meta['h1'],
        'meta_desc': meta['meta_desc'],
        'og_title': meta['og_title'],
        'og_site_name': meta['og_site_name'],
        'text': extract_text(html),
        'emails': extract_emails(html),
        'phones': extract_phones(html),
        'address': extract_address(html),
        'social': extract_social_links(html, url),
        'jsonld_url': jsonld.get('url', ''),
        'jsonld_description': jsonld.get('description', ''),
        'jsonld_name': jsonld.get('name', ''),
        'jsonld_price_range': jsonld.get('price_range', ''),
    }
