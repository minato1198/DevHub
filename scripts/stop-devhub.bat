@echo off
setlocal EnableExtensions
set "DISTRO=devhub"
set "ROOT=%~dp0.."
for %%I in ("%ROOT%") do set "ROOT=%%~fI"

echo Stopping DevHub portal and workspaces...
for /f "usebackq delims=" %%I in (`wsl -d %DISTRO% -u dev -e wslpath -a "%ROOT%"`) do set "WSLROOT=%%I"
if not defined WSLROOT (
  echo Could not resolve the project path inside WSL.
  pause
  exit /b 1
)

wsl -d %DISTRO% -u dev -- bash -lc "cd '%WSLROOT%' && docker compose -f compose.platform.yaml stop -t 30 && docker ps -q --filter label=devhub.managed=true | xargs -r docker stop -t 30"
if errorlevel 1 (
  echo Failed to stop DevHub containers.
  pause
  exit /b 1
)

wsl --terminate %DISTRO% >nul 2>&1
if errorlevel 1 (
  echo Containers stopped, but the %DISTRO% WSL distro could not be terminated.
  pause
  exit /b 1
)
echo DevHub stopped. Data volumes are preserved.
endlocal
