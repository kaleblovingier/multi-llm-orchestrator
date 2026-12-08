# Qwen thin client (Windows laptop)

The Dell Inspiron 5577 only runs this client and Ollama. It makes outbound HTTPS calls to the hub — no inbound ports or port-forwarding.

## Prerequisites

- Python 3.11+ on PATH
- [Ollama](https://ollama.com) running at `http://localhost:11434`
- The abliterated Qwen model pulled. Default tag is `qwen3.5:9b`. If your local tag differs, set `OLLAMA_MODEL`.

```powershell
ollama serve
ollama pull qwen3.5:9b
```

## Configure

Set these in the environment or in `client/.env` / the repo `.env`:

```
HUB_URL=https://your-hub-host
HUB_TOKEN=the-qwen-local-bearer-token
OLLAMA_URL=http://localhost:11434
OLLAMA_MODEL=qwen3.5:9b
QWEN_NUM_PREDICT=200
QWEN_SUMMARY_TOKENS=150
```

`HUB_TOKEN` must match the `qwen_local` entry in the hub's `HUB_CLIENTS` list.

## Run

PowerShell:

```powershell
cd client
.\run_qwen_client.ps1
```

Command Prompt:

```bat
cd client
run_qwen_client.bat
```

Or: `python qwen_client.py`

The client long-polls / polls `POST /tasks/claim` and loads `GET /tasks/{id}/context`. In the default `SUMMARIZER=qwen_local` mode the hub sends raw relevant + recent entries and a `summarize_locally` flag; the client then runs a short local Ollama pass (`num_predict=150`) before the task prompt (`num_predict=200`). If the laptop sleeps, the hub reaper will mark the task stale and reassign it.
