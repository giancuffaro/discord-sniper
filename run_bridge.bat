@echo off
cd /d C:\Users\gianc\discord-sniper
:loop
if exist STOP goto done
if exist STOP.txt goto done
echo [%date% %time%] starting bridge >> bridge_run.log
"C:\Users\gianc\AppData\Local\Programs\Python\Python312\python.exe" bridge.py >> bridge_run.log 2>&1
echo [%date% %time%] bridge exited - restarting in 3s >> bridge_run.log
timeout /t 3 /nobreak >nul
goto loop
:done
echo [%date% %time%] STOP present - parked >> bridge_run.log
