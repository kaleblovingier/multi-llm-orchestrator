@echo off
setlocal
cd /d "%~dp0"
if not exist logs mkdir logs
start "multi-llm-hub" /MIN cmd /c start_hub.cmd
start "multi-llm-ollama" /MIN cmd /c start_ollama.cmd
start "multi-llm-qwen" /MIN cmd /c start_qwen.cmd
start "multi-llm-gemini" /MIN cmd /c start_gemini.cmd
start "multi-llm-muse-code" /MIN cmd /c start_muse_code.cmd
start "multi-llm-hermes" /MIN cmd /c start_hermes.cmd
start "multi-llm-copilot" /MIN cmd /c start_copilot.cmd
start "multi-llm-tunnel" /MIN cmd /c start_tunnel.cmd
start "multi-llm-watchdog" /MIN cmd /c start_watchdog.cmd
echo Started hub, Ollama (if installed), Qwen, Gemini (if keyed), Muse Code (if installed), Hermes (if installed), Copilot (if installed), the Cloudflare tunnel, and the watchdog (minimized).
echo Logs are in logs\
echo Current public URL is https://hub.lovingier.com (also written to hub_url.txt)
