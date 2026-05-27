# LA DataScraper

A complete pipeline for scraping business listings from Yelp and enriching them with AI-generated descriptions, emails, and URLs. Built for collecting comprehensive business data across Louisiana (and any other US state).

---

## 🆕 New User? Start Here!

**Never used Python before?** No problem. This project can be installed with just two double-clicks.

**→ Read [`INSTALL.md`](INSTALL.md) for a complete beginner-friendly guide**

It covers:
- One-click installation (no command line needed)
- Where to get free API keys (with step-by-step screenshots)
- How to launch the app
- Troubleshooting common errors

---

## What This Does

1. **Search Yelp** for businesses by category and city
2. **Deduplicate and merge** new listings with your master database
3. **Enrich with AI** — discover websites, extract emails, generate short & long descriptions
4. **Merge everything** into a single final CSV with categories and history

## Quick Start (For Developers)

### 1. Install Requirements

```bash
# Create virtual environment (recommended)
python -m venv venv

# Activate it
# Windows:
venv\Scripts\activate
# macOS/Linux:
source venv/bin/activate

# Install dependencies
pip install -r requirements.txt

# Install Playwright browsers (needed for website scraping)
playwright install chromium
```

### 2. Configure API Keys

```bash
# Copy the example environment file
cp .env.example .env

# Edit .env and fill in your real API keys
```

**Where to get keys:**

| Key | Provider | Purpose | How to Get |
|-----|----------|---------|-----------|
| `YELP_API_KEY` | Yelp Fusion | Search businesses on Yelp | [Yelp Developers](https://www.yelp.com/developers/v3/manage_app) — 5,000 calls/day per key. Three keys = 15,000/day. |
| `OPENROUTER_API_KEY` | OpenRouter | AI descriptions (free tier) | [OpenRouter](https://openrouter.ai/settings/keys) — create account, generate key. |
| `GROQ_API_KEY` | Groq | AI fallback (free tier) | [Groq Console](https://console.groq.com/keys) — create account, generate key. |
| `FIRECRAWL_BASE_URL` | Firecrawl | Browser-based scraping fallback | Self-host via [Docker](https://github.com/mendableai/firecrawl) or use cloud at [firecrawl.dev](https://www.firecrawl.dev/). |

### 3. Run the App

```bash
streamlit run launcher.py
```

Your browser will open. Use the **sidebar** to navigate through the 5 steps.

---

## The 5 Steps

### Step 1: Web Scraper

**What it does:** Searches Yelp for businesses matching your criteria.

**How to use:**
1. Enter a search term (e.g., "restaurant", "grocery", "auto repair")
2. Enter a location (e.g., "Lafayette, LA", "New Orleans, LA")
3. Select categories from the dropdown (optional but recommended)
4. Click **"Scrape Yelp Data"**
5. Wait for scraping to finish (progress bar shows status)
6. Click **"Generate CSV File"** and choose "Create a new CSV file"
7. The file is saved to `web-Scrapping/Listing Files/{city}-{state}/`

**Tips:**
- Start with broad terms like "restaurant" rather than specific ones
- You can run multiple searches; each creates a new CSV
- If you see "API limit reached," wait until tomorrow (5,000 calls/day per key)

### Step 2: Dedup & Append

**What it does:** Compares your new Yelp data against existing records. Adds only truly new businesses. Merges category information into `category_master.csv`.

**How to use:**
1. Open Step 2 from the sidebar
2. The app auto-detects the newest CSV you created
3. Click **"Append New Businesses to Silver Input"**
4. New businesses are added to `new_testing_silver_v2.csv`
5. Categories are saved to `category_master.csv`

**What happens internally:**
- Deduplicates by `Listing Title + Listing Address`
- Merges up to 20 categories per business
- Tracks phone number history
- Never deletes existing data

### Step 3: Bayouhub Scraper

**What it does:** Enriches each business with AI-generated content.

**For each business it tries to find:**
- Website URL (via Yelp link → HTTP → browser → DuckDuckGo search)
- Email address (scraped from website contact pages)
- Short description (1-2 sentences)
- Long description (2-3 paragraphs)

**How to use:**
1. Open Step 3 from the sidebar
2. Click **"Start Scraping"**
3. Wait. This takes time — roughly **1-2 minutes per business** depending on API speed.
4. Progress appears in the live log
5. When done, click **"Clean Up Failed Rows"** if any failed
6. Failed rows are saved to `error_retry.csv` for later retry

**Important:**
- **This takes hours for 500+ businesses.** The LLM providers have rate limits.
- If a model hits a rate limit, the scraper automatically switches to another model.
- You can stop and resume anytime — it skips already-enriched rows.
- If you stop, click **"Retry Blank URLs"** to fix rows with missing websites.
- If `error_retry.csv` has rows, click **"Retry error_retry.csv"** to retry failed businesses.

### Step 4: Final Merge

**What it does:** Combines everything into one final CSV.

**How to use:**
1. Open Step 4 from the sidebar
2. Click **"Run Final Merge"**
3. The result is saved to `bayouhub/merge/cleaned_final.csv`

**What the final CSV contains:**
- All business details from Yelp
- AI-generated descriptions
- Discovered website and email
- Up to 20 categories per business
- Phone number history

### Step 5: Dashboard

**What it does:** Shows live analytics and data quality metrics.

**How to use:**
1. Open Step 5 from the sidebar
2. View rows processed today, LLM calls, browser usage, failure rates
3. Check "Recent Failures" to see which businesses couldn't be enriched
4. Use this to decide which businesses need manual attention

---

## File Reference

| File | Purpose |
|------|---------|
| `launcher.py` | Main entry point — run this |
| `web-Scrapping/Listing Files/` | Raw Yelp data by city/category |
| `category_master.csv` | Master category database (auto-managed) |
| `new_testing_silver_v2.csv` | Input to AI scraper (auto-managed) |
| `silver_output.csv` | AI-enriched results |
| `error_retry.csv` | Failed businesses waiting for retry |
| `bayouhub/merge/cleaned_final.csv` | Final merged output |

---

## Troubleshooting

### "No API key found"
You didn't fill in `.env`. Copy `.env.example` to `.env` and add your keys.

### "API rate limit reached"
Yelp allows 5,000 calls/day per key. The app rotates 3 keys = 15,000/day. If still hitting limits, wait until tomorrow or add more Yelp keys to `.env`.

### "Chrome not found"
The scraper auto-detects Chrome on Windows, Mac, and Linux. If it can't find Chrome:
1. Find your Chrome executable path
2. Add it to `.env`: `CHROME_PATH=/path/to/chrome`

### "Firecrawl connection refused"
Firecrawl is an optional browser-based scraper. If not running, the scraper falls back to HTTP + DuckDuckGo search. To use Firecrawl:
1. Install Docker
2. Clone [firecrawl repo](https://github.com/mendableai/firecrawl)
3. Run `docker-compose up`
4. It will be available at `http://localhost:3002`

### `error_retry.csv` keeps growing
Businesses that fail 3 URL retries are tagged as "no business website" and stay in the file permanently. This is expected — some small businesses simply don't have websites.

### Descriptions look wrong
AI-generated content isn't perfect. If a description is clearly wrong, you can:
1. Edit `silver_output.csv` directly
2. Delete the row from `silver_output.csv`
3. Re-run the scraper (it will re-process that business)

### `cleaned_final.csv` is empty or has few rows
You need to complete Step 3 (scraping) first. With 500+ businesses, this takes hours or days. The final merge only includes businesses that have been enriched.

---

## Architecture

```
Yelp API → Step 1 → Listing Files/*.csv
                              ↓
Step 2 → category_master.csv + new_testing_silver_v2.csv
                              ↓
Step 3 → silver_output.csv (AI enriched)
                              ↓
Step 4 → cleaned_final.csv (merged with categories)
```

## Support

For technical issues, check:
- `bayouhub/scraper_new/scrape_failed_rows.csv` — permanently failed businesses
- `bayouhub/scraper_new/analytics.json` — detailed scrape history
- The **Dashboard** (Step 5) for live status
