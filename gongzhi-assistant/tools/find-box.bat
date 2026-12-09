@echo off
REM Find the Gongzhi assistant box on the local network.
REM Double-click this file. It just runs find-box.ps1 next to it.
REM
REM -ExecutionPolicy Bypass: the box's installer must not require the teacher
REM to change a machine-wide PowerShell policy. Scoped to this one process.
REM
REM NOTE: keep this file ASCII-only. See the BOM note in find-box.ps1 --
REM a .bat is read as ANSI, so Chinese here would come out as mojibake.
chcp 65001 >nul 2>&1
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0find-box.ps1" %*
echo.
pause
