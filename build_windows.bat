@echo off
setlocal EnableExtensions
cd /d "%~dp0"

echo.
echo === VibePlayer - install ===
echo.

if not exist vibeplayer.py (
    echo ERROR: vibeplayer.py was not found next to this script.
    pause
    exit /b 1
)
if not exist vibeplayer.ico (
    echo ERROR: vibeplayer.ico was not found next to this script.
    pause
    exit /b 1
)

rem --- What is missing? (VLC, Python and FFmpeg are all needed) ---
set "NEED_VLC=1"
if exist "%ProgramFiles%\VideoLAN\VLC\libvlc.dll" set "NEED_VLC="
if exist "%ProgramFiles(x86)%\VideoLAN\VLC\libvlc.dll" set "NEED_VLC="
if exist "%LOCALAPPDATA%\Programs\VideoLAN\VLC\libvlc.dll" set "NEED_VLC="

set "PY=py -3"
set "NEED_PY="
py -3 --version >nul 2>&1
if errorlevel 1 set "NEED_PY=1"

set "NEED_FF=1"
where ffmpeg >nul 2>&1
if not errorlevel 1 set "NEED_FF="
if exist "%LOCALAPPDATA%\Microsoft\WinGet\Links\ffmpeg.exe" set "NEED_FF="
if exist "%LOCALAPPDATA%\Microsoft\WinGet\Packages\Gyan.FFmpeg*" set "NEED_FF="

if not defined NEED_VLC if not defined NEED_PY if not defined NEED_FF goto :have_all

echo These are needed and not installed yet:
if defined NEED_VLC echo    - VLC (plays the video)
if defined NEED_PY  echo    - Python (builds the app)
if defined NEED_FF  echo    - FFmpeg (thumbnails and export)
echo.

where winget >nul 2>&1
if errorlevel 1 (
    echo winget was not found, so they can't be installed automatically.
    echo Get them here, install them, then run this file again:
    echo    VLC     https://www.videolan.org
    echo    Python  https://www.python.org/downloads/
    echo    FFmpeg  https://ffmpeg.org/download.html
    pause
    exit /b 1
)

choice /c YN /t 15 /d Y /m "Install them all now (starts by itself in 15 seconds)"
if errorlevel 2 goto :skipped

echo.
if defined NEED_VLC (
    echo Installing VLC...
    winget install -e --id VideoLAN.VLC --accept-package-agreements --accept-source-agreements
)
if defined NEED_PY (
    echo.
    echo Installing Python...
    winget install -e --id Python.Python.3.13 --accept-package-agreements --accept-source-agreements
)
if defined NEED_FF (
    echo.
    echo Installing FFmpeg...
    winget install -e --id Gyan.FFmpeg --accept-package-agreements --accept-source-agreements
)

rem --- Pick up the new PATH so everything works in this same window ---
for /f "usebackq delims=" %%P in (`powershell -NoProfile -Command "[Environment]::ExpandEnvironmentVariables([Environment]::GetEnvironmentVariable('Path','Machine') + ';' + [Environment]::GetEnvironmentVariable('Path','User'))"`) do set "PATH=%%P"

if not defined NEED_PY goto :have_all
py -3 --version >nul 2>&1
if not errorlevel 1 goto :have_all
for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*" "%ProgramFiles%\Python3*") do (
    if exist "%%~fD\python.exe" set PY="%%~fD\python.exe"
)
%PY% --version >nul 2>&1
if errorlevel 1 (
    echo.
    echo Python was installed but this window can't see it yet.
    echo Close this window and run this file again - nothing else needs installing.
    pause
    exit /b 1
)
goto :have_all

:skipped
echo.
if defined NEED_PY (
    echo Python is required to build the app. Get it from https://www.python.org/downloads/
    pause
    exit /b 1
)
echo Continuing without the rest. VibePlayer needs VLC to play videos and FFmpeg to
echo make thumbnails and export, so install them before using it.

:have_all
echo.
rem A running VibePlayer locks its own files, so close it before rebuilding
taskkill /f /im VibePlayer.exe >nul 2>&1

echo [1/3] Installing / updating packages...
%PY% -m pip install --upgrade pyinstaller PyQt6 python-vlc
if errorlevel 1 goto :fail

echo.
echo [2/3] Building VibePlayer.exe (this takes a minute)...
%PY% -m PyInstaller --noconfirm --clean --distpath . --noconsole --name VibePlayer --icon vibeplayer.ico vibeplayer.py
if errorlevel 1 goto :fail
if not exist "VibePlayer\VibePlayer.exe" goto :fail

echo.
rem Clean up temporary build files (the VibePlayer folder holds the app)
if exist build rmdir /s /q build
if exist VibePlayer.spec del /q VibePlayer.spec

echo [3/3] Creating Desktop shortcut...
powershell -NoProfile -Command "$exe = Join-Path (Get-Location) 'VibePlayer\VibePlayer.exe'; $lnk = Join-Path ([Environment]::GetFolderPath('Desktop')) 'VibePlayer.lnk'; $s = (New-Object -ComObject WScript.Shell).CreateShortcut($lnk); $s.TargetPath = $exe; $s.WorkingDirectory = Split-Path $exe; $s.IconLocation = $exe; $s.Save()"

echo.
echo   App:      %CD%\VibePlayer\VibePlayer.exe
echo   Shortcut: "VibePlayer" on your Desktop
echo.
echo Keep the whole "VibePlayer" folder where it is (or move the entire
echo folder and re-create the shortcut). VLC and FFmpeg must stay installed.
echo.
echo The setup files (vibeplayer.py, vibeplayer.ico and this script) are
echo deleted now that the app is installed.
echo.
echo.
echo    ####     ###    #   #   #####
echo    #   #   #   #   ##  #   #
echo    #   #   #   #   # # #   ####
echo    #   #   #   #   #  ##   #
echo    ####     ###    #   #   #####
echo.
echo    Press SPACE to quit
powershell -NoProfile -Command "while ([Console]::ReadKey($true).Key -ne 'Spacebar') {}"

rem --- Installed: remove the setup files, including this script ---
del /q "%~dp0vibeplayer.py" "%~dp0vibeplayer.ico" >nul 2>&1
rem (goto) 2>nul stops the script, then the delete runs, so the .bat can remove itself
(goto) 2>nul & del /q "%~f0"

:fail
echo.
echo Build failed. Scroll up to see the error.
pause
exit /b 1
