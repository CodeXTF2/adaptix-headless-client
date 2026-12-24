---
name: adaptix-command-execution
description: Use when running commands through Adaptix v2 agents, discovering agent command syntax, waiting for task output, or handling local file arguments in headless mode.
---

# Adaptix Command Execution

This skill covers discovering agent commands, executing them headlessly, and
waiting for results.

## 1. Find the agent

```bash
./adaptix-client agents list --json
./adaptix-client agents get 1 --json
```

Agent IDs are `a_id`; listing does not require a WebSocket.

## 2. Discover commands available to that agent

Command definitions come from extenders/scripts sync packets, exactly like the
Qt client help:

```bash
./adaptix-client commands list 1 --json
./adaptix-client commands show 1 shell --json
```

`commands list` returns groups with `enabled`, `commands`, argument types and
required/default metadata. Use `commands show` before executing anything whose
argument shape is unknown.

## 3. Execute and wait

```bash
./adaptix-client run 1 --cmdline 'shell whoami' --json
./adaptix-client run 1 --timeout 120 --cmdline 'shell "whoami /all"' --json
./adaptix-client run 1 --no-wait --cmdline 'sleep 30' --json
```

Positional form works for simple commands:

```bash
./adaptix-client run 1 shell whoami --json
```

For anything with quotes, spaces, redirection-like syntax, or flags inside the
agent command, prefer `--cmdline` so no local shell/argparse rewriting occurs.

`run` returns:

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
  "task": { "a_task_id": 42, "a_completed": true, "...": "..." }
}
```

For local/pre-hook commands that create no agent task, the result has
`"local": true` (or `task_id: null`) and may include `help`, `message`, `text`.

If the task does not complete before `--timeout`, the command exits `8`
(`timeout`) and the JSON error includes `details.task_id`. Continue with:

```bash
./adaptix-client tasks wait 1 42 --timeout 300 --json
./adaptix-client tasks get 42 --agent-id 1 --json
```

## Execution modes

- `--mode auto` (default): `POST /agent/command/raw`, parsed by the server. If
  the server reports a file-argument error, the client syncs command
  definitions, parses locally, uploads large local files through OTP, and calls
  `/agent/command/execute`.
- `--mode raw`: always server-side parsing. File paths resolve on the **server**
  filesystem/sandbox, not the caller's machine.
- `--mode structured`: always client-side parsing from synced definitions.
  Needed when passing local file arguments; opens a short WebSocket sync, so it
  requires an unused operator username.

Local file arguments:

- `__payload:#12` references a server payload-store object.
- Small local files are embedded as base64.
- Files >= 3 MB are uploaded to the server temp store and referenced with
  `__file_ref`.
- With `--mode raw`, local paths usually fail unless they exist on the server.

## Task management

```bash
./adaptix-client tasks list --agent-id 1 --limit 20 --json
./adaptix-client tasks list --agent-id 1 --completed false --json
./adaptix-client tasks wait 1 42 --timeout 120 --json
./adaptix-client tasks cancel 1 42 --json
./adaptix-client tasks delete 1 42 --json
```

Use `--filter`, `--sort`, `--order` and `--limit` for larger task pages.

## Troubleshooting

- `Command not found`: run `commands list <agent_id>`.
- `Command group ... is disabled`: enable it with
  `./adaptix-client agents command-groups set <agent_id> --group <name> --enabled`.
- `File not found` in local structured parsing: verify the local path; use
  `__payload:#ID` if the file is already in the payload store.
- Exit `8` timeout: the task was created; capture the `task_id` from the error
  details and poll with `tasks wait`/`tasks get`.
- Exit `4` with `already connected`: close the other client using that username
  or use a separate operator account for structured/file-argument runs.
- No task appears: the command may be local or handled by a pre-hook; check
  `agents console list <agent_id> --limit 20 --json`.
