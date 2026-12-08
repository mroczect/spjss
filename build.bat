@echo off
setlocal

uv sync --extra dev || goto :err

if exist build rmdir /s /q build
if exist dist rmdir /s /q dist

uv run pyinstaller spjss.spec --clean --noconfirm || goto :err

if not exist installer_out mkdir installer_out
iscc installer.iss || goto :err

echo.
echo done: installer_out\spjss-setup-vdb47e5bdff5cfb4e28f551e2d5d2408337c71853-dev.exe
exit /b 0

:err
echo.
echo build failed
exit /b 1
