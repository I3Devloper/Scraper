@echo off
echo ========================================
echo   LA DataScraper - Pipeline (RESET)
echo   Step 1+2: Fresh Start
echo ========================================
echo.
echo WARNING: This will reset all pipeline progress!
echo Existing pipeline_state.json will be ignored.
echo.
set /p confirm="Type YES to confirm: "
if not "%confirm%"=="YES" (
    echo Cancelled.
    pause
    exit /b 0
)

if not exist venv\Scripts\activate.bat (
    echo First-time setup detected...
    call "%~dp0Setup.bat"
    if errorlevel 1 (
        echo [ERROR] Setup failed.
        pause
        exit /b 1
    )
)

echo.
echo Starting fresh pipeline run...
echo.

"%~dp0venv\Scripts\python" "%~dp0auto_yelp_pipeline.py" --reset

echo.
pause
