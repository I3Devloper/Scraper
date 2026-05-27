# Installation Guide for Beginners

**New to this?** Don't worry — if you can double-click a file, you can install this project. No command-line knowledge required.

---

## What You Need Before Starting

1. **A Windows PC** (Windows 10 or newer)
2. **Internet connection** (to download packages)
3. **API keys** (free accounts — we'll show you where to get them)

That's it! No need to know Python, virtual environments, or anything technical.

---

## Step 1: Run Setup (One Time Only)

1. **Double-click `Setup.bat`** in the project folder
2. **Wait 3-5 minutes** while it installs everything automatically:
   - Checks for Python (installs via `winget` if missing)
   - Creates a virtual environment
   - Downloads all required packages
   - Installs the Chromium browser for web scraping
3. **When Notepad opens with `.env`**, proceed to Step 2

**If Setup.bat shows an error:**
- Make sure you're connected to the internet
- Try right-clicking `Setup.bat` → "Run as administrator"
- If it still fails, see [Troubleshooting](#troubleshooting) below

---

## Step 2: Get Your Free API Keys

The `.env` file is now open in Notepad. You need to replace the placeholder text with real API keys from three services (all free):

### 2A. Yelp API Key (REQUIRED — for searching businesses)

1. Go to: https://www.yelp.com/developers/v3/manage_app
2. Sign up for a Yelp account (or log in)
3. Click **"Create App"**
4. Fill in any app name (e.g., "My Scraper")
5. Copy the **"API Key"** (long string of letters and numbers)
6. In Notepad, replace `your_yelp_api_key_here` with your real key
7. **Save** (Ctrl+S)

**Example:**
```
YELP_API_KEY=rr2_RUhBHX2yYo9ClbdM51TdafSFn1z85x...
```

---

### 2B. OpenRouter API Key (REQUIRED — for AI descriptions)

1. Go to: https://openrouter.ai/settings/keys
2. Create a free account
3. Click **"Create Key"**
4. Copy the key
5. In Notepad, replace `your_openrouter_key_here`
6. **Save** (Ctrl+S)

**Pro tip:** Create a **second key** too (click "Create Key" again). This lets the app automatically switch if one key hits a rate limit. Paste the second key in the `OPENROUTER_API_KEY_2=` line.

---

### 2C. Groq API Key (RECOMMENDED — fast AI fallback)

1. Go to: https://console.groq.com/keys
2. Create a free account
3. Click **"Create API Key"**
4. Copy the key
5. In Notepad, replace `your_groq_key_here`
6. **Save** (Ctrl+S)

**Why Groq?** It's super fast and free. When OpenRouter is busy, Groq takes over instantly.

---

## Step 3: Launch the App

1. **Close Notepad** (make sure you saved)
2. **Double-click `Start.bat`**
3. Your web browser will open automatically at `http://localhost:8501`
4. Use the **sidebar** to navigate between the 5 steps

**That's it!** You're now running the LA DataScraper.

---

## What Each Step Does

| Step | What It Does | How Long |
|------|---------------|----------|
| **Step 1** | Search Yelp for businesses | 10-30 min |
| **Step 2** | Remove duplicates, merge categories | 1-2 min |
| **Step 3** | AI generates descriptions & finds websites | Hours (runs in background) |
| **Step 4** | Combine everything into final CSV | 1-2 min |
| **Step 5** | View analytics and failure reports | Instant |

**Important:** Step 3 can take hours for 500+ businesses. The LLM providers have rate limits. Just let it run — you can stop and resume anytime.

---

## Optional: Enable Firecrawl (Better Website Discovery)

Firecrawl is a browser-based scraper that helps when websites block simple HTTP requests. It's **completely optional** — the app works fine without it.

**To enable:**
1. Install [Docker Desktop](https://www.docker.com/products/docker-desktop/) (free)
2. Instead of `Start.bat`, use **`Start-with-Firecrawl.bat`**

This will automatically start a Firecrawl container in the background.

---

## Troubleshooting

### "Python not found"
**Fix:** Setup.bat will try to install Python automatically via `winget`. If that fails:
1. Download Python from https://www.python.org/downloads/
2. **IMPORTANT:** During installation, check the box **"Add Python to PATH"**
3. Re-run `Setup.bat`

### "pip install failed" or "connection timeout"
**Fix:** 
- Check your internet connection
- Some antivirus programs block pip. Temporarily disable antivirus or add an exception for Python
- Try running `Setup.bat` as administrator

### "Playwright install failed"
**Fix:** Not critical — the app still works. To retry later, open Command Prompt in the project folder and run:
```
venv\Scripts\activate
playwright install chromium
```

### "No API key found" error in the app
**Fix:** You forgot to fill in `.env`. Double-click `.env` in the project folder, paste your keys, and save.

### "API rate limit reached" (Yelp)
**Fix:** Yelp allows 5,000 searches per day per key. Wait until tomorrow, or get a second Yelp key from another Yelp account.

### "API rate limit reached" (OpenRouter/Groq)
**Fix:** This is normal — the app automatically switches to your backup key. If both keys are exhausted, wait a few minutes and click "Retry error_retry.csv" in Step 3.

### "Port 8501 is already in use"
**Fix:** Another program is using the same port. Close any other Streamlit apps, or restart your computer.

### The browser doesn't open automatically
**Fix:** Manually visit http://localhost:8501 in Chrome, Edge, or Firefox.

### Descriptions look weird or wrong
**Fix:** AI isn't perfect. You can:
- Edit the file `silver_output.csv` directly
- Delete the bad row from `silver_output.csv` and re-run Step 3
- Or just leave it — most descriptions are good

---

## File Reference (What Each File Does)

| File | What It Does |
|------|--------------|
| `Setup.bat` | **Run this first** — installs everything |
| `Start.bat` | **Run this to launch** the app |
| `Start-with-Firecrawl.bat` | Optional — launches with Firecrawl browser fallback |
| `.env` | Your API keys (keep this secret!) |
| `.env.example` | Template showing what keys you need |
| `launcher.py` | The main app entry point (launched by Start.bat) |
| `requirements.txt` | List of Python packages (auto-installed by Setup.bat) |
| `new_testing_silver_v2.csv` | Your business list (auto-managed) |
| `silver_output.csv` | AI-enriched results (auto-managed) |
| `error_retry.csv` | Failed businesses waiting to be retried (auto-managed) |
| `category_master.csv` | Category database (auto-managed) |

---

## Still Stuck?

Check these resources:
1. `README.md` — Technical details and architecture overview
2. The **Dashboard** (Step 5) — Shows which businesses failed and why
3. `bayouhub/scraper_new/scrape_failed_rows.csv` — List of permanently failed businesses

---

**Happy scraping!** 🔍
