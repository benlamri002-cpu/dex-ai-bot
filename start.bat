@echo off
chcp 65001 >nul
echo ══════════════════════════════════════════
echo   🚀 تثبيت Dex AI Bot
echo ══════════════════════════════════════════
echo.

echo [1/2] جاري تثبيت المكتبات...
pip install -r requirements.txt
if %errorlevel% neq 0 (
    echo ❌ فشل تثبيت المكتبات!
    pause
    exit /b 1
)

echo.
echo [2/2] جاري تشغيل البوت...
echo ══════════════════════════════════════════
python bot.py
pause
