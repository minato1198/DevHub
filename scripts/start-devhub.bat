@echo off
setlocal
set "SCRIPT_DIR=%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%SCRIPT_DIR%start-platform.ps1" %*
if errorlevel 1 (
  echo.
  echo DevHub failed to start.
  pause
  exit /b 1
)
echo.
echo DevHub portal is running: http://localhost:8090
endlocal
