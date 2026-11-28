@echo off
rem CNU notice crawler - for Windows Task Scheduler
rem Keep this file in the same folder as crawler.py. Double-click also works.
rem Output is appended to crawl_log.txt in the same folder.

cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8

echo ==================== %date% %time% ==================== >> crawl_log.txt
"C:\Users\kys72\AppData\Local\Programs\Python\Python312\python.exe" -u crawler.py %* >> crawl_log.txt 2>&1
