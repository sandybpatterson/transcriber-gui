@echo off
rem TranscriberGUI setup. Small download on purpose: this file plus the app
rem source (under 1 MB). It checks for what the app needs and installs only
rem what is missing, then asks about a desktop shortcut and starts the app.
rem
rem What it checks and installs:
rem   - Python 3.11 or newer. If a good one is already on the PC it uses it;
rem     if not, it downloads Python 3.12.8 (about 25 MB) and installs it into
rem     this folder's "python" subfolder. No admin needed, nothing is added
rem     to the system Python.
rem   - The app's libraries (PySide6, faster-whisper, yt-dlp and the rest)
rem     into a private ".venv" folder, so nothing touches the system Python.
rem   - Speaker identification (pyannote + torch, about 2 GB) is OPTIONAL
rem     and only installed if you say yes. Without it the app still works;
rem     it just cannot tell speakers apart.
rem   - ffmpeg is fetched by the app itself the first time it transcribes.
rem Re-running this file is safe: it skips anything already installed and
rem just starts the app.
setlocal
cd /d "%~dp0"
set "HERE=%CD%"
set "VENV_PY=%HERE%\.venv\Scripts\python.exe"
set "VENV_PYW=%HERE%\.venv\Scripts\pythonw.exe"
set "PYVER=3.12.8"
echo.
echo  TranscriberGUI setup
echo  Folder: %HERE%
echo.
if not exist "%HERE%\main.py" (
  echo  main.py was not found here. Unzip the whole TranscriberGUI folder
  echo  first, then double-click this file again from inside it.
  pause
  exit /b 1
)

rem ---- Find a usable Python (3.11+) or install a folder-local one ----
rem Try "python" on PATH.
powershell -NoProfile -Command "try { $v = (python --version 2>&1 | Out-String).Trim(); $p = ($v -replace 'Python ','') -split '\.'; if ([int]$p[0] -eq 3 -and [int]$p[1] -ge 11) { exit 0 } else { exit 1 } } catch { exit 1 }" >nul 2>&1
if not errorlevel 1 set "PY=python" & goto have_python
rem Try the Python launcher (present when any python.org Python is installed).
powershell -NoProfile -Command "try { $v = (py -3.12 --version 2>&1 | Out-String).Trim(); $p = ($v -replace 'Python ','') -split '\.'; if ([int]$p[0] -eq 3 -and [int]$p[1] -ge 11) { exit 0 } else { exit 1 } } catch { exit 1 }" >nul 2>&1
if not errorlevel 1 set "PY=py -3.12" & goto have_python
powershell -NoProfile -Command "try { $v = (py -3.11 --version 2>&1 | Out-String).Trim(); $p = ($v -replace 'Python ','') -split '\.'; if ([int]$p[0] -eq 3 -and [int]$p[1] -ge 11) { exit 0 } else { exit 1 } } catch { exit 1 }" >nul 2>&1
if not errorlevel 1 set "PY=py -3.11" & goto have_python
rem No good Python found: download and install one into this folder.
echo [1/4] No Python 3.11 or newer found. Downloading Python %PYVER% (about 25 MB)...
curl -L --fail -o "%TEMP%\transcriber_python.exe" "https://www.python.org/ftp/python/%PYVER%/python-%PYVER%-amd64.exe"
if errorlevel 1 goto fail
echo       Installing Python into %HERE%\python (takes a minute, no window)...
"%TEMP%\transcriber_python.exe" /quiet InstallAllUsers=0 PrependPath=0 Shortcuts=0 AssociateFiles=0 Include_launcher=0 Include_test=0 Include_doc=0 Include_tcltk=1 Include_pip=1 TargetDir="%HERE%\python"
if not exist "%HERE%\python\python.exe" goto fail
del "%TEMP%\transcriber_python.exe" >nul 2>&1
set "PY=%HERE%\python\python.exe"
:have_python
echo       Using Python: %PY%
rem The app's files came from a download, so Windows marks them "from the
rem internet" and SmartScreen can block them. Remove that mark once, here.
powershell -NoProfile -Command "Get-ChildItem -LiteralPath '%HERE%' -Recurse -File -ErrorAction SilentlyContinue | Unblock-File -ErrorAction SilentlyContinue" >nul 2>&1

rem ---- Private libraries folder (.venv): create once, reuse after ----
if exist "%VENV_PY%" goto have_venv
echo [2/4] Making a private libraries folder (.venv)...
%PY% -m venv "%HERE%\.venv"
if errorlevel 1 goto fail
:have_venv
echo [2/4] Installing the app's libraries (first time only; skipped if already there)...
"%VENV_PY%" -m pip install --disable-pip-version-check -q --upgrade PySide6 faster-whisper ffmpeg-python python-docx imageio-ffmpeg yt-dlp
if errorlevel 1 goto fail
"%VENV_PY%" -c "import PySide6, faster_whisper, yt_dlp, docx, imageio_ffmpeg; print('      libraries OK')"
if errorlevel 1 goto fail

rem ---- Speaker identification: big extra download, ask first ----
echo.
set "SPEAKERS="
set /p SPEAKERS="Install speaker identification too? It is a big extra download (about 2 GB) and only needed if you want the app to tell speakers apart. (Y/N, default N): "
if /i "%SPEAKERS%"=="Y" goto install_speakers
if /i "%SPEAKERS%"=="YES" goto install_speakers
goto skip_speakers
:install_speakers
echo [3/4] Installing speaker identification (pyannote + torch, this takes a while)...
"%VENV_PY%" -m pip install --disable-pip-version-check -q --upgrade pyannote.audio
if errorlevel 1 goto fail
"%VENV_PY%" -c "import pyannote.audio; print('      speaker identification OK')"
if errorlevel 1 goto fail
:skip_speakers

rem ---- Desktop shortcut: ask first ----
echo.
set "SHORTCUT="
set /p SHORTCUT="Make a desktop shortcut? (Y/N, default Y): "
if not defined SHORTCUT set "SHORTCUT=Y"
if /i not "%SHORTCUT%"=="Y" if /i not "%SHORTCUT%"=="YES" goto skip_shortcut
powershell -NoProfile -Command "$d=[Environment]::GetFolderPath('Desktop'); $s=(New-Object -ComObject WScript.Shell).CreateShortcut($d + '\TranscriberGUI.lnk'); $s.TargetPath='%VENV_PYW%'; $s.Arguments='main.py'; $s.WorkingDirectory='%HERE%'; $s.IconLocation='%HERE%\assets\icon.ico'; $s.Save(); Write-Host '      Desktop shortcut made.'"
if errorlevel 1 echo      (Could not make the shortcut. The app still starts below.)
:skip_shortcut

rem ---- Start the app ----
echo [4/4] Starting TranscriberGUI...
start "" "%VENV_PYW%" "%HERE%\main.py"
echo.
echo  Done. Next time, use the desktop shortcut, or double-click this file again.
pause
exit /b 0
:fail
echo.
echo  Something went wrong. Take a screenshot of this window.
pause
exit /b 1
