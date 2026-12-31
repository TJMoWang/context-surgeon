@echo off
setlocal EnableDelayedExpansion
set "PY="
if defined CONTEXT_SURGEON_PYTHON (
  if exist "%CONTEXT_SURGEON_PYTHON%" set "PY=%CONTEXT_SURGEON_PYTHON%"
)
if not defined PY (
  for /f "delims=" %%I in ('where python 2^>nul') do (
    if not defined PY (
      echo "%%I" | findstr /i "WindowsApps" >nul
      if errorlevel 1 set "PY=%%I"
    )
  )
)
if not defined PY (
  for /f "delims=" %%I in ('py -3 -c "import sys; print(sys.executable)" 2^>nul') do (
    if not defined PY (
      echo "%%I" | findstr /i "WindowsApps" >nul
      if errorlevel 1 set "PY=%%I"
    )
  )
)
if not defined PY (
  if exist "%LOCALAPPDATA%\Python\bin\python.exe" set "PY=%LOCALAPPDATA%\Python\bin\python.exe"
)
if not defined PY (
  for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do (
    if not defined PY if exist "%%D\python.exe" set "PY=%%D\python.exe"
  )
)
if not defined PY (
  echo [Context Surgeon] Python 3.10+ not found. Please install Python 3 or set CONTEXT_SURGEON_PYTHON.
  pause
  exit /b 1
)
for %%P in ("%PY%") do set "PYW=%%~dpPpythonw.exe"
if exist "%PYW%" (
  start "" "%PYW%" "%~dp0app_launcher.py"
) else (
  start "" /min "%PY%" "%~dp0app_launcher.py"
)
endlocal
