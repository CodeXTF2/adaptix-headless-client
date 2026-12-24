---
name: adaptix-payloads-and-files
description: Use when generating Adaptix v2 agent payloads, downloading agent files or screenshots, managing payload store entries, or handling uploads/downloads headlessly.
---

# Adaptix Payloads and Files

Use this skill for payload generation, payload store operations, and file
transfers through an Adaptix v2 teamserver.

## Payload store

```bash
./adaptix-client agents catalog --json          # registered agent types
./adaptix-client payloads list --limit 50 --json
./adaptix-client payloads list --show-hidden --json
./adaptix-client payloads get 7 --json
./adaptix-client payloads sync --json
```

`payloads get` includes metadata such as `p_config`, `p_listeners`, `p_arch`,
`p_type`, and `p_filename`; use `p_config` as a template when building the
same agent type.

Mutate payload metadata:

```bash
./adaptix-client payloads update 7 --name "lab-linux" --notes "test" --json
./adaptix-client payloads hide 7 --json
./adaptix-client payloads hide 7 --visible --json
./adaptix-client payloads set-tag 7 --tag lab --json
./adaptix-client payloads set-color 7 --background '#203040' --foreground '#ffffff' --json
./adaptix-client payloads remove 7 --hard --json
```

## Generate an agent payload

```bash
./adaptix-client agents generate \
  --agent OpenMalleableAgentLinux \
  --listener http \
  --config-file ./agent-config.json \
  --output ./agent.elf \
  --json
```

Options:

- `--agent` — agent registration name from `agents catalog`.
- `--listener` — listener name; repeatable (`--listener http --listener https`).
- `--config` / `--config-file` — agent config JSON string (`@file`, plain path,
  or inline JSON) / path to config file.
- `--output PATH` — destination file or existing directory; `-` streams raw
  bytes on stdout.
- `--no-store` — do not add to the payload store.
- `--live` — use the WebSocket build channel for live logs; opens a short
  WebSocket client automatically and falls back to HTTP if unavailable.
- `--timeout SEC` — build timeout (default 180).
- Global `--verbose` writes build logs to stderr.

Default build path is the HTTP `/agent/generate` endpoint (no WebSocket/unique
username needed). Result JSON reports `path`, `size`, `sha256`, `source`
(`http` or `channel`), and `logs`.

## Download files

```bash
./adaptix-client downloads list --agent-id 1 --limit 50 --json
./adaptix-client downloads get 12 --output ./loot.bin --json
./adaptix-client downloads get 12 --output - > loot.bin
```

`downloads get` uses the OTP streaming endpoint, avoids loading large files into
JSON, writes atomically (`*.part` then rename) and reports filename, path, size
and SHA-256. Use `--output -` for raw bytes on stdout (no JSON envelope).

Payload download:

```bash
./adaptix-client payloads download 7 --output ./agent.elf --json
./adaptix-client payloads download 7 --output - > agent.elf
```

Screenshots:

```bash
./adaptix-client screenshots list --limit 50 --json
./adaptix-client screenshots get 3 --output ./screen.png --json
./adaptix-client screenshots get 3 --output - > screen.png
```

Uploads made by agents:

```bash
./adaptix-client uploads list --agent-id 1 --json
./adaptix-client uploads delete 5 --json
```

Other file metadata operations:

```bash
./adaptix-client downloads set-tag 12 --tag exfil --json
./adaptix-client downloads delete 12 --json
./adaptix-client screenshots set-note 3 --note "desktop" --json
./adaptix-client screenshots remove 3 --json
```

## Import a payload file

```bash
./adaptix-client payloads import \
  --file ./agent.elf --name "imported-linux" \
  --agent-type OpenMalleableAgentLinux --arch x64 \
  --listener http --json
```

## Using files in agent commands

Inside agent command arguments:

- `__payload:#ID` references a payload-store object (resolved server-side).
- Under `--mode auto/structured`, local files < 3 MB are base64-embedded and
  larger files are uploaded via OTP `tmp_upload`.
- Under `--mode raw`, file paths are resolved on the **server** filesystem.
- Large upload requires a short WebSocket sync for definitions; see the
  `adaptix-command-execution` skill for the one-WebSocket-per-username caveat.

## Notes

- The stock teamserver uses a self-signed certificate; TLS verification is off
  by default (`--verify-tls` / `--ca-cert` to enable).
- `payloads download --output -` and `downloads get --output -` emit raw bytes,
  not JSON; direct stderr to a separate stream when checking status.
- Builds and downloads can be slow; set `--timeout` / `--request-timeout`
  accordingly instead of relying on defaults.
