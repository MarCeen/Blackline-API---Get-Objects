@echo off
cd /d "%~dp0"
python blackline_jobs.py "Output Files\Jobs_074cf314\source.csv" --output "Output Files\Jobs_074cf314" --headed --map-jobs
pause
