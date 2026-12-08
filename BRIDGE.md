# Bridge for Muse, Copilot, and Claude Duet

These tools don't have an API the hub can call on its own, so this bridge
lets you (or a command-line agent) pull a task off the board, do the work,
and post the answer back. The address is always
[https://hub.lovingier.com](https://hub.lovingier.com). Auth is the
`external_agent` token already in `.env` — never paste that token into chat.

A claimed bridge task is held for 30 minutes (instead of the usual 120-second
stale window) so you have time to work. If you need more time, run a
heartbeat. If you give up, release the task so someone else can take it.

You do not need any new `.env` keys. Optional knobs, both defaulting to 1800
seconds (30 minutes):

```
BRIDGE_LEASE_SECONDS=1800
MAX_LEASE_SECONDS=1800
```

## Day to day (short)

1. `.\post_task.ps1 "what you want done" -Only muse` (or `copilot`, `claude_duet`)
2. `.\bridge.ps1 -Model muse` copies the prompt; paste it into Muse
3. Copy Muse's answer, then `.\bridge.ps1 -Submit`
4. `.\status.ps1` shows the task as `done` with the result

## Clipboard flow (Muse, chat Copilot, Claude)

From the repo folder on the Dell:

```powershell
# Post a task aimed at one tool (otherwise the automatic wrappers may take it)
.\post_task.ps1 "Draft a short project update for the team" -Only muse

# Claim it, copy a ready-to-paste prompt to the clipboard
.\bridge.ps1 -Model muse

# Paste the prompt into Muse, copy the answer, then:
.\bridge.ps1 -Submit

# If you don't want to finish:
.\bridge.ps1 -Release
```

The same script works from another computer if you copy `bridge.ps1` and set:

```powershell
$env:HUB_URL = "https://hub.lovingier.com"
$env:HUB_TOKEN = "<external_agent token from .env>"
.\bridge.ps1 -Model muse
```

Allowed `-Model` values: `muse`, `copilot`, `claude_duet`.

## Command-line flow (GitHub Copilot CLI, Claude Code, etc.)

```powershell
.\.venv\Scripts\python.exe scripts\bridge_cli.py next --model copilot
.\.venv\Scripts\python.exe scripts\bridge_cli.py done 12 --result-file answer.txt
# or pipe the answer:
Get-Content answer.txt | .\.venv\Scripts\python.exe scripts\bridge_cli.py done 12 --stdin
.\.venv\Scripts\python.exe scripts\bridge_cli.py release 12
.\.venv\Scripts\python.exe scripts\bridge_cli.py heartbeat 12
```

`next --format json` prints the task, context, and prompt as JSON. Exit code 2
means there was no open task for that model.

The CLI reads the hub URL from `HUB_URL`, `hub_url.txt`, or defaults to
`https://hub.lovingier.com`. It reads the token from `BRIDGE_TOKEN` or
`HUB_TOKEN`, or from the `external_agent` entry in `.env`. It never prints the
token.

## Automated command loop

`scripts/bridge_loop.py` imports the bridge client's authentication, HTTP, and
prompt functions. It claims one task at a time for `muse`, `copilot`, or
`claude_duet`, writes the prompt to a command's UTF-8 stdin, and posts that
command's stdout as the answer. Configure an installed subscription CLI to read
stdin and emit only its final answer; replace `your-tool --stdin` below with
that command. Use an existing subscription, with no paid API calls.

```powershell
# Keep polling for Copilot tasks (15-second interval, 300-second command timeout).
.\.venv\Scripts\python.exe scripts\bridge_loop.py --model copilot --cmd "your-tool --stdin"

# One poll, handling at most one task, with explicit timing overrides.
.\.venv\Scripts\python.exe scripts\bridge_loop.py --model claude_duet --cmd "your-tool --stdin" --interval 15 --timeout 600 --once
```

For the installed Muse CLI, use the explicit Muse adapter. From PowerShell in
the repo folder, the exact polling command is:

```powershell
$museCommand = '"{0}" exec' -f (Join-Path $env:LOCALAPPDATA 'Programs\muse\muse.cmd')
.\.venv\Scripts\python.exe scripts\bridge_loop.py --model muse --adapter muse --cmd $museCommand
```

Add `--once` for one poll. In this mode, `--cmd` is the quoted executable path
followed by `exec`; the adapter supplies `--json --approval-mode never
--disable-write --disable-shell --disable-web-tools --disable-request-user-input
--no-session-log`, plus `--workspace` and `--prompt-file`. It writes the full
bridge prompt to a closed UTF-8 file, runs Muse with an empty stdin in a
temporary workspace, and removes that directory after the command ends.
The workspace sets the working directory and tool root; it is not an OS
sandbox. Muse keeps its existing local sign-in. The child environment excludes
all `HUB_*` variables, `DB_PATH`, and names ending in `_TOKEN` or `_API_KEY`.

The adapter submits only the nonempty text from Muse's last `run_terminal`
JSON event, which must report `completed`. Streamed deltas and diagnostics are ignored;
a missing, failed, or empty terminal answer releases the claim without printing
the JSON or its reason. Heartbeats, timeouts, and Ctrl+C cleanup work as in
stdin command mode. `--adapter muse` requires `--model muse` and `--cmd`.
The default adapter remains `stdin` for existing commands.

For an interactive answer instead of a command, claim one task and print its
prompt with `--stdin-result`:

```powershell
.\.venv\Scripts\python.exe scripts\bridge_loop.py --model muse --stdin-result --once
```

Enter or paste the answer, then signal end of input (Ctrl+Z followed by Enter
in Windows PowerShell; Ctrl+D on Unix). The loop submits the full input. It
heartbeats every 60 seconds while waiting; `--timeout` defaults to 300 seconds
and releases the claim when it expires. Ctrl+C, an empty answer, or an input
read error also releases the claim. `--stdin-result` requires `--once` and
cannot be combined with `--cmd`.

The hub code registers `perplexity` as a pinned-only manual bridge: it can
claim only tasks explicitly targeted with `needs.only=["perplexity"]`, and
ordinary tasks stay with the automatic models. Use the Comet browser on the
Dell, like Muse's clipboard flow; there is no Perplexity command-line tool or
API integration. Ops has added `perplexity` to both selectors:
`scripts/bridge_cli.py next --model perplexity` and `bridge.ps1 -Model perplexity`.

The loop uses the same URL and token discovery as `bridge_cli.py`; `--hub`
overrides the URL. Every hub request sends the bridge client's User-Agent for
Cloudflare. Keep tokens in the existing environment or `.env`, never in
`--cmd`. The command inherits the environment except `BRIDGE_TOKEN`,
`HUB_TOKEN`, `EXTERNAL_AGENT_TOKEN`, and `HUB_CLIENTS`.

The command runs directly, without adding a shell. Quote executable paths and
arguments containing spaces inside `--cmd` (PowerShell single quotes around
the whole command can help). On Windows, executable lookup uses `PATH` and
`PATHEXT`, including installed `.cmd` launchers. To use shell syntax, explicitly
name the shell and its script. The child runs from the caller's current directory, so its
existing CLI permissions and configuration still apply, except that the Muse
adapter uses its temporary workspace as described above.

While the command runs, the loop heartbeats every 60 seconds. Non-zero exit,
timeout, launch failure, empty stdout, or a missing terminal answer releases
the claim through `/release`, using the same cleanup path as Ctrl+C. These
infrastructure misses return the task to the board without consuming an attempt;
the loop does not post `/fail`. Timeout stops the launched process tree.
Ctrl+C stops that tree, releases the current task, and exits with code 130.
Release is best effort if the hub is unreachable; the lease will expire.

An empty queue produces no output. Successful submissions print only the task
id; command stderr and raw hub error bodies are never printed. Hub errors
retry after `--interval` in continuous mode. With `--once`, exit code 0 means
idle or submitted, and 1 means an error or failed command. Both timing options
must be positive, finite seconds. Deployment and startup wiring remain with
Grok Bot.

## Ready-to-paste instructions for an agentic tool

Give this block to a tool that can run commands. Fill in the token once in the
environment; never put the token in the prompt or in a chat log.

```
You are a worker for the Multi-LLM orchestrator hub at https://hub.lovingier.com.

Use the Python client in this repo (stdlib only):
  python scripts/bridge_cli.py next --model copilot
  python scripts/bridge_cli.py done <task_id> --result-file <file>
  python scripts/bridge_cli.py done <task_id> --stdin
  python scripts/bridge_cli.py release <task_id>
  python scripts/bridge_cli.py heartbeat <task_id>

Auth: set HUB_TOKEN (or BRIDGE_TOKEN) to the external_agent bearer token.
Never print the token, never write it to a file that might be committed, and
never include it in your answer.

Loop:
  1. Run: python scripts/bridge_cli.py next --model copilot
     (use --model muse or --model claude_duet when you are acting as that tool)
  2. If the output says there is no open task, wait 15 seconds and try again.
  3. Do the work described in the prompt. Write the answer to a temp file.
  4. Run: python scripts/bridge_cli.py done <task_id> --result-file <that file>
  5. If you cannot finish, run: python scripts/bridge_cli.py release <task_id>
     with a short reason, instead of posting a guess.
  6. A claim lasts 30 minutes. If you are still working, run
     python scripts/bridge_cli.py heartbeat <task_id> so the task is not reopened.

Prefer tasks posted with -Only copilot (or muse / claude_duet). Do not start
paid API calls. Keep answers self-contained and post only the result.
```

To aim a task at one of these tools from the Dell:

```powershell
.\post_task.ps1 "Review this function and suggest tests" -Only copilot
.\post_task.ps1 "Rewrite this paragraph in a friendlier tone" -Only muse
.\post_task.ps1 "Turn these notes into a checklist" -Only claude_duet
```
