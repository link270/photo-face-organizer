@echo off
setlocal
pushd "%~dp0" || exit /b 1
if not exist ".venv\Scripts\python.exe" (
    echo Complete the Windows setup in README.md, then open this launcher again.
    pause
    exit /b 1
)
".venv\Scripts\python.exe" -m organizer serve
if errorlevel 1 pause
popd
