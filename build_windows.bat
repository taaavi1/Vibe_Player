@echo off
setlocal
cd /d "%~dp0"

echo.
echo === VibePlayer - build ===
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

rem --- VLC (needed to run the app) ---
if exist "%ProgramFiles%\VideoLAN\VLC\libvlc.dll" goto :have_vlc
if exist "%ProgramFiles(x86)%\VideoLAN\VLC\libvlc.dll" goto :have_vlc
if exist "%LOCALAPPDATA%\Programs\VideoLAN\VLC\libvlc.dll" goto :have_vlc
echo VLC is not installed.
choice /c YN /m "Install VLC now"
if errorlevel 2 goto :skip_vlc
winget install -e --id VideoLAN.VLC
if not errorlevel 1 goto :have_vlc
echo Could not install VLC automatically. Get it from https://www.videolan.org
:skip_vlc
echo Continuing, but VibePlayer will not start until VLC is installed.
:have_vlc

rem --- Python (needed to build the app) ---
py -3 --version >nul 2>&1
if not errorlevel 1 goto :have_python
echo Python is not installed.
choice /c YN /m "Install Python now"
if errorlevel 2 goto :no_python
winget install -e --id Python.Python.3.13
if errorlevel 1 goto :no_python
echo.
echo Python is installed. Close this window and run this file again.
pause
exit /b 0
:no_python
echo Python is required to build. Get it from https://www.python.org/downloads/
pause
exit /b 1
:have_python

echo [1/3] Installing / updating packages...
py -m pip install --upgrade pyinstaller PyQt6 python-vlc
if errorlevel 1 goto :fail

echo.
echo [2/3] Building VibePlayer.exe (this takes a minute)...
py -m PyInstaller --noconfirm --clean --distpath . --noconsole --name VibePlayer --icon vibeplayer.ico vibeplayer.py
if errorlevel 1 goto :fail

echo.
if not exist "VibePlayer\VibePlayer.exe" goto :fail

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
