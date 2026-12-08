Set sh = CreateObject("WScript.Shell")
sh.CurrentDirectory = "C:\path\to\multi-llm-orchestrator"
sh.Run "cmd /c start_hub.cmd", 0, False
