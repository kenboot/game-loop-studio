@echo off
setlocal EnableExtensions DisableDelayedExpansion
pushd "%~dp0" || exit /b 1
set "PYTHONHOME="
set "PYTHONPATH="
set "PYTHONUTF8=1"
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -I tools\bootstrap.py %*
    goto result
)
for %%V in (3.14 3.13 3.12) do (
    py -%%V -I -c "import sys; sys.exit(sys.maxsize < 2**32)" >nul 2>&1
    if not errorlevel 1 (
        py -%%V -I tools\bootstrap.py %*
        goto result
    )
)
python -I -c "import sys; sys.exit(not ((3,12) <= sys.version_info < (3,15)))" >nul 2>&1
if errorlevel 1 (
    echo Install standard Python 3.12, 3.13 or 3.14 x64 for Windows, or download our installer:
    echo https://github.com/kenboot/game-loop-studio/releases/latest
    goto fail
)
python -I tools\bootstrap.py %*
:result
if errorlevel 1 goto fail
popd
exit /b 0
:fail
echo Check your network and Python installation. Run start.cmd --repair to reinstall dependencies.
echo If Python moved, rename the .venv folder and run start.cmd again. Keep your data folder.
if /i not "%~1"=="--doctor" pause
popd
exit /b 1
