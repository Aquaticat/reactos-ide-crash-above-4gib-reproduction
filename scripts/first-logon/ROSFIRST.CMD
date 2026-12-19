@echo off
copy /y %~d0\ROSQUIET.INF %SystemRoot%\inf\rosquiet.inf
copy /y %~d0\ROSMARK.CMD C:\ROSMARK.CMD
attrib -r -h -s C:\freeldr.ini
copy /y %~d0\ROSFRE.INI C:\freeldr.ini
echo installed > D:\INSTALLED.TXT
reg add HKLM\Software\Microsoft\Windows\CurrentVersion\Run /v rosmark /t REG_SZ /d "cmd.exe /c C:\ROSMARK.CMD" /f
shutdown -s -t 0
