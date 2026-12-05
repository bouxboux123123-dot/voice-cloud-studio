@echo off
title Voice Cloud Studio (Port 5001)
cd /d "C:\Financy guy\voice_cloud_studio"
echo Starting Voice Cloud Studio on http://127.0.0.1:5001 ...
start http://127.0.0.1:5001
"C:\Users\PC\anaconda3\python.exe" -u "C:\Financy guy\voice_cloud_studio\app.py"
pause
