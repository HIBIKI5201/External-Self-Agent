@echo off
python "%~dp0..\esagent\agent_cli.py" run %*
exit /b %ERRORLEVEL%
