---
name: adaptix-events-and-console
description: Use when streaming Adaptix v2 WebSocket events, inspecting agent console history, reading server logs, or working with chat/event handlers headlessly.
---

# Adaptix Events and Console

Use this skill for realtime monitoring and historical output from an Adaptix
v2 teamserver.

## Realtime event stream

`events watch` connects a WebSocket, performs initial sync, then emits realtime
packets as one JSON object per line (NDJSON) on stdout:

```bash
./adaptix-client events watch --category console_history --agent-id 1
./adaptix-client events watch --type 0x4A --count 5 --duration 30
./adaptix-client events watch --category notifications --count 1 --duration 10
```

Options:

- `--category CATEGORY` — broker category filter (e.g. `notifications`,
  `console_history`, `tasks_manager`, `agents`, `downloads_history`).
- `--type INT` — wire packet type filter; accepts hex (`0x69`, `0x4A`).
- `--agent-id ID` — filter packet fields `a_id`/`a_agent_id`/`agent_id`.
- `--count N` — exit after N emitted events.
- `--duration SECONDS` — stop after this many seconds.
- `--sync-timeout SECONDS` — cap initial sync time.
- Global `--subscriptions CSV` overrides default WebSocket subscriptions.
- Global `--no-console-team-mode` limits console events to this client.

Important: the server allows **one WebSocket per username**. If another Qt
client or script is connected as the same user, the connection fails with exit
`4` (`User already connected`). Use a separate operator account for watchers.

Useful packet types: notifications `0x13`, task sync/update `0x49`/`0x4A`,
console local/error/out `0x67`/`0x68`/`0x69`, console task sync/update
`0x6A`/`0x6B`, listener events `0x31`–`0x33`, agent events `0x41`–`0x46`.

## Console history (HTTP)

```bash
./adaptix-client agents console list 1 --limit 100 --json
./adaptix-client agents console list 1 --after-id 1234 --limit 100 --json
./adaptix-client agents console search 1 --query "whoami" --limit 50 --json
```

Console results preserve server packet objects (`type`, `a_cmdline`,
`a_text`, `a_task_id`, `a_message`, ...). Use this when you need output from a
command that created no task or want to inspect prior output without a
WebSocket.

## Server logs

```bash
./adaptix-client logs list --limit 100 --json
./adaptix-client logs list --source agent --category Event --contains login --json
```

## Chat (shared operator channel)

```bash
./adaptix-client chat history --limit 50 --json
./adaptix-client chat send "note for operators" --json
./adaptix-client chat search --query "target" --json
./adaptix-client chat todo-get --json
./adaptix-client chat todo-update "current objective" --json
```

Chat history items returned by HTTP use server field names
(`Id`, `Message`, `Username`, ...); delete/edit/react commands take the numeric
ID.

## Event handlers and custom events

```bash
./adaptix-client events types --json
./adaptix-client events handlers list --limit 50 --json
./adaptix-client events handlers get <handler_id> --json
./adaptix-client events handlers register --data @handler.json --json
./adaptix-client events handlers enable <handler_id> --json
./adaptix-client events handlers disable <handler_id> --json
./adaptix-client events handlers remove <handler_id> --json
./adaptix-client events mute <event> --json
./adaptix-client events unmute <event> --json
./adaptix-client events mutes --json
./adaptix-client events emit <event> --text "hello" --json
```

## Practical notes

- `events watch` writes synchronized batches only after `/sync` completes;
  initial history is consumed silently. Use HTTP list commands for history and
  WebSocket for deltas.
- Long-running watchers are interrupted with Ctrl-C (exit `130`); use
  `--count` or `--duration` in automation.
- Prefer `--json`/default piped JSON and process the stream line-by-line.
- If you do not need realtime events, HTTP polling (`tasks list`,
  `agents console list`) avoids the single-WebSocket-per-username constraint.
