@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Сборка ScreenTranslator

echo [1/4] Установка PyInstaller...
python -m pip install --upgrade pyinstaller
if errorlevel 1 goto err

echo [2/4] Сборка программы. Это займёт несколько минут...
python -m PyInstaller --noconfirm --clean --onedir --name ScreenTranslator --uac-admin --collect-all argostranslate --collect-all ctranslate2 --collect-all sentencepiece ScreenTranslator.py
if errorlevel 1 goto err

set "DIST=%~dp0dist\ScreenTranslator"

echo [3/4] Копирование Tesseract OCR...
if not exist "C:\Program Files\Tesseract-OCR\tesseract.exe" goto notess
xcopy /E /I /Y /Q "C:\Program Files\Tesseract-OCR" "%DIST%\Tesseract-OCR" >nul
goto model
:notess
echo ВНИМАНИЕ: Tesseract не найден в C:\Program Files\Tesseract-OCR. Скопируйте его папку вручную в "%DIST%\Tesseract-OCR".

:model
echo [4/4] Копирование офлайн-модели...
if not exist "C:\Users\Public\ScreenTranslator\argos\data" goto nomodel
xcopy /E /I /Y /Q "C:\Users\Public\ScreenTranslator\argos\data" "%DIST%\argos_data\data" >nul
goto done
:nomodel
echo ВНИМАНИЕ: офлайн-модель не найдена в C:\Users\Public\ScreenTranslator\argos. Без неё офлайн-перевод скачает модель при первом запуске.

:done
echo.
echo Готово. Папка для переноса: %DIST%
echo Запускайте: %DIST%\ScreenTranslator.exe
pause
exit /b 0

:err
echo.
echo ОШИБКА сборки. Прокрутите окно вверх и найдите причину.
pause
exit /b 1
