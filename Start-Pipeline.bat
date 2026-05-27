@echo off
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

if not exist "%~dp0venv\Scripts\python.exe" (
    echo [ERROR] Virtual environment not found. Run Setup.bat first.
    pause
    exit /b 1
)

"%~dp0venv\Scripts\python" "%~dp0auto_yelp_pipeline.py" %*

echo.
echo Pipeline has stopped.
echo.
pause
