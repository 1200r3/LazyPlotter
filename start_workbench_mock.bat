@echo off
chcp 65001 >nul
echo Starting LazyPlotter in SAFE MOCK mode (127.0.0.1:8790)...
echo To use real hardware/camera, follow AGENT_SETUP_AND_CALIBRATION.md or pass:
echo   python -m sciscribe_workbench.server --port COM3 --camera-url http://^<phone-ip^>:8080/shot.jpg
python -m sciscribe_workbench.server --host 127.0.0.1 --port-http 8790
pause
