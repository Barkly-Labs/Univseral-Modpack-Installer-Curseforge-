@echo off
setlocal EnableExtensions
cd /d "%~dp0"
if errorlevel 1 (
  echo ERROR: Could not set the working directory to the package location.
  pause
  exit /b 4
)
set "BUILDER_SCRIPT=%~dp0Barkly-Server-Pack-Builder\Build-Online-Server-Pack.ps1"
title Barkly Chem Lab - One-Run Dedicated Server Builder
echo.
echo ============================================================
echo  BARKLY CHEM LAB - ONE-RUN SERVER BUILDER
echo ============================================================
echo.
echo This is the only file you need to run.
echo It downloads the normal CurseForge CLIENT ZIP, resolves its
echo manifest entries, then invokes the bundled Forge server builder.
echo.
if not exist "%BUILDER_SCRIPT%" (
  echo ERROR: Required builder files are missing. Extract the entire ZIP first.
  pause
  exit /b 2
)
where powershell.exe >nul 2>nul
if errorlevel 1 (
  echo ERROR: Windows PowerShell 5.1 was not found.
  pause
  exit /b 3
)
echo Starting the complete build workflow...
echo Browser authentication/download prompts may appear when CurseForge
echo blocks automated retrieval. No mod list upload is required.
echo.
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%BUILDER_SCRIPT%" -TestStartup %*
set "EXITCODE=%ERRORLEVEL%"
echo.
if not "%EXITCODE%"=="0" (
  echo Server builder failed with exit code %EXITCODE%.
) else (
  echo Server builder finished. Review the generated server reports before use.
)
echo.
pause
exit /b %EXITCODE%
