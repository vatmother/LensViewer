@echo off
rem Build dist\LensViewer\LensViewer.exe with PyInstaller (Anaconda3)
setlocal
cd /d "%~dp0"
set "PATH=%USERPROFILE%\Anaconda3;%USERPROFILE%\Anaconda3\Library\bin;%USERPROFILE%\Anaconda3\Scripts;%PATH%"
"%USERPROFILE%\Anaconda3\python.exe" -m PyInstaller --noconfirm --distpath dist --workpath _build\pyinstaller LensViewer.spec
exit /b %errorlevel%
