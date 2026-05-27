@echo off
setlocal EnableDelayedExpansion

echo ========================================
echo   LA DataScraper - Setup
echo ========================================
echo.

REM ── Step 1: Check Python ────────────────────────────────────────────────────
python --version >nul 2>&1
if errorlevel 1 (
    echo [WARNING] Python not found in PATH.
    echo.
    echo This project requires Python 3.10 or newer.
    echo.
    echo Attempting to install Python via winget...
    echo (This requires administrator privileges)
    echo.
    
    winget --version >nul 2>&1
    if errorlevel 1 (
        echo [ERROR] winget is not available on this system.
        echo.
        echo Please install Python manually:
        echo 1. Visit: https://www.python.org/downloads/
        echo 2. Download Python 3.10 or newer
        echo 3. During installation, CHECK "Add Python to PATH"
        echo 4. Re-run this Setup.bat file
        echo.
        pause
        exit /b 1
    )
    
    echo Installing Python 3.13 via winget...
    echo (This may take 2-3 minutes)
    echo.
    winget install Python.Python.3.13 --accept-source-agreements --accept-package-agreements
    
    if errorlevel 1 (
        echo [ERROR] winget installation failed.
        echo.
        echo Please install Python manually from https://www.python.org/downloads/
        echo Make sure to check "Add Python to PATH" during installation.
        echo.
        pause
        exit /b 1
    )
    
    echo Python install/upgrade complete.
    echo.
    
    REM Retry Python detection after install
    python --version >nul 2>&1
    if errorlevel 1 (
        echo [WARNING] Python still not found in PATH.
        echo.
        echo This can happen if Python was installed but PATH is not updated.
        echo Please close this window and open a new one, then run Setup.bat again.
        echo.
        pause
        exit /b 2
    )
)

for /f "tokens=*" %%a in ('python --version') do set PYTHON_VERSION=%%a
echo [OK] %PYTHON_VERSION% found
echo.

REM ── Step 2: Create virtual environment ────────────────────────────────────
if exist venv (
    echo [OK] Virtual environment already exists
) else (
    echo Creating virtual environment...
    python -m venv venv
    if errorlevel 1 (
        echo [ERROR] Failed to create virtual environment
        pause
        exit /b 1
    )
    echo [OK] Virtual environment created
)
echo.

REM ── Step 3: Install requirements ────────────────────────────────────────────
echo Installing packages... (this takes 3-5 minutes)
echo   - streamlit, playwright, httpx, beautifulsoup4, etc.
echo.

"%~dp0venv\Scripts\python" -m pip install --upgrade pip
"%~dp0venv\Scripts\python" -m pip install -r "%~dp0requirements.txt"

if errorlevel 1 (
    echo.
    echo [ERROR] Package installation failed.
    echo Common causes:
    echo   - No internet connection
    echo   - Antivirus blocking pip
    echo.
    echo Try: deactivate the virtual environment and run Setup.bat again
    pause
    exit /b 1
)

echo.
echo [OK] All packages installed successfully
echo.

REM ── Step 4: Install Playwright browsers ───────────────────────────────────
echo Installing Playwright Chromium browser... (one-time, ~150MB)
"%~dp0venv\Scripts\python" -m playwright install chromium

if errorlevel 1 (
    echo.
    echo [WARNING] Playwright browser installation failed.
    echo Some websites may not scrape correctly.
    echo You can retry later by running: playwright install chromium
    echo.
) else (
    echo [OK] Playwright Chromium installed
)
echo.

REM ── Step 5: Create .env file ──────────────────────────────────────────────
if exist .env (
    echo [OK] .env file already exists
    echo    (Your existing API keys are preserved)
) else (
    echo Creating .env configuration file from template...
    copy .env.example .env >nul
    echo [OK] .env file created
)
echo.

REM ── Step 6: Open .env in Notepad ─────────────────────────────────────────
echo ========================================
echo   SETUP COMPLETE!
echo ========================================
echo.
echo Next steps:
echo   1. The .env file will now open in Notepad
echo   2. Replace "your_key_here" with your real API keys
echo   3. Save and close Notepad
echo   4. Double-click Start.bat to run the app
echo.
echo Where to get API keys:
echo   - Yelp:       https://www.yelp.com/developers/v3/manage_app
echo   - OpenRouter: https://openrouter.ai/settings/keys
echo   - Groq:       https://console.groq.com/keys
echo.
echo (Optional) Firecrawl browser fallback:
echo   Install Docker Desktop, then run Start-with-Firecrawl.bat
echo.

pause
start notepad .env

echo.
echo Setup finished! Double-click Start.bat when you're ready.
echo.
pause
