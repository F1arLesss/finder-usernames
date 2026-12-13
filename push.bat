@echo off
chcp 65001 >nul
setlocal EnableExtensions
pushd "%~dp0"
title Git Push - finder-usernames

if not exist ".git" (
    echo.
    echo [ОШИБКА] Git-репозиторий не инициализирован в текущей папке.
    popd
    pause
    exit /b 1
)

echo.
echo === Статус репозитория ===
git status -s
echo.

set "COMMIT_MSG=%*"
if defined COMMIT_MSG goto :strip_quotes

set /p "COMMIT_MSG=Введите название коммита (Enter для авто): "

:strip_quotes
if defined COMMIT_MSG (
    set "COMMIT_MSG=%COMMIT_MSG:"=%"
)

if "%COMMIT_MSG%"=="" (
    for /f "delims=" %%T in ('powershell -NoProfile -Command "Get-Date -Format 'yyyy-MM-dd HH:mm'" 2^>nul') do set "COMMIT_MSG=update %%T"
)
if "%COMMIT_MSG%"=="" (
    set "COMMIT_MSG=update"
)

echo.
echo [1/3] Добавление файлов (git add -A)...
git add -A
if errorlevel 1 (
    echo [ОШИБКА] Не удалось выполнить git add.
    popd
    pause
    exit /b 1
)

git diff --cached --quiet
if %ERRORLEVEL% EQU 0 (
    echo [2/3] Новых изменений для коммита нет — проверяю отправку...
) else (
    echo [2/3] Создание коммита: "%COMMIT_MSG%"
    git commit -m "%COMMIT_MSG%"
    if errorlevel 1 (
        echo [ОШИБКА] Не удалось создать коммит.
        popd
        pause
        exit /b 1
    )
)

for /f "delims=" %%B in ('git rev-parse --abbrev-ref HEAD') do set "BRANCH=%%B"
if "%BRANCH%"=="" set "BRANCH=main"

echo [3/3] Отправка в origin/%BRANCH%...
git push -u origin "%BRANCH%"
set "EXITCODE=%ERRORLEVEL%"

echo.
if "%EXITCODE%"=="0" (
    echo [OK] Изменения успешно отправлены в GitHub!
) else (
    echo [ОШИБКА] git push завершился с кодом %EXITCODE%.
)

popd
echo.
pause
exit /b %EXITCODE%
