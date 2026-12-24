---
name: adaptix-headless
description: Use when connecting to, querying, or automating an Adaptix v2 teamserver headlessly with the adaptix-client CLI or Python library.
---

# Adaptix Headless Client

Use this skill whenever a task involves operating an Adaptix v2 teamserver from a
script, terminal, or AI agent without the Qt GUI.

## Run the client

From the repository root:

```bash
./adaptix-client --help
./adaptix-client schema --compact      # machine-readable command/arg/error contract
python3 -m adaptix_client --help
```

If installed with `pip install -e .`, use `adaptix-client` directly.

## Configure once, then reuse

Precedence: CLI flags > environment > profile file > defaults.

Environment variables:

```bash
export ADAPTIX_HOST=127.0.0.1
export ADAPTIX_PORT=4321
export ADAPTIX_ENDPOINT=/endpoint
export ADAPTIX_USERNAME=operator
export ADAPTIX_PASSWORD='...'
```

Or point at an existing Qt-client profile:

```bash
./adaptix-client --profile-file lab.adaptixProfile auth check --json
./adaptix-client --profile lab auth check --json
```

TLS verification defaults **off** to match the stock self-signed server. Use
`--verify-tls` or `--ca-cert PATH` when appropriate.

Connection options (`--host`, `--port`, `--endpoint`, `--username`,
`--password`) must come **before** the command. Most other global options
(`--json`, `--format`, `--fields`, `--compact`, `--verbose`, `--profile-file`)
can appear before or after the command.

## Output and error contract

- **stdout is data, stderr is diagnostics.** Never parse progress text from
  stdout.
- Piped output defaults to JSON; force it with `--json`.
- Use `--format text` for humans, `--format ndjson` for streams.
- Errors return non-zero and, in JSON mode, one compact JSON object on stderr:

```json
{"error":{"kind":"not_found","message":"Agent 42 not found","hint":"...","exit_code":5}}
```

Key exit codes: `2` usage, `4` auth, `5` not found, `6` permission, `8`
retryable/timeout/connection, `9` version mismatch, `10` config, `130`
cancelled.

Check `./adaptix-client schema` for the full command list and error table.

## First calls

```bash
./adaptix-client auth check --json
./adaptix-client agents list --json
./adaptix-client listeners list --json
./adaptix-client targets list --limit 20 --json
./adaptix-client creds list --limit 20 --json
./adaptix-client events types --json
```

Use `--fields a_id,a_hostname,a_os,a_listener` to keep JSON small.

## Escape hatch

Any existing server endpoint is reachable through `api`:

```bash
./adaptix-client api GET /agent/list
./adaptix-client api POST /agent/update/data --data '{"agent_id":1,"tags":"lab"}'
```

Use `api` only when no named subcommand fits; prefer named commands because
they normalize arguments and validate output.

## Python library

```python
from adaptix_client import AdaptixClient, Profile

client = AdaptixClient(Profile(
    host="127.0.0.1", port="4321", endpoint="/endpoint",
    username="operator", password="...",
))
try:
    agents = client.list_agents()
    print(agents)
finally:
    client.close()
```

All methods return plain dicts/lists using server field names (`a_id`,
`a_listener`, `a_task_id`, ...). See `adaptix_client/client.py` for methods.

## Pitfalls

- The server allows only **one WebSocket per username**. `events watch`,
  command-definition sync, and structured command parsing fail with exit 4 if
  another GUI/CLI is connected under the same username. Use a separate operator
  account or close the other client.
- The CLI is one-shot and non-interactive; it never prompts. Missing config
  fails with exit 10.
- One-shot tunnel start endpoints do not keep a local SOCKS/port-forward relay
  alive. Do not expect `tunnels start-*` to proxy traffic by itself.
- Mutating POSTs are not retried automatically; only safe reads retry.

## Workflow patterns

- Recon/data: `agents list`, `listeners list`, `creds list`, `targets list`,
  `payloads list`, `logs list`, `groups list`.
- Command execution: see the `adaptix-command-execution` skill.
- Live monitoring: see the `adaptix-events-and-console` skill.
- Payloads and files: see the `adaptix-payloads-and-files` skill.
