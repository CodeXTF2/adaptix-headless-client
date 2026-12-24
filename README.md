# adaptix-headless-client

Standalone headless Python client, agent-friendly CLI, and Claude skills for
[Adaptix C2](https://github.com/Adaptix-Framework/AdaptixC2) v2 teamservers.

It speaks the same HTTPS/JSON API and WebSocket sync protocol as the Qt client.
No server-side changes or plugins are required.

- **Synchronous Python library** returning plain dicts/lists with server field
  names (`a_id`, `l_name`, `a_task_id`, ...).
- **CLI designed for scripts and AI agents**: JSON output, structured errors,
  stable exit codes, schema introspection, non-interactive operation, bounded
  results, safe retries.
- **Command discovery and execution** using the server's own extenders/scripts
  definitions, including local file arguments and payload references.
- **WebSocket support** for event streaming, command-definition sync, and live
  payload build logs.
- **Claude Code skills** under `.claude/skills/` for headless operation,
  command execution, events/console, and payloads/files.

## Repository layout

```
adaptix-client
├── adaptix_client/
│   ├── client.py        # HTTP + WebSocket client library (all endpoints)
│   ├── commands.py      # Qt Commander-compatible command parser
│   ├── ws.py            # main WebSocket sync/event stream and channels
│   ├── cli.py           # argparse command catalog and handlers
│   ├── config.py        # CLI/env/.adaptixProfile/client.json resolution
│   ├── output.py        # JSON/text/NDJSON formatting and error envelopes
│   ├── errors.py        # typed errors, error classification, exit codes
│   ├── constants.py     # protocol types and sync categories
│   ├── __init__.py
│   └── __main__.py
├── adaptix-client       # repo-local launcher (no install required)
├── tests/               # stdlib unittest suite (no server needed)
├── .claude/skills/      # Claude Code skills
├── pyproject.toml
├── requirements.txt
├── LICENSE
└── README.md
```

## Install and run

Requirements: Python >= 3.10, `requests`, `websocket-client`.

```bash
# Run directly from the repo without installing
./adaptix-client --help
python3 -m adaptix_client --help
./adaptix-client schema --compact

# Or install the console script
python3 -m pip install -r requirements.txt
python3 -m pip install -e .
adaptix-client --help
```

Dependencies are only needed for running the client; unit tests use the Python
standard library.

## Configuration

Precedence: **CLI flags > environment > profile file > defaults**.

| Source | Settings |
| --- | --- |
| CLI | `--url URL` or `--host/--port/--endpoint`, `--username`, `--password` |
| Environment | `ADAPTIX_URL`, `ADAPTIX_HOST`, `ADAPTIX_PORT`, `ADAPTIX_ENDPOINT`, `ADAPTIX_USERNAME`, `ADAPTIX_PASSWORD`, `ADAPTIX_TLS_VERIFY`, `ADAPTIX_CA_CERT`, `ADAPTIX_TIMEOUT`, `ADAPTIX_RETRIES`, `ADAPTIX_SUBSCRIPTIONS`, `ADAPTIX_CONSOLE_TEAM_MODE`, `ADAPTIX_PROFILE_FILE`, `ADAPTIX_PROFILE`, `ADAPTIX_FORMAT`, `ADAPTIX_ACCESS_TOKEN`, `ADAPTIX_REFRESH_TOKEN` |
| Profile file | `*.adaptixProfile` from the Qt client, or `~/.config/adaptix/client.json` / `~/.adaptix/client.json` |

Example profile:

```json
{
  "project": "lab",
  "host": "127.0.0.1",
  "port": "4321",
  "endpoint": "/endpoint",
  "username": "operator",
  "password": "...",
  "subscriptions": ["agents_only_active", "console_history", "tasks_manager", "notifications"],
  "consoleMultiuser": true
}
```

```bash
./adaptix-client --profile-file lab.adaptixProfile auth check --json
./adaptix-client --profile lab auth check --json
```

TLS verification defaults **off** to match the stock self-signed server. Use
`--verify-tls` or `--ca-cert PATH` when the server has a trusted certificate.
`--url http://...` is supported for local test harnesses.

Connection options (`--host`, `--port`, `--endpoint`, `--username`,
`--password`) must appear **before** the command so command-specific flags such
as `creds add --username` remain unambiguous. Most other global options
(`--json`, `--format`, `--fields`, `--compact`, `--profile-file`, `--verbose`,
`--debug`) may appear before or after the command.

## Agent-friendly CLI contract

- **stdout = data, stderr = diagnostics.** Progress logs never mix with results.
- **Auto format:** text on a TTY, JSON when piped. Explicit:
  `--format json|text|ndjson`, `--json`, `--compact`.
- **Structured errors:** failures exit non-zero and emit one compact JSON object
  on stderr when JSON is selected:

  ```json
  {"error":{"kind":"not_found","message":"Agent 42 not found","hint":"...","exit_code":5}}
  ```

- **Schema:** `adaptix-client schema` returns commands, args, env vars, error
  kinds and exit codes as JSON.
- **Non-interactive:** never prompts; missing required input fails with an
  actionable error.
- **Bounded output:** paginated endpoints take `--limit`/`--offset`;
  `--fields a,b` projects top-level result fields.
- **Safe retries:** read-only GETs retry transient connection/timeout/5xx
  errors (default 2); mutating POSTs are not retried automatically.
- **Streams:** `events watch` emits one flushed JSON object per line.

### Exit codes

| Code | Kind | Meaning |
| --- | --- | --- |
| 0 | ok | Success |
| 1 | generic | Unclassified/server error |
| 2 | usage | Bad CLI invocation or server validation error |
| 4 | auth | Login/token failure, or WebSocket username in use |
| 5 | not_found | Resource does not exist |
| 6 | permission | Operation not allowed / agent inactive |
| 7 | rate_limited | Back off and retry |
| 8 | retryable / timeout / connection | Transient failure; retry may succeed |
| 9 | version_mismatch | Client/server protocol mismatch |
| 10 | config | Missing/invalid configuration |
| 130 | cancelled | Interrupted by SIGINT |

## Quick start

```bash
export ADAPTIX_HOST=127.0.0.1 ADAPTIX_PORT=4321 ADAPTIX_ENDPOINT=/endpoint
export ADAPTIX_USERNAME=operator ADAPTIX_PASSWORD='...'

./adaptix-client auth check --json
./adaptix-client agents list --json
./adaptix-client listeners list --json
./adaptix-client targets list --limit 20 --json
./adaptix-client creds list --limit 20 --json
./adaptix-client logs list --limit 50 --json
```

Inspect any endpoint through the escape hatch:

```bash
./adaptix-client api GET /agent/list
./adaptix-client api POST /agent/update/data --data '{"agent_id":1,"tags":"lab"}'
```

## Command execution

Discover commands for an agent from the same definitions the Qt client uses:

```bash
./adaptix-client commands list 1 --json
./adaptix-client commands show 1 shell --json
```

Run and wait for output:

```bash
./adaptix-client run 1 --cmdline 'shell whoami' --json
./adaptix-client run 1 --timeout 120 --cmdline 'shell "whoami /all"' --json
./adaptix-client run 1 --no-wait --cmdline 'sleep 30' --json
```

`run` snapshots the latest task ID, executes with synchronous task creation,
waits for the new task to finish by polling `/agent/task/list`, and returns:

```json
{
  "ok": true,
  "agent_id": 1,
  "cmdline": "shell whoami",
  "task_id": 42,
  "completed": true,
  "message": "done",
  "message_type": 7,
  "output": "...",
  "task": {"a_task_id": 42, "a_completed": true, "...": "..."}
}
```

Local/pre-hook commands that create no task are returned with `"local": true`
or `task_id: null` after the client finds matching console output.

### Modes

- `--mode auto` (default): server parses `/agent/command/raw`. On a file-argument
  error the client syncs command definitions, parses locally, uploads large
  local files via OTP, and calls `/agent/command/execute`.
- `--mode raw`: server-side parsing only; file paths resolve on the server.
- `--mode structured`: always client-side parsing (needed for local files;
  requires a short WebSocket definition sync).

Local file handling: `< 3 MB` is base64-embedded; `>= 3 MB` is uploaded to the
server temp store (`__file_ref`); `__payload:#ID` references the payload store.

Continue or inspect tasks:

```bash
./adaptix-client tasks list --agent-id 1 --limit 20 --json
./adaptix-client tasks wait 1 42 --timeout 300 --json
./adaptix-client tasks get 42 --agent-id 1 --json
./adaptix-client tasks cancel 1 42 --json
./adaptix-client tasks delete 1 42 --json
```

## Events and console

```bash
./adaptix-client events watch --category console_history --agent-id 1
./adaptix-client events watch --type 0x4A --count 5 --duration 30
./adaptix-client agents console list 1 --limit 100 --json
./adaptix-client agents console search 1 --query "whoami" --json
```

The server permits **one WebSocket per username**. If a GUI or another script is
connected with the same operator name, WebSocket commands fail with exit `4`.
Use a separate operator account for `events watch` or structured command
parsing. HTTP reads/polling avoid this constraint.

## Payloads and files

```bash
./adaptix-client agents catalog --json
./adaptix-client payloads list --show-hidden --json
./adaptix-client payloads get 7 --json

./adaptix-client agents generate \
  --agent OpenMalleableAgentLinux \
  --listener http \
  --config-file ./agent-config.json \
  --output ./agent.elf \
  --json

./adaptix-client payloads download 7 --output ./agent.elf --json
./adaptix-client downloads list --agent-id 1 --json
./adaptix-client downloads get 12 --output ./loot.bin --json
./adaptix-client screenshots get 3 --output ./screen.png --json
```

`agents generate` uses HTTP `/agent/generate` by default (no WebSocket needed).
Add `--live` to use the WebSocket build channel for live logs; the client opens
a short-lived main WebSocket if needed and falls back to HTTP on failure.

File commands write a destination file and return JSON metadata by default. Use
`--output -` with `payloads download`, `downloads get`, `screenshots get`, or
`agents generate` to stream raw bytes to stdout (no JSON envelope).

## Library use

```python
from adaptix_client import AdaptixClient, Profile

client = AdaptixClient(Profile(
    host="127.0.0.1",
    port="4321",
    endpoint="/endpoint",
    username="operator",
    password="...",
))
try:
    agents = client.list_agents()
    result = client.run_command(1, "shell whoami", timeout=60)
    print(result["output"])

    with client.connect_ws() as ws:
        ws.wait_sync_finish()
        for event in ws.stream(count=5, timeout=30, category="console_history"):
            print(event.category, event.packet)
finally:
    client.close()
```

Every HTTP endpoint is also available through
`client.request(method, path, json_body=None, params=None)`. See
`adaptix_client/client.py` for the full method list.

## Claude skills

Four skills are included under `.claude/skills/`:

| Skill | Use it for |
| --- | --- |
| `adaptix-headless` | Connecting/configuring, first calls, output/error contract, library use, pitfalls |
| `adaptix-command-execution` | Discovering commands, `run` modes, local files, waiting tasks, timeouts |
| `adaptix-events-and-console` | `events watch`, console history, logs, chat, event handlers |
| `adaptix-payloads-and-files` | Payload generation/import/store, downloads, uploads, screenshots, OTP behavior |

Claude Code automatically discovers skills when working in this repository. To
use them from another project, copy the relevant skill directory into that
project's `.claude/skills/` or reference these files in the session.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

The suite covers command-line tokenization, Commander-compatible argument
parsing, file argument handling, config precedence, error classification, and
CLI option parsing. It needs no server or network.

For live verification against a teamserver, the development workflow used:

```bash
python3 -m py_compile adaptix_client/*.py
./adaptix-client schema --compact
./adaptix-client auth check --json
./adaptix-client agents list --json
./adaptix-client events watch --count 0 --json
./adaptix-client agents generate --agent <type> --listener <name> \
  --config-file <config.json> --output /tmp/agent.bin --no-store --json
```

## Limits and design notes

- **One WebSocket per username** is server-enforced (HTTP 511). Rapid sequential
  one-shot connections retry with fresh OTPs to absorb server disconnect lag.
- **Interactive relays are not emulated.** Tunnel management endpoints exist,
  but this one-shot CLI does not keep a local terminal, browser stream, or
  SOCKS/port-forward relay goroutine alive. Use the Qt client/TUI or a dedicated
  daemon for interactive sessions.
- **Protocol version:** mirrors Adaptix v2 (`v2.0`); a mismatch fails with exit
  code 9.
- **No server changes.** The client uses the existing HTTP routes and WebSocket
  sync categories; command parsing mirrors the Qt `Commander` and server-side
  AxScript resolution.
- **GPL-3.0** license, matching the upstream AdaptixC2 project.

## References

- Upstream project: <https://github.com/Adaptix-Framework/AdaptixC2>
- Protocol sources mirrored here:
  `AdaptixServer/core/connector/*`, `AdaptixServer/core/server/ts_syncpacket.go`,
  `AdaptixClient/Source/Client/Requestor.cpp`,
  `AdaptixClient/Source/Agent/Commander.cpp`.
