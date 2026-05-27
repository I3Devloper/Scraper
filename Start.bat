@echo off
echo ========================================
echo   LA DataScraper Launcher
echo ========================================
echo.

REM Check if virtual environment exists
if not exist venv\Scripts\activate.bat (
    echo First-time setup detected...
    echo Running Setup.bat to install dependencies...
    echo.
    call "%~dp0Setup.bat"
    
    if errorlevel 1 (
        echo.
        echo [ERROR] Setup failed. Please fix the issue and try again.
        pause
        exit /b 1
    )
    
    echo.
    echo Setup complete!
    echo.
)

REM Activate virtual environment
echo.
echo Select an option:
echo.
echo   1. Streamlit App (Steps 3, 4, 5 - Web Scraping, Merge, Dashboard)
echo   2. Autonomous Pipeline (Steps 1+2 - Yelp Scraping + Dedup)
echo   3. Exit
echo.
set /p choice="Enter choice (1-3): "

if "%choice%"=="1" goto streamlit
if "%choice%"=="2" goto pipeline
if "%choice%"=="3" goto end
echo Invalid choice. Exiting.
pause
exit /b 1

:streamlit
echo.
echo Starting Streamlit app...
echo.
echo Your browser should open automatically.
echo If it doesn't, visit: http://localhost:8501
echo.
echo (Press Ctrl+C to stop the server)
echo.
"%~dp0venv\Scripts\python" -m streamlit run "%~dp0launcher.py"
goto ended

:pipeline
echo.
echo Starting autonomous pipeline...
echo.
echo This will scrape all Yelp categories across 15 Louisiana cities.
echo Progress is saved after each category - you can pause with Ctrl+C.
echo.
"%~dp0venv\Scripts\python" "%~dp0auto_yelp_pipeline.py"
goto ended

:ended
echo.
echo The app has stopped.
echo.
pause

:end
