@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

if not exist "payload\python\python.exe" (
  echo [X] 安装包不完整：找不到 payload\python\python.exe
  echo     请把整个 zip 解压到一个本地文件夹后再双击 setup.cmd，
  echo     不要只拷贝 setup.cmd，也不要在压缩包里直接运行。
  echo.
  pause
  exit /b 3
)

"payload\python\python.exe" "setup.py" %*
set "RC=%ERRORLEVEL%"

echo.
if not "%RC%"=="0" (
  echo 安装没有完成（错误码 %RC%）。上面的提示和 install.log 里写了原因与下一步。
) else (
  echo 安装完成。
)
echo.
pause
exit /b %RC%
