@echo off
rem Seamless-loop version (in .videoserver folder).
rem Root = folder of this bat / thumbnail cache = existing .thumbcache
rem To use the previous version, run run_old.bat instead.
cd /d "%~dp0"
python "%~dp0.videoserver\video_server.py" "%~dp0." --cache "%~dp0.thumbcache" %*
