@echo off
title DSR Quotes Agent
cd /d "%~dp0"
echo ============================================
echo   DSR Quotes Agent - keep this window open
echo ============================================
if not exist .env (
  copy .env.example .env >nul
  echo First time: fill in your keys in the Notepad window, save, close it.
  notepad .env
)
where python >nul 2>nul || (echo Python is not installed. Get it from python.org - tick "Add Python to PATH". & pause & exit /b)
python -m pip install -q -r requirements.txt
:loop
python agent.py
echo Agent stopped. Restarting in 10 seconds... (close this window to stop)
timeout /t 10 >nul
goto loop
