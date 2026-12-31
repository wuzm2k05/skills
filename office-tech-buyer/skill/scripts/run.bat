@echo off
rem Office Tech Buyer - skill script launcher (Windows).
rem
rem Same job as run.sh: **find a usable Python, then pass the arguments through to the
rem target script**. Why this layer exists (see the top of run.sh for the long version):
rem the platform ships no uv, and it does NOT inject its bundled Python into the PATH of
rem skill commands -- so a bare `python3` fails on machines where the user never
rem installed Python. On Windows a bare `python3` can also land on the Microsoft Store
rem stub, which pops the Store instead of running anything.
rem
rem Usage (from the skill root):
rem   scripts\run.bat main.py search --source=0 --keyword="HP M126a"
rem   scripts\run.bat check_answer.py --file answer.md
rem
rem Exit codes: 127 = no Python found; 2 = bad arguments; otherwise the target
rem script's own exit code.
rem
rem KEEP THIS FILE ASCII-ONLY. cmd.exe parses .bat files using the console code page,
rem so non-ASCII comments are mis-decoded on a non-matching code page and can be
rem mistaken for commands (observed with code page 936 vs UTF-8 bytes).
rem KEEP CRLF LINE ENDINGS: cmd.exe mis-parses a .bat that has bare LF.
setlocal EnableExtensions EnableDelayedExpansion

set "SELF_DIR=%~dp0"
set "SCRIPT=%~1"
if "%SCRIPT%"=="" (
    echo Usage: scripts\run.bat ^<script^> [args...]
    echo   script: main.py ^| check_answer.py
    exit /b 2
)
if not "%SCRIPT%"=="main.py" if not "%SCRIPT%"=="check_answer.py" (
    echo Unknown script "%SCRIPT%". Expected: main.py, check_answer.py
    exit /b 2
)

rem Keep every argument after the script name verbatim. Take the remainder with the
rem "=" placeholder token trick, then strip it, so quoted/spacey args survive intact.
set "REST="
for /f "tokens=1,*" %%a in ("%*") do set "REST=%%b"

set "PY="
call :resolve_python
if not defined PY goto :no_python

"%PY%" "%SELF_DIR%%SCRIPT%" !REST!
exit /b %ERRORLEVEL%

rem --------------------------------------------------------------- Python lookup
:resolve_python
rem 1) Explicit override from the host.
if defined WORKBUDDY_PYTHON if exist "%WORKBUDDY_PYTHON%" set "PY=%WORKBUDDY_PYTHON%"
if defined PY exit /b 0

rem 2) python3 / python already on PATH -- but **skip the Microsoft Store stubs**.
rem    %LOCALAPPDATA%\Microsoft\WindowsApps\python.exe is a forwarder: with no real
rem    interpreter installed it opens the Store and the script hangs or fails with an
rem    unreadable error, so any WindowsApps match is rejected.
for /f "delims=" %%i in ('where python3 2^>nul') do (
    if not defined PY (
        echo %%i | find /i "WindowsApps" >nul || set "PY=%%i"
    )
)
if defined PY exit /b 0
for /f "delims=" %%i in ('where python 2^>nul') do (
    if not defined PY (
        echo %%i | find /i "WindowsApps" >nul || set "PY=%%i"
    )
)
if defined PY exit /b 0

rem 3) The Python bundled with the platform. `current` is a **text file holding the
rem    version number** (not a directory symlink); the real directory is
rem    versions\<that text>\. Do not append \current\ directly.
set "WB_VERSIONS=%USERPROFILE%\.workbuddy\binaries\python\versions"
if not exist "%WB_VERSIONS%\current" exit /b 0
set "WB_VER="
set /p WB_VER=<"%WB_VERSIONS%\current"
if not defined WB_VER exit /b 0
if exist "%WB_VERSIONS%\!WB_VER!\python3.exe" set "PY=%WB_VERSIONS%\!WB_VER!\python3.exe"
if defined PY exit /b 0
if exist "%WB_VERSIONS%\!WB_VER!\python.exe" set "PY=%WB_VERSIONS%\!WB_VER!\python.exe"
exit /b 0

:no_python
echo No usable Python found. This skill needs Python 3.8+ but does NOT require you to 1>&2
echo install one -- the platform bundles it. 1>&2
echo   1. Check that %USERPROFILE%\.workbuddy\binaries\python\versions\current exists. 1>&2
echo   2. Or point at one explicitly: set WORKBUDDY_PYTHON=C:\path\to\python.exe 1>&2
echo   3. Only if the platform truly has none: winget install Python.Python.3.12 1>&2
exit /b 127
