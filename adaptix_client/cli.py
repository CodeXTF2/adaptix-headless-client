"""Command-line interface for the headless Adaptix client.

Global options are accepted anywhere (before or after the command) so agents
can use a single predictable invocation shape. Data goes to stdout; progress,
logs and structured errors go to stderr. JSON is the default when piped.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from .client import AdaptixClient
from .config import load_profile
from .errors import (
    AdaptixError,
    CancelledError,
    ConfigError,
    UsageError,
)
from .output import (
    emit,
    emit_error,
    emit_event,
    error_catalog,
)

VERSION = "0.1.0"
PROG = "adaptix-client"
NO_OUTPUT = object()


# ------------------------------------------------------------------ global option extraction

# Connection options are only treated as globals before the command path so
# command-specific flags like `creds add --username` keep their meaning.
_GLOBAL_CONNECTION_VALUE_OPTS = {
    "--host": "host",
    "--port": "port",
    "--endpoint": "endpoint",
    "--username": "username",
    "--password": "password",
}

_GLOBAL_VALUE_OPTS = {
    "--format": "format",
    "-o": "format",
    "--profile-file": "profile_file",
    "--profile": "profile",
    "--url": "url",
    "--ca-cert": "ca_cert",
    "--request-timeout": "timeout",
    "--retries": "retries",
    "--subscriptions": "subscriptions",
    "--access-token": "access_token",
    "--refresh-token": "refresh_token",
    "--fields": "fields",
}

_GLOBAL_FLAG_OPTS = {
    "--json": ("format", "json"),
    "--compact": ("compact", True),
    "--insecure": ("verify_tls", False),
    "--verify-tls": ("verify_tls", True),
    "--no-color": ("no_color", True),
    "--console-team-mode": ("console_team_mode", True),
    "--no-console-team-mode": ("console_team_mode", False),
    "--debug": ("debug", True),
    "--verbose": ("verbose", True),
}

GLOBAL_ARG_SPECS = [
    {"name": "--format, -o", "values": ["auto", "json", "text", "ndjson"], "default": "auto",
     "description": "Output format; auto uses text on a TTY and JSON when piped."},
    {"name": "--json", "description": "Alias for --format json."},
    {"name": "--compact", "description": "Emit compact JSON instead of pretty-printed JSON."},
    {"name": "--fields", "description": "Comma-separated top-level fields to project from result objects."},
    {"name": "--profile-file", "description": "Path to a *.adaptixProfile / client JSON profile."},
    {"name": "--profile", "description": "Profile name or path to a *.adaptixProfile file."},
    {"name": "--url", "description": "Full endpoint base URL, e.g. https://host:4321/endpoint."},
    {"name": "--host", "description": "Teamserver host (default 127.0.0.1)."},
    {"name": "--port", "description": "Teamserver port (default 4321)."},
    {"name": "--endpoint", "description": "Connector endpoint path (default /endpoint)."},
    {"name": "--username", "description": "Operator username."},
    {"name": "--password", "description": "Operator password (prefer ADAPTIX_PASSWORD)."},
    {"name": "--verify-tls / --insecure", "description": "TLS verification; default off to match the Qt client."},
    {"name": "--ca-cert", "description": "CA certificate path; enables TLS verification."},
    {"name": "--request-timeout", "description": "HTTP request timeout in seconds (default 30)."},
    {"name": "--retries", "description": "Retry count for safe read-only requests (default 2)."},
    {"name": "--subscriptions", "description": "Comma-separated WebSocket subscription categories."},
    {"name": "--console-team-mode / --no-console-team-mode", "description": "Request shared console output."},
    {"name": "--debug", "description": "Include tracebacks for unexpected errors."},
    {"name": "--verbose", "description": "Write progress/logs to stderr."},
]


def extract_global_options(argv: list[str]) -> tuple[dict[str, Any], list[str]]:
    g: dict[str, Any] = {
        "format": None,
        "compact": False,
        "fields": None,
        "profile_file": None,
        "profile": None,
        "url": None,
        "host": None,
        "port": None,
        "endpoint": None,
        "username": None,
        "password": None,
        "verify_tls": None,
        "ca_cert": None,
        "timeout": None,
        "retries": None,
        "subscriptions": None,
        "console_team_mode": None,
        "access_token": None,
        "refresh_token": None,
        "debug": False,
        "verbose": False,
    }
    rest: list[str] = []
    i = 0
    passthrough = False
    seen_command = False
    while i < len(argv):
        token = argv[i]
        if passthrough:
            rest.append(token)
            i += 1
            continue
        if token == "--":
            passthrough = True
            rest.append(token)
            i += 1
            continue
        if token in ("-h", "--help"):
            rest.append(token)
            i += 1
            continue
        if token in _GLOBAL_FLAG_OPTS:
            key, value = _GLOBAL_FLAG_OPTS[token]
            g[key] = value
            i += 1
            continue
        if "=" in token and token.startswith("-"):
            opt, value = token.split("=", 1)
            if opt in _GLOBAL_VALUE_OPTS:
                g[_GLOBAL_VALUE_OPTS[opt]] = value
                i += 1
                continue
            if not seen_command and opt in _GLOBAL_CONNECTION_VALUE_OPTS:
                g[_GLOBAL_CONNECTION_VALUE_OPTS[opt]] = value
                i += 1
                continue
            if opt in _GLOBAL_FLAG_OPTS:
                key, _ = _GLOBAL_FLAG_OPTS[opt]
                g[key] = value.lower() in {"1", "true", "yes", "on"}
                i += 1
                continue
            rest.append(token)
            i += 1
            continue
        if token in _GLOBAL_VALUE_OPTS:
            if i + 1 >= len(argv):
                raise UsageError(f"Option {token} requires a value")
            g[_GLOBAL_VALUE_OPTS[token]] = argv[i + 1]
            i += 2
            continue
        if not seen_command and token in _GLOBAL_CONNECTION_VALUE_OPTS:
            if i + 1 >= len(argv):
                raise UsageError(f"Option {token} requires a value")
            g[_GLOBAL_CONNECTION_VALUE_OPTS[token]] = argv[i + 1]
            i += 2
            continue
        if not token.startswith("-"):
            seen_command = True
        rest.append(token)
        i += 1
    return g, rest


# ------------------------------------------------------------------ command registry

@dataclass
class ArgSpec:
    name: str
    flags: tuple[str, ...] = ()
    kind: str = "str"  # str, int, float, json, choice, bool
    required: bool = False
    help: str = ""
    choices: tuple = ()
    nargs: Any = None
    action: str | None = None
    default: Any = None
    metavar: str | None = None


@dataclass
class CommandSpec:
    path: tuple[str, ...]
    help: str
    handler: Callable
    args: list[ArgSpec] = field(default_factory=list)
    effects: str = "read_only"
    output_kind: str = "data"
    stream: bool = False
    description: str = ""


COMMANDS: list[CommandSpec] = []


def register(
    path: str,
    help_text: str,
    handler: Callable,
    args: Iterable[ArgSpec] | None = None,
    *,
    effects: str = "read_only",
    output_kind: str = "data",
    stream: bool = False,
    description: str = "",
) -> None:
    COMMANDS.append(
        CommandSpec(
            path=tuple(path.split()),
            help=help_text,
            handler=handler,
            args=list(args or []),
            effects=effects,
            output_kind=output_kind,
            stream=stream,
            description=description or help_text,
        )
    )


def _flatten(values: Iterable[Iterable[str]] | None) -> list[str]:
    out: list[str] = []
    for value in values or []:
        if isinstance(value, str):
            for part in value.split(","):
                part = part.strip()
                if part:
                    out.append(part)
        else:
            for part in value:
                part = str(part).strip()
                if part:
                    out.append(part)
    return out


def _json_arg(value: str) -> Any:
    text = value.strip()
    if text.startswith("@") or (not text.startswith(("{", "[")) and Path(text).is_file()):
        path = Path(text[1:] if text.startswith("@") else text).expanduser()
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise argparse.ArgumentTypeError(f"cannot read JSON file {path}: {exc}")
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise argparse.ArgumentTypeError(f"invalid JSON: {exc}")


def _int_auto(value: str) -> int:
    try:
        return int(value, 0)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid integer: {value!r}")


def _read_text_or_file(value: str | None, file_path: str | None) -> str:
    if file_path:
        try:
            return Path(file_path).expanduser().read_text(encoding="utf-8")
        except OSError as exc:
            raise ConfigError(f"Cannot read {file_path}: {exc}")
    if value is None:
        raise UsageError("A config value or --config-file is required")
    text = value.strip()
    if text.startswith("@"):
        path = Path(text[1:]).expanduser()
        try:
            return path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ConfigError(f"Cannot read {path}: {exc}")
    if text.startswith(("{", "[")):
        return value
    candidate = Path(text).expanduser()
    if candidate.is_file():
        try:
            return candidate.read_text(encoding="utf-8")
        except OSError as exc:
            raise ConfigError(f"Cannot read {candidate}: {exc}")
    return value


def _parse_json_or_data(value: str | None) -> Any:
    if value is None:
        return None
    try:
        return _json_arg(value)
    except argparse.ArgumentTypeError as exc:
        raise UsageError(str(exc))


def _make_client(g: dict[str, Any]) -> AdaptixClient:
    cli = {
        "profile_file": g.get("profile_file"),
        "profile": g.get("profile"),
        "url": g.get("url"),
        "host": g.get("host"),
        "port": g.get("port"),
        "endpoint": g.get("endpoint"),
        "username": g.get("username"),
        "password": g.get("password"),
        "verify_tls": g.get("verify_tls"),
        "ca_cert": g.get("ca_cert"),
        "timeout": g.get("timeout"),
        "retries": g.get("retries"),
        "subscriptions": g.get("subscriptions"),
        "console_team_mode": g.get("console_team_mode"),
        "access_token": g.get("access_token"),
        "refresh_token": g.get("refresh_token"),
    }
    profile = load_profile(cli)
    return AdaptixClient(profile)


def _write_output_file(result: dict, output: str | None, *, default_name: str | None = None) -> dict | None:
    """Write bytes from a download result to a file or stdout."""
    filename = result.get("filename") or default_name or "download.bin"
    content = result.get("content")
    if output == "-":
        if content is not None:
            sys.stdout.buffer.write(content)
            sys.stdout.buffer.flush()
            return None
        raise UsageError("This command cannot stream to stdout without in-memory content")
    dest_text = output or filename
    dest = Path(dest_text).expanduser()
    if dest.exists() and dest.is_dir():
        dest = dest / filename
    dest.parent.mkdir(parents=True, exist_ok=True)
    if content is not None:
        dest.write_bytes(content)
        size = len(content)
    else:
        # Caller already wrote the file (streaming OTP path).
        path = result.get("path")
        if path and Path(path).resolve() != dest.resolve():
            Path(path).replace(dest)
        size = result.get("size", 0)
    return {
        "ok": True,
        "filename": filename,
        "path": str(dest),
        "size": size,
        "sha256": hashlib.sha256(dest.read_bytes()).hexdigest(),
    }


# ------------------------------------------------------------------ handlers: meta

def _cmd_schema(args, g):
    schema = build_schema()
    compact = bool(g.get("compact"))
    print(json.dumps(schema, ensure_ascii=False, indent=None if compact else 2))
    return NO_OUTPUT


def _cmd_api(args, g):
    client = _make_client(g)
    try:
        body = _parse_json_or_data(args.data)
        params = None
        if args.param:
            params = {}
            for item in args.param:
                if "=" not in item:
                    raise UsageError(f"--param expects key=value, got {item!r}")
                key, value = item.split("=", 1)
                params[key] = value
        method = args.method.upper()
        if args.raw:
            data = client.request(method, args.path, params=params, raw=True)
            sys.stdout.buffer.write(data if isinstance(data, bytes) else str(data).encode())
            sys.stdout.buffer.flush()
            return NO_OUTPUT
        if body is None:
            if method in {"POST", "PUT", "PATCH"}:
                return client.request(method, args.path, {}, params=params)
            return client.request(method, args.path, params=params)
        return client.request(method, args.path, body, params=params)
    finally:
        client.close()


def _cmd_auth_check(args, g):
    client = _make_client(g)
    try:
        return client.auth_check()
    finally:
        client.close()


# ------------------------------------------------------------------ handlers: agents

def _cmd_agents_list(args, g):
    client = _make_client(g)
    try:
        agents = client.list_agents()
        return {"items": agents, "total": len(agents)}
    finally:
        client.close()


def _cmd_agents_catalog(args, g):
    client = _make_client(g)
    try:
        items = client.agent_catalog()
        return {"items": items, "total": len(items)}
    finally:
        client.close()


def _cmd_agents_get(args, g):
    client = _make_client(g)
    try:
        return client.get_agent(args.agent_id)
    finally:
        client.close()


def _cmd_agents_remove(args, g):
    client = _make_client(g)
    try:
        return client.remove_agents(args.agent_ids)
    finally:
        client.close()


def _cmd_agents_set_tag(args, g):
    client = _make_client(g)
    try:
        return client.set_agent_tag(args.agent_ids, args.tag)
    finally:
        client.close()


def _cmd_agents_set_mark(args, g):
    client = _make_client(g)
    try:
        return client.set_agent_mark(args.agent_ids, args.mark)
    finally:
        client.close()


def _cmd_agents_set_color(args, g):
    if not args.reset and (not args.background or not args.foreground):
        raise UsageError("Pass --background and --foreground, or use --reset")
    client = _make_client(g)
    try:
        return client.set_agent_color(
            args.agent_ids, args.background, args.foreground, reset=args.reset
        )
    finally:
        client.close()


def _cmd_agents_update(args, g):
    data = _parse_json_or_data(args.data) or {}
    if not isinstance(data, dict):
        raise UsageError("--data must be a JSON object")
    client = _make_client(g)
    try:
        return client.update_agent(args.agent_id, data)
    finally:
        client.close()


def _cmd_agents_command_groups_list(args, g):
    client = _make_client(g)
    try:
        return {"items": client.list_agent_command_groups(args.agent_id)}
    finally:
        client.close()


def _cmd_agents_command_groups_set(args, g):
    if bool(args.enabled) == bool(args.disabled):
        raise UsageError("Pass exactly one of --enabled or --disabled")
    enabled = bool(args.enabled)
    client = _make_client(g)
    try:
        return client.set_agent_command_group(args.agent_id, args.group, enabled)
    finally:
        client.close()


def _cmd_agents_console_list(args, g):
    client = _make_client(g)
    try:
        return client.agent_console(
            args.agent_id, after_id=args.after_id, around_id=args.around_id, limit=args.limit
        )
    finally:
        client.close()


def _cmd_agents_console_search(args, g):
    client = _make_client(g)
    try:
        return client.agent_console_search(
            args.agent_id, args.query, limit=args.limit, offset=args.offset
        )
    finally:
        client.close()


def _cmd_agents_generate(args, g):
    config = _read_text_or_file(args.config, args.config_file)
    listeners = _flatten(args.listener)
    if not listeners:
        raise UsageError("At least one --listener is required")
    client = _make_client(g)

    def on_log(status: int, message: str) -> None:
        if g.get("verbose"):
            print(f"[build:{status}] {message}", file=sys.stderr, flush=True)

    try:
        result = client.build_agent(
            args.agent,
            config,
            listeners,
            save_to_store=not args.no_store,
            description=args.description,
            timeout=args.timeout,
            on_log=on_log,
            live=bool(args.live),
        )
    finally:
        client.close()
    content = result["content"]
    filename = result["filename"]
    if args.output == "-":
        sys.stdout.buffer.write(content)
        sys.stdout.buffer.flush()
        return NO_OUTPUT
    dest_text = args.output or filename
    dest = Path(dest_text).expanduser()
    if dest.exists() and dest.is_dir():
        dest = dest / filename
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(content)
    return {
        "ok": True,
        "filename": filename,
        "path": str(dest),
        "size": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
        "source": result.get("source"),
        "logs": result.get("logs", []),
    }


# ------------------------------------------------------------------ handlers: commands/run

def _cmd_commands_list(args, g):
    client = _make_client(g)
    try:
        groups = client.command_groups_json(args.agent_id, refresh=args.refresh)
        return {"items": groups, "total": len(groups)}
    finally:
        client.close()


def _cmd_commands_show(args, g):
    client = _make_client(g)
    try:
        groups = client.command_definitions(args.agent_id, refresh=args.refresh)
        # Find the named command and return structured details or help text.
        target = args.name
        for group in groups:
            for command in group.commands:
                if command.name == target:
                    from .commands import command_to_json, generate_command_help

                    return {
                        "name": command.name,
                        "group": group.name,
                        "enabled": group.enabled,
                        "description": command.description,
                        "example": command.example,
                        "args": command_to_json(command).get("args", []),
                        "subcommands": command_to_json(command).get("subcommands", []),
                        "help": command.name + generate_command_help(command),
                    }
        raise UsageError(
            f"Command not found: {target}",
            hint=f"Run 'commands list {args.agent_id}' to see available commands.",
        )
    finally:
        client.close()


def _cmd_run(args, g):
    cmdline = args.cmdline
    if cmdline is None:
        parts = list(args.command or [])
        if not parts:
            raise UsageError("Provide a command line as positional arguments or --cmdline")
        cmdline = " ".join(parts)
    client = _make_client(g)
    try:
        return client.run_command(
            args.agent_id,
            cmdline,
            timeout=args.timeout,
            poll_interval=args.poll_interval,
            wait=not args.no_wait,
            mode=args.mode,
            detect_timeout=args.detect_timeout,
        )
    finally:
        client.close()


# ------------------------------------------------------------------ handlers: tasks

def _cmd_tasks_list(args, g):
    client = _make_client(g)
    try:
        return client.list_tasks(
            agent_id=args.agent_id,
            offset=args.offset,
            limit=args.limit,
            filter=args.filter,
            sort=args.sort,
            order=args.order,
            completed=args.completed,
        )
    finally:
        client.close()


def _cmd_tasks_get(args, g):
    client = _make_client(g)
    try:
        if args.agent_id is None:
            raise UsageError("--agent-id is required for tasks get")
        return client.get_task(args.agent_id, args.task_id)
    finally:
        client.close()


def _cmd_tasks_wait(args, g):
    client = _make_client(g)
    try:
        return client.wait_task(
            args.agent_id, args.task_id, timeout=args.timeout, poll_interval=args.poll_interval
        )
    finally:
        client.close()


def _cmd_tasks_cancel(args, g):
    client = _make_client(g)
    try:
        return client.cancel_tasks(args.agent_id, args.task_ids)
    finally:
        client.close()


def _cmd_tasks_delete(args, g):
    client = _make_client(g)
    try:
        return client.delete_tasks(args.agent_id, args.task_ids)
    finally:
        client.close()


def _cmd_tasks_hook(args, g):
    data = _parse_json_or_data(args.data)
    if not isinstance(data, dict):
        raise UsageError("--data must be a JSON object")
    client = _make_client(g)
    try:
        return client.hook_task(data)
    finally:
        client.close()


def _cmd_tasks_save(args, g):
    client = _make_client(g)
    try:
        return client.save_task(
            args.agent_id, args.command_line, args.message_type, args.message, args.clear_text
        )
    finally:
        client.close()


# ------------------------------------------------------------------ handlers: listeners

def _cmd_listeners_list(args, g):
    client = _make_client(g)
    try:
        items = client.list_listeners()
        return {"items": items, "total": len(items)}
    finally:
        client.close()


def _cmd_listeners_catalog(args, g):
    client = _make_client(g)
    try:
        items = client.listener_catalog()
        return {"items": items, "total": len(items)}
    finally:
        client.close()


def _cmd_listeners_create(args, g):
    config = _read_text_or_file(args.config, args.config_file)
    client = _make_client(g)
    try:
        return client.start_listener(args.name, args.type, config, args.tags)
    finally:
        client.close()


def _cmd_listeners_edit(args, g):
    config = _read_text_or_file(args.config, args.config_file)
    client = _make_client(g)
    try:
        return client.edit_listener(args.name, args.type, config, args.tags)
    finally:
        client.close()


def _cmd_listeners_control(action: str):
    def handler(args, g):
        client = _make_client(g)
        try:
            fn = {
                "stop": client.stop_listener,
                "pause": client.pause_listener,
                "resume": client.resume_listener,
            }[action]
            return fn(args.name, args.type)
        finally:
            client.close()

    return handler


def _cmd_listeners_connector(args, g):
    client = _make_client(g)
    try:
        return client.listener_connector(args.name, args.data)
    finally:
        client.close()


def _cmd_listeners_set_tags(args, g):
    client = _make_client(g)
    try:
        return client.set_listener_tags(args.name, args.tags)
    finally:
        client.close()


# ------------------------------------------------------------------ handlers: groups

def _cmd_groups_list(args, g):
    client = _make_client(g)
    try:
        items = client.list_groups(args.scope)
        return {"items": items, "total": len(items)}
    finally:
        client.close()


def _cmd_groups_create(args, g):
    client = _make_client(g)
    try:
        return client.create_group(args.name, args.scope, args.parent_id)
    finally:
        client.close()


def _cmd_groups_rename(args, g):
    client = _make_client(g)
    try:
        return client.rename_group(args.group_id, args.name)
    finally:
        client.close()


def _cmd_groups_delete(args, g):
    client = _make_client(g)
    try:
        return client.delete_group(args.group_id)
    finally:
        client.close()


def _cmd_groups_members(args, g):
    client = _make_client(g)
    try:
        return client.set_group_members(args.group_id, add=args.add, remove=args.remove)
    finally:
        client.close()


def _cmd_groups_move_member(args, g):
    client = _make_client(g)
    try:
        return client.move_group_member(args.agent_id, args.from_group_id, args.to_group_id)
    finally:
        client.close()


def _cmd_groups_reparent(args, g):
    client = _make_client(g)
    try:
        return client.reparent_group(args.group_id, args.new_parent_id)
    finally:
        client.close()


# ------------------------------------------------------------------ handlers: creds/targets

def _cmd_creds_list(args, g):
    client = _make_client(g)
    try:
        return client.list_creds(
            agent_id=args.agent_id,
            offset=args.offset,
            limit=args.limit,
            filter=args.filter,
            sort=args.sort,
            order=args.order,
        )
    finally:
        client.close()


def _cmd_creds_add(args, g):
    data = _parse_json_or_data(args.data)
    if data is None:
        data = [
            {
                "username": args.username,
                "password": args.password,
                "realm": args.realm,
                "type": args.type,
                "tag": args.tag,
                "storage": args.storage,
                "host": args.host,
            }
        ]
    elif isinstance(data, dict):
        if isinstance(data.get("creds"), list):
            data = data["creds"]
        else:
            data = [data]
    if not isinstance(data, list):
        raise UsageError("Credential data must be a JSON object, list, or {\"creds\": [...]} object")
    client = _make_client(g)
    try:
        return client.add_creds(data)
    finally:
        client.close()


def _cmd_creds_edit(args, g):
    client = _make_client(g)
    try:
        return client.edit_cred(
            args.cred_id,
            username=args.username,
            password=args.password,
            realm=args.realm,
            type=args.type,
            tag=args.tag,
            storage=args.storage,
            host=args.host,
        )
    finally:
        client.close()


def _cmd_creds_remove(args, g):
    client = _make_client(g)
    try:
        return client.remove_creds(args.cred_ids)
    finally:
        client.close()


def _cmd_creds_set_tag(args, g):
    client = _make_client(g)
    try:
        return client.set_cred_tag(args.cred_ids, args.tag)
    finally:
        client.close()


def _cmd_targets_list(args, g):
    client = _make_client(g)
    try:
        return client.list_targets(
            offset=args.offset,
            limit=args.limit,
            filter=args.filter,
            sort=args.sort,
            order=args.order,
        )
    finally:
        client.close()


def _cmd_targets_add(args, g):
    data = _parse_json_or_data(args.data)
    if data is None:
        data = [
            {
                "computer": args.computer,
                "domain": args.domain,
                "address": args.address,
                "os": args.os,
                "os_desk": args.os_desk,
                "tag": args.tag,
                "info": args.info,
                "alive": args.alive,
            }
        ]
    elif isinstance(data, dict):
        if isinstance(data.get("targets"), list):
            data = data["targets"]
        else:
            data = [data]
    if not isinstance(data, list):
        raise UsageError("Target data must be a JSON object, list, or {\"targets\": [...]} object")
    client = _make_client(g)
    try:
        return client.add_targets(data)
    finally:
        client.close()


def _cmd_targets_edit(args, g):
    client = _make_client(g)
    try:
        return client.edit_target(
            args.target_id,
            computer=args.computer,
            domain=args.domain,
            address=args.address,
            os=args.os,
            os_desk=args.os_desk,
            tag=args.tag,
            info=args.info,
            alive=args.alive,
        )
    finally:
        client.close()


def _cmd_targets_remove(args, g):
    client = _make_client(g)
    try:
        return client.remove_targets(args.target_ids)
    finally:
        client.close()


def _cmd_targets_set_tag(args, g):
    client = _make_client(g)
    try:
        return client.set_target_tag(args.target_ids, args.tag)
    finally:
        client.close()


# ------------------------------------------------------------------ handlers: payloads

def _cmd_payloads_list(args, g):
    client = _make_client(g)
    try:
        return client.list_payloads(
            show_hidden=args.show_hidden,
            offset=args.offset,
            limit=args.limit,
            filter=args.filter,
            sort=args.sort,
            order=args.order,
        )
    finally:
        client.close()


def _cmd_payloads_sync(args, g):
    client = _make_client(g)
    try:
        return client.payload_sync()
    finally:
        client.close()


def _cmd_payloads_get(args, g):
    client = _make_client(g)
    try:
        return client.get_payload(args.payload_id)
    finally:
        client.close()


def _cmd_payloads_download(args, g):
    client = _make_client(g)
    try:
        result = client.download_payload(args.payload_id)
    finally:
        client.close()
    if args.output == "-":
        sys.stdout.buffer.write(result["content"])
        sys.stdout.buffer.flush()
        return NO_OUTPUT
    return _write_output_file(result, args.output)


def _cmd_payloads_hide(args, g):
    client = _make_client(g)
    try:
        return client.hide_payloads(args.payload_ids, not args.visible)
    finally:
        client.close()


def _cmd_payloads_set_color(args, g):
    if not args.reset and (not args.background or not args.foreground):
        raise UsageError("Pass --background and --foreground, or use --reset")
    client = _make_client(g)
    try:
        return client.set_payload_color(
            args.payload_ids, args.background, args.foreground, reset=args.reset
        )
    finally:
        client.close()


def _cmd_payloads_set_tag(args, g):
    client = _make_client(g)
    try:
        return client.set_payload_tag(args.payload_ids, args.tag)
    finally:
        client.close()


def _cmd_payloads_update(args, g):
    client = _make_client(g)
    try:
        return client.update_payload(
            args.payload_id,
            name=args.name or "",
            notes=args.notes or "",
            artifact=args.artifact or "",
            arch=args.arch or "",
            hidden=bool(args.hidden),
        )
    finally:
        client.close()


def _cmd_payloads_remove(args, g):
    client = _make_client(g)
    try:
        return client.remove_payloads(args.payload_ids, hard=bool(args.hard))
    finally:
        client.close()


def _cmd_payloads_import(args, g):
    try:
        content = Path(args.file).expanduser().read_bytes()
    except OSError as exc:
        raise UsageError(f"Cannot read payload file {args.file}: {exc}")
    client = _make_client(g)
    try:
        return client.import_payload(
            name=args.name,
            agent_type=args.agent_type or "imported",
            artifact=args.artifact or "",
            arch=args.arch or "",
            listeners=_flatten(args.listener),
            content=content,
            config=args.config or "",
        )
    finally:
        client.close()


# ------------------------------------------------------------------ handlers: downloads/uploads/screens

def _cmd_downloads_list(args, g):
    client = _make_client(g)
    try:
        return client.list_downloads(
            agent_id=args.agent_id,
            offset=args.offset,
            limit=args.limit,
            filter=args.filter,
            sort=args.sort,
            order=args.order,
        )
    finally:
        client.close()


def _cmd_downloads_get(args, g):
    client = _make_client(g)
    try:
        result = client.download_file(args.file_id, dest=None)
    finally:
        client.close()
    if args.output == "-":
        sys.stdout.buffer.write(result["content"])
        sys.stdout.buffer.flush()
        return NO_OUTPUT
    return _write_output_file(result, args.output)


def _cmd_downloads_delete(args, g):
    client = _make_client(g)
    try:
        return client.delete_downloads(args.file_ids)
    finally:
        client.close()


def _cmd_downloads_set_tag(args, g):
    client = _make_client(g)
    try:
        return client.set_download_tag(args.file_ids, args.tag)
    finally:
        client.close()


def _cmd_uploads_list(args, g):
    client = _make_client(g)
    try:
        return client.list_uploads(
            agent_id=args.agent_id,
            offset=args.offset,
            limit=args.limit,
            filter=args.filter,
            sort=args.sort,
            order=args.order,
        )
    finally:
        client.close()


def _cmd_uploads_delete(args, g):
    client = _make_client(g)
    try:
        return client.delete_uploads(args.file_ids)
    finally:
        client.close()


def _cmd_screens_list(args, g):
    client = _make_client(g)
    try:
        return client.list_screenshots(
            offset=args.offset, limit=args.limit, filter=args.filter, sort=args.sort, order=args.order
        )
    finally:
        client.close()


def _cmd_screens_get(args, g):
    client = _make_client(g)
    try:
        content = client.get_screenshot_image(args.screen_id)
    finally:
        client.close()
    if args.output == "-":
        sys.stdout.buffer.write(content)
        sys.stdout.buffer.flush()
        return NO_OUTPUT
    filename = f"screenshot_{args.screen_id}.png"
    return _write_output_file(
        {"filename": filename, "content": content},
        args.output,
    )


def _cmd_screens_set_note(args, g):
    client = _make_client(g)
    try:
        return client.set_screenshot_note(args.screen_ids, args.note)
    finally:
        client.close()


def _cmd_screens_remove(args, g):
    client = _make_client(g)
    try:
        return client.remove_screenshots(args.screen_ids)
    finally:
        client.close()


# ------------------------------------------------------------------ handlers: chat/logs

def _cmd_chat_history(args, g):
    client = _make_client(g)
    try:
        return client.chat_history(before_id=args.before_id, limit=args.limit)
    finally:
        client.close()


def _cmd_chat_search(args, g):
    client = _make_client(g)
    try:
        return client.chat_search(args.query, before_id=args.before_id, limit=args.limit)
    finally:
        client.close()


def _cmd_chat_send(args, g):
    client = _make_client(g)
    try:
        return client.chat_send(
            args.message, reply_to_id=args.reply_to_id, reply_to_name=args.reply_to_name or ""
        )
    finally:
        client.close()


def _cmd_chat_edit(args, g):
    client = _make_client(g)
    try:
        return client.chat_edit(args.message_id, args.message)
    finally:
        client.close()


def _cmd_chat_delete(args, g):
    client = _make_client(g)
    try:
        return client.chat_delete(args.message_id)
    finally:
        client.close()


def _cmd_chat_react(args, g):
    client = _make_client(g)
    try:
        return client.chat_react(args.message_id, args.emoji)
    finally:
        client.close()


def _cmd_chat_todo_get(args, g):
    client = _make_client(g)
    try:
        return client.chat_todo_get()
    finally:
        client.close()


def _cmd_chat_todo_update(args, g):
    client = _make_client(g)
    try:
        return client.chat_todo_update(args.content)
    finally:
        client.close()


def _cmd_chat_clear(args, g):
    client = _make_client(g)
    try:
        return client.chat_clear()
    finally:
        client.close()


def _cmd_logs_list(args, g):
    client = _make_client(g)
    try:
        return client.list_logs(
            offset=args.offset,
            limit=args.limit,
            before_id=args.before_id,
            source=args.source,
            category=args.category,
            contains=args.contains,
        )
    finally:
        client.close()


# ------------------------------------------------------------------ handlers: tunnels

def _cmd_tunnels_list(args, g):
    client = _make_client(g)
    try:
        items = client.list_tunnels()
        return {"items": items, "total": len(items)}
    finally:
        client.close()


def _cmd_tunnels_start_socks5(args, g):
    client = _make_client(g)
    try:
        return client.start_socks5(
            args.agent_id,
            l_host=args.l_host,
            l_port=args.l_port,
            listen=bool(args.listen),
            desc=args.desc or "",
            use_auth=bool(args.use_auth),
            username=args.username or "",
            password=args.password or "",
        )
    finally:
        client.close()


def _cmd_tunnels_start_socks4(args, g):
    client = _make_client(g)
    try:
        return client.start_socks4(
            args.agent_id,
            l_host=args.l_host,
            l_port=args.l_port,
            listen=bool(args.listen),
            desc=args.desc or "",
        )
    finally:
        client.close()


def _cmd_tunnels_start_lpf(args, g):
    client = _make_client(g)
    try:
        return client.start_lportfwd(
            args.agent_id,
            l_host=args.l_host,
            l_port=args.l_port,
            t_host=args.t_host,
            t_port=args.t_port,
            listen=bool(args.listen),
            desc=args.desc or "",
        )
    finally:
        client.close()


def _cmd_tunnels_start_rpf(args, g):
    client = _make_client(g)
    try:
        return client.start_rportfwd(
            args.agent_id,
            port=args.port,
            t_host=args.t_host,
            t_port=args.t_port,
            listen=bool(args.listen),
            desc=args.desc or "",
        )
    finally:
        client.close()


def _cmd_tunnel_control(action: str):
    def handler(args, g):
        client = _make_client(g)
        try:
            fn = {
                "stop": client.stop_tunnel,
                "pause": client.pause_tunnel,
                "resume": client.resume_tunnel,
            }[action]
            return fn(args.tunnel_id)
        finally:
            client.close()

    return handler


def _cmd_tunnels_set_info(args, g):
    client = _make_client(g)
    try:
        return client.set_tunnel_info(args.tunnel_id, args.info)
    finally:
        client.close()


def _cmd_tunnels_channel_nack(args, g):
    client = _make_client(g)
    try:
        return client.tunnel_channel_nack(args.tunnel_id, args.channel_id)
    finally:
        client.close()


# ------------------------------------------------------------------ handlers: services/plugins

def _cmd_services_list(args, g):
    client = _make_client(g)
    try:
        return client.list_services()
    finally:
        client.close()


def _cmd_services_catalog(args, g):
    client = _make_client(g)
    try:
        return client.service_catalog(args.name)
    finally:
        client.close()


def _cmd_services_call(args, g):
    client = _make_client(g)
    try:
        return client.call_service(args.service, args.command, args.args or "")
    finally:
        client.close()


def _cmd_services_call_wait(args, g):
    client = _make_client(g)
    try:
        return client.call_service_wait(
            args.service, args.command, args.args or "", timeout_ms=args.timeout_ms
        )
    finally:
        client.close()


def _cmd_services_agent_call(args, g):
    client = _make_client(g)
    try:
        return client.call_plugin_agent(args.agent_id, args.command, args.args or "")
    finally:
        client.close()


def _cmd_services_listener_call(args, g):
    client = _make_client(g)
    try:
        return client.call_plugin_listener(args.listener, args.command, args.args or "")
    finally:
        client.close()


# ------------------------------------------------------------------ handlers: events

def _cmd_events_types(args, g):
    client = _make_client(g)
    try:
        return client.list_event_types()
    finally:
        client.close()


def _cmd_events_handlers_list(args, g):
    client = _make_client(g)
    try:
        return client.list_event_handlers(
            offset=args.offset,
            limit=args.limit,
            q=args.query,
            event=args.event,
            source=args.source,
            group=args.group,
            enabled=args.enabled,
        )
    finally:
        client.close()


def _cmd_events_handlers_get(args, g):
    client = _make_client(g)
    try:
        return client.get_event_handler(args.handler_id)
    finally:
        client.close()


def _cmd_events_handlers_register(args, g):
    data = _parse_json_or_data(args.data)
    if not isinstance(data, dict):
        raise UsageError("--data must be a JSON object")
    client = _make_client(g)
    try:
        return client.register_event_handler(data)
    finally:
        client.close()


def _cmd_events_handler_control(action: str):
    def handler(args, g):
        client = _make_client(g)
        try:
            fn = {
                "enable": client.enable_event_handler,
                "disable": client.disable_event_handler,
                "remove": client.remove_event_handler,
            }[action]
            return fn(args.handler_id)
        finally:
            client.close()

    return handler


def _cmd_events_mute(args, g):
    client = _make_client(g)
    try:
        return client.mute_event(args.event)
    finally:
        client.close()


def _cmd_events_unmute(args, g):
    client = _make_client(g)
    try:
        return client.unmute_event(args.event)
    finally:
        client.close()


def _cmd_events_mutes(args, g):
    client = _make_client(g)
    try:
        return client.event_mutes()
    finally:
        client.close()


def _cmd_events_emit(args, g):
    client = _make_client(g)
    try:
        return client.emit_event(args.event, args.text, args.source)
    finally:
        client.close()


def _cmd_events_watch(args, g):
    client = _make_client(g)
    try:
        console_team_mode = g.get("console_team_mode")
        subscriptions = None
        if g.get("subscriptions"):
            subscriptions = [part.strip() for part in str(g["subscriptions"]).split(",") if part.strip()]
        with client.connect_ws(
            subscriptions=subscriptions,
            console_team_mode=console_team_mode,
        ) as ws:
            ws.wait_sync_finish(timeout=args.sync_timeout)
            for event in ws.stream(
                timeout=args.duration,
                count=args.count,
                category=args.category,
                packet_type=args.packet_type,
                agent_id=args.agent_id,
            ):
                emit_event(event.packet, fmt=g.get("format"), compact=True)
        return NO_OUTPUT
    finally:
        client.close()


# ------------------------------------------------------------------ command registration

def _page_args(*, agent: bool = False) -> list[ArgSpec]:
    args = [
        ArgSpec("offset", ("--offset",), kind="int", default=0, help="Result offset."),
        ArgSpec("limit", ("--limit",), kind="int", default=100, help="Page size (server caps at 1000)."),
        ArgSpec("filter", ("--filter", "-q"), help="Server filter expression."),
        ArgSpec("sort", ("--sort",), help="Sort column."),
        ArgSpec("order", ("--order",), kind="choice", choices=("asc", "desc"), help="Sort order."),
    ]
    if agent:
        args.insert(0, ArgSpec("agent_id", ("--agent-id",), kind="int", default=0, help="Filter by agent ID."))
    return args


def _register_commands() -> None:
    register("schema", "Emit machine-readable CLI schema.", _cmd_schema)
    register(
        "api",
        "Call an arbitrary server HTTP endpoint.",
        _cmd_api,
        [
            ArgSpec("method", kind="choice", choices=("GET", "POST", "PUT", "DELETE", "PATCH"), help="HTTP method."),
            ArgSpec("path", help="Endpoint path relative to the connector base, e.g. /agent/list."),
            ArgSpec("data", ("--data",), kind="str", help="JSON request body (inline, @file, or file path)."),
            ArgSpec("param", ("--param",), action="append", help="Query parameter key=value (repeatable)."),
            ArgSpec("raw", ("--raw",), kind="bool", action="store_true", help="Return raw response bytes."),
        ],
        effects="non_idempotent",
        description="Escape hatch for every existing server endpoint; method GET is read-only.",
    )
    register("auth check", "Validate credentials and connection.", _cmd_auth_check)

    # agents
    register("agents list", "List agents.", _cmd_agents_list)
    register("agents catalog", "List registered agent types usable for generation.", _cmd_agents_catalog)
    register("agents get", "Get one agent by ID.", _cmd_agents_get, [ArgSpec("agent_id", kind="int", help="Agent ID.")])
    register(
        "agents remove",
        "Remove one or more agents.",
        _cmd_agents_remove,
        [ArgSpec("agent_ids", kind="int", nargs="+", help="Agent IDs.")],
        effects="non_idempotent",
    )
    register(
        "agents set-tag",
        "Set tags on agents.",
        _cmd_agents_set_tag,
        [ArgSpec("agent_ids", kind="int", nargs="+"), ArgSpec("tag", ("--tag",), required=True)],
        effects="idempotent",
    )
    register(
        "agents set-mark",
        "Set mark on agents.",
        _cmd_agents_set_mark,
        [ArgSpec("agent_ids", kind="int", nargs="+"), ArgSpec("mark", ("--mark",), required=True)],
        effects="idempotent",
    )
    register(
        "agents set-color",
        "Set agent colors.",
        _cmd_agents_set_color,
        [
            ArgSpec("agent_ids", kind="int", nargs="+"),
            ArgSpec("background", ("--background",), default=""),
            ArgSpec("foreground", ("--foreground",), default=""),
            ArgSpec("reset", ("--reset",), kind="bool", action="store_true"),
        ],
        effects="idempotent",
    )
    register(
        "agents update",
        "Update agent fields with a JSON object.",
        _cmd_agents_update,
        [ArgSpec("agent_id", kind="int"), ArgSpec("data", ("--data",), required=True, help="JSON object of fields to update.")],
        effects="idempotent",
    )
    register(
        "agents command-groups list",
        "List command groups for an agent.",
        _cmd_agents_command_groups_list,
        [ArgSpec("agent_id", kind="int")],
    )
    register(
        "agents command-groups set",
        "Enable or disable a command group for an agent.",
        _cmd_agents_command_groups_set,
        [
            ArgSpec("agent_id", kind="int"),
            ArgSpec("group", ("--group",), required=True),
            ArgSpec("enabled", ("--enabled",), kind="bool", action="store_true"),
            ArgSpec("disabled", ("--disabled",), kind="bool", action="store_true"),
        ],
        effects="idempotent",
    )
    register(
        "agents console list",
        "List console history for an agent.",
        _cmd_agents_console_list,
        [
            ArgSpec("agent_id", kind="int"),
            ArgSpec("after_id", ("--after-id",), kind="int", default=0),
            ArgSpec("around_id", ("--around-id",), kind="int", default=0),
            ArgSpec("limit", ("--limit",), kind="int", default=200),
        ],
    )
    register(
        "agents console search",
        "Search console history for an agent.",
        _cmd_agents_console_search,
        [
            ArgSpec("agent_id", kind="int"),
            ArgSpec("query", ("--query", "-q"), required=True),
            ArgSpec("limit", ("--limit",), kind="int", default=50),
            ArgSpec("offset", ("--offset",), kind="int", default=0),
        ],
    )
    register(
        "agents generate",
        "Build an agent payload, using live logs with HTTP fallback.",
        _cmd_agents_generate,
        [
            ArgSpec("agent", ("--agent",), required=True, help="Agent type name (see 'agents catalog')."),
            ArgSpec("listener", ("--listener",), action="append", required=True, help="Listener name; repeatable."),
            ArgSpec("config", ("--config",), help="Agent config JSON string, @file, or file path."),
            ArgSpec("config_file", ("--config-file",), help="Read agent config JSON from this file."),
            ArgSpec("no_store", ("--no-store",), kind="bool", action="store_true", help="Do not save to payload store."),
            ArgSpec("description", ("--description",), help="Payload store description."),
            ArgSpec("output", ("--output",), help="Output file/directory, or '-' for raw bytes on stdout."),
            ArgSpec("timeout", ("--timeout",), kind="float", default=180.0),
            ArgSpec("live", ("--live",), kind="bool", action="store_true", help="Use the live build channel (opens a short WS client if needed)."),
        ],
        effects="non_idempotent",
    )

    # command definitions
    register(
        "commands list",
        "List command definitions available to an agent.",
        _cmd_commands_list,
        [ArgSpec("agent_id", kind="int"), ArgSpec("refresh", ("--refresh",), kind="bool", action="store_true")],
    )
    register(
        "commands show",
        "Show help for one command available to an agent.",
        _cmd_commands_show,
        [
            ArgSpec("agent_id", kind="int"),
            ArgSpec("name", help="Command name."),
            ArgSpec("refresh", ("--refresh",), kind="bool", action="store_true"),
        ],
    )

    # run
    register(
        "run",
        "Execute an agent command and wait for its output.",
        _cmd_run,
        [
            ArgSpec("agent_id", kind="int", help="Target agent ID."),
            ArgSpec("cmdline", ("--cmdline",), help="Exact command line; overrides positional args."),
            ArgSpec("mode", ("--mode",), kind="choice", choices=("auto", "raw", "structured"), default="auto",
                    help="auto uses raw server parsing and falls back to structured for local files."),
            ArgSpec("no_wait", ("--no-wait",), kind="bool", action="store_true",
                    help="Return as soon as the task is created."),
            ArgSpec("timeout", ("--timeout",), kind="float", default=60.0, help="Task wait timeout in seconds."),
            ArgSpec("poll_interval", ("--poll-interval",), kind="float", default=0.25,
                    help="Task polling interval in seconds."),
            ArgSpec("detect_timeout", ("--detect-timeout",), kind="float", default=2.0,
                    help="Seconds to wait for a newly created task/local output to appear."),
            ArgSpec("command", nargs="*", help="Command line tokens (use --cmdline for complex quoting)."),
        ],
        effects="non_idempotent",
    )

    # tasks
    register(
        "tasks list",
        "List tasks.",
        _cmd_tasks_list,
        [
            ArgSpec("agent_id", ("--agent-id",), kind="int", default=0),
            *_page_args(),
            ArgSpec("completed", ("--completed",), kind="choice", choices=("true", "false"), help="Filter by completion."),
        ],
    )
    register(
        "tasks get",
        "Get one task.",
        _cmd_tasks_get,
        [
            ArgSpec("task_id", kind="int"),
            ArgSpec("agent_id", ("--agent-id",), kind="int"),
        ],
    )
    register(
        "tasks wait",
        "Wait for a task to complete.",
        _cmd_tasks_wait,
        [
            ArgSpec("agent_id", kind="int"),
            ArgSpec("task_id", kind="int"),
            ArgSpec("timeout", ("--timeout",), kind="float", default=60.0),
            ArgSpec("poll_interval", ("--poll-interval",), kind="float", default=0.25),
        ],
    )
    register(
        "tasks cancel",
        "Cancel tasks.",
        _cmd_tasks_cancel,
        [ArgSpec("agent_id", kind="int"), ArgSpec("task_ids", kind="int", nargs="+")],
        effects="non_idempotent",
    )
    register(
        "tasks delete",
        "Delete completed tasks.",
        _cmd_tasks_delete,
        [ArgSpec("agent_id", kind="int"), ArgSpec("task_ids", kind="int", nargs="+")],
        effects="non_idempotent",
    )
    register(
        "tasks hook",
        "Submit a task hook result payload.",
        _cmd_tasks_hook,
        [ArgSpec("data", ("--data",), required=True, help="JSON hook payload.")],
        effects="non_idempotent",
    )
    register(
        "tasks save",
        "Save a synthetic completed task.",
        _cmd_tasks_save,
        [
            ArgSpec("agent_id", ("--agent-id",), kind="int", required=True),
            ArgSpec("command_line", ("--command-line",), required=True),
            ArgSpec("message_type", ("--message-type",), kind="int", default=5),
            ArgSpec("message", ("--message",), default=""),
            ArgSpec("clear_text", ("--clear-text",), default=""),
        ],
        effects="non_idempotent",
    )

    # listeners
    register("listeners list", "List listeners.", _cmd_listeners_list)
    register("listeners catalog", "List listener catalog entries.", _cmd_listeners_catalog)
    _listener_cfg = [
        ArgSpec("name", ("--name",), required=True),
        ArgSpec("type", ("--type",), required=True, help="Listener registration name."),
        ArgSpec("config", ("--config",), help="Listener config JSON string, @file, or path."),
        ArgSpec("config_file", ("--config-file",)),
        ArgSpec("tags", ("--tags",), default=""),
    ]
    register("listeners create", "Start a listener.", _cmd_listeners_create, _listener_cfg, effects="non_idempotent")
    register("listeners edit", "Edit a listener.", _cmd_listeners_edit, _listener_cfg, effects="idempotent")
    for action in ("stop", "pause", "resume"):
        register(
            f"listeners {action}",
            f"{action.title()} a listener.",
            _cmd_listeners_control(action),
            [ArgSpec("name", ("--name",), required=True), ArgSpec("type", ("--type",), required=True)],
            effects="idempotent",
        )
    register(
        "listeners connector",
        "Pass data to a listener connector.",
        _cmd_listeners_connector,
        [ArgSpec("name", ("--name",), required=True), ArgSpec("data", ("--data",), required=True)],
        effects="non_idempotent",
    )
    register(
        "listeners set-tags",
        "Set listener tags.",
        _cmd_listeners_set_tags,
        [ArgSpec("name", ("--name",), required=True), ArgSpec("tags", ("--tags",), required=True)],
        effects="idempotent",
    )

    # groups
    register("groups list", "List groups.", _cmd_groups_list, [ArgSpec("scope", ("--scope",))])
    register(
        "groups create",
        "Create a group.",
        _cmd_groups_create,
        [
            ArgSpec("name", ("--name",), required=True),
            ArgSpec("scope", ("--scope",), required=True),
            ArgSpec("parent_id", ("--parent-id",), kind="int", default=0),
        ],
        effects="non_idempotent",
    )
    register(
        "groups rename",
        "Rename a group.",
        _cmd_groups_rename,
        [ArgSpec("group_id", ("--group-id",), kind="int", required=True), ArgSpec("name", ("--name",), required=True)],
        effects="idempotent",
    )
    register(
        "groups delete",
        "Delete a group.",
        _cmd_groups_delete,
        [ArgSpec("group_id", ("--group-id",), kind="int", required=True)],
        effects="non_idempotent",
    )
    register(
        "groups members",
        "Add or remove group members.",
        _cmd_groups_members,
        [
            ArgSpec("group_id", ("--group-id",), kind="int", required=True),
            ArgSpec("add", ("--add",), kind="int", nargs="+", default=[]),
            ArgSpec("remove", ("--remove",), kind="int", nargs="+", default=[]),
        ],
        effects="idempotent",
    )
    register(
        "groups move-member",
        "Move an agent between groups.",
        _cmd_groups_move_member,
        [
            ArgSpec("agent_id", ("--agent-id",), kind="int", required=True),
            ArgSpec("from_group_id", ("--from-group-id",), kind="int", required=True),
            ArgSpec("to_group_id", ("--to-group-id",), kind="int", required=True),
        ],
        effects="idempotent",
    )
    register(
        "groups reparent",
        "Reparent a group.",
        _cmd_groups_reparent,
        [
            ArgSpec("group_id", ("--group-id",), kind="int", required=True),
            ArgSpec("new_parent_id", ("--new-parent-id",), kind="int", required=True),
        ],
        effects="idempotent",
    )

    # creds
    register("creds list", "List credentials.", _cmd_creds_list, _page_args(agent=True))
    register(
        "creds add",
        "Add one or more credentials.",
        _cmd_creds_add,
        [
            ArgSpec("data", ("--data",), help="JSON object/list or @file."),
            ArgSpec("username", ("--username",), default=""),
            ArgSpec("password", ("--password",), default=""),
            ArgSpec("realm", ("--realm",), default=""),
            ArgSpec("type", ("--type",), default=""),
            ArgSpec("tag", ("--tag",), default=""),
            ArgSpec("storage", ("--storage",), default=""),
            ArgSpec("host", ("--host",), default=""),
        ],
        effects="non_idempotent",
    )
    register(
        "creds edit",
        "Edit a credential.",
        _cmd_creds_edit,
        [
            ArgSpec("cred_id", ("--cred-id",), kind="int", required=True),
            ArgSpec("username", ("--username",), default=""),
            ArgSpec("password", ("--password",), default=""),
            ArgSpec("realm", ("--realm",), default=""),
            ArgSpec("type", ("--type",), default=""),
            ArgSpec("tag", ("--tag",), default=""),
            ArgSpec("storage", ("--storage",), default=""),
            ArgSpec("host", ("--host",), default=""),
        ],
        effects="idempotent",
    )
    register(
        "creds remove",
        "Remove credentials.",
        _cmd_creds_remove,
        [ArgSpec("cred_ids", kind="int", nargs="+")],
        effects="non_idempotent",
    )
    register(
        "creds set-tag",
        "Set credential tags.",
        _cmd_creds_set_tag,
        [ArgSpec("cred_ids", kind="int", nargs="+"), ArgSpec("tag", ("--tag",), required=True)],
        effects="idempotent",
    )

    # targets
    register("targets list", "List targets.", _cmd_targets_list, _page_args())
    register(
        "targets add",
        "Add one or more targets.",
        _cmd_targets_add,
        [
            ArgSpec("data", ("--data",), help="JSON object/list or @file."),
            ArgSpec("computer", ("--computer",), default=""),
            ArgSpec("domain", ("--domain",), default=""),
            ArgSpec("address", ("--address",), default=""),
            ArgSpec("os", ("--os",), kind="int", default=0),
            ArgSpec("os_desk", ("--os-desk",), default=""),
            ArgSpec("tag", ("--tag",), default=""),
            ArgSpec("info", ("--info",), default=""),
            ArgSpec("alive", ("--alive",), kind="bool", action="store_true"),
        ],
        effects="non_idempotent",
    )
    register(
        "targets edit",
        "Edit a target.",
        _cmd_targets_edit,
        [
            ArgSpec("target_id", ("--target-id",), kind="int", required=True),
            ArgSpec("computer", ("--computer",), default=""),
            ArgSpec("domain", ("--domain",), default=""),
            ArgSpec("address", ("--address",), default=""),
            ArgSpec("os", ("--os",), kind="int", default=0),
            ArgSpec("os_desk", ("--os-desk",), default=""),
            ArgSpec("tag", ("--tag",), default=""),
            ArgSpec("info", ("--info",), default=""),
            ArgSpec("alive", ("--alive",), kind="bool", action="store_true"),
        ],
        effects="idempotent",
    )
    register(
        "targets remove",
        "Remove targets.",
        _cmd_targets_remove,
        [ArgSpec("target_ids", kind="int", nargs="+")],
        effects="non_idempotent",
    )
    register(
        "targets set-tag",
        "Set target tags.",
        _cmd_targets_set_tag,
        [ArgSpec("target_ids", kind="int", nargs="+"), ArgSpec("tag", ("--tag",), required=True)],
        effects="idempotent",
    )

    # payloads
    register(
        "payloads list",
        "List payloads.",
        _cmd_payloads_list,
        [
            ArgSpec("show_hidden", ("--show-hidden",), kind="bool", action="store_true"),
            *_page_args(),
        ],
    )
    register("payloads sync", "Sync payloads.", _cmd_payloads_sync)
    register("payloads get", "Get payload metadata.", _cmd_payloads_get, [ArgSpec("payload_id", kind="int")])
    register(
        "payloads download",
        "Download a payload file.",
        _cmd_payloads_download,
        [ArgSpec("payload_id", kind="int"), ArgSpec("output", ("--output",), help="Destination path or '-' for stdout.")],
    )
    register(
        "payloads hide",
        "Hide payloads.",
        _cmd_payloads_hide,
        [ArgSpec("payload_ids", kind="int", nargs="+"), ArgSpec("visible", ("--visible",), kind="bool", action="store_true")],
        effects="idempotent",
    )
    register(
        "payloads set-color",
        "Set payload colors.",
        _cmd_payloads_set_color,
        [
            ArgSpec("payload_ids", kind="int", nargs="+"),
            ArgSpec("background", ("--background",), default=""),
            ArgSpec("foreground", ("--foreground",), default=""),
            ArgSpec("reset", ("--reset",), kind="bool", action="store_true"),
        ],
        effects="idempotent",
    )
    register(
        "payloads set-tag",
        "Set payload tags.",
        _cmd_payloads_set_tag,
        [ArgSpec("payload_ids", kind="int", nargs="+"), ArgSpec("tag", ("--tag",), required=True)],
        effects="idempotent",
    )
    register(
        "payloads update",
        "Update payload metadata.",
        _cmd_payloads_update,
        [
            ArgSpec("payload_id", kind="int"),
            ArgSpec("name", ("--name",)),
            ArgSpec("notes", ("--notes",)),
            ArgSpec("artifact", ("--artifact",)),
            ArgSpec("arch", ("--arch",)),
            ArgSpec("hidden", ("--hidden",), kind="bool", action="store_true"),
        ],
        effects="idempotent",
    )
    register(
        "payloads remove",
        "Remove payloads.",
        _cmd_payloads_remove,
        [ArgSpec("payload_ids", kind="int", nargs="+"), ArgSpec("hard", ("--hard",), kind="bool", action="store_true")],
        effects="non_idempotent",
    )
    register(
        "payloads import",
        "Import an existing payload file.",
        _cmd_payloads_import,
        [
            ArgSpec("file", ("--file",), required=True),
            ArgSpec("name", ("--name",), required=True),
            ArgSpec("agent_type", ("--agent-type",), default="imported"),
            ArgSpec("artifact", ("--artifact",), default=""),
            ArgSpec("arch", ("--arch",), default=""),
            ArgSpec("listener", ("--listener",), action="append", default=[]),
            ArgSpec("config", ("--config",), default=""),
        ],
        effects="non_idempotent",
    )

    # downloads / uploads
    register("downloads list", "List downloads.", _cmd_downloads_list, _page_args(agent=True))
    register(
        "downloads get",
        "Download a completed file.",
        _cmd_downloads_get,
        [ArgSpec("file_id", kind="int"), ArgSpec("output", ("--output",), help="Destination path or '-' for stdout.")],
    )
    register(
        "downloads delete",
        "Delete downloads.",
        _cmd_downloads_delete,
        [ArgSpec("file_ids", kind="int", nargs="+")],
        effects="non_idempotent",
    )
    register(
        "downloads set-tag",
        "Set download tags.",
        _cmd_downloads_set_tag,
        [ArgSpec("file_ids", kind="int", nargs="+"), ArgSpec("tag", ("--tag",), required=True)],
        effects="idempotent",
    )
    register("uploads list", "List uploads.", _cmd_uploads_list, _page_args(agent=True))
    register(
        "uploads delete",
        "Delete uploads.",
        _cmd_uploads_delete,
        [ArgSpec("file_ids", kind="int", nargs="+")],
        effects="non_idempotent",
    )

    # screenshots
    register("screenshots list", "List screenshots.", _cmd_screens_list, _page_args())
    register(
        "screenshots get",
        "Download a screenshot image.",
        _cmd_screens_get,
        [ArgSpec("screen_id", kind="int"), ArgSpec("output", ("--output",), help="Destination path or '-' for stdout.")],
    )
    register(
        "screenshots set-note",
        "Set screenshot notes.",
        _cmd_screens_set_note,
        [ArgSpec("screen_ids", kind="int", nargs="+"), ArgSpec("note", ("--note",), required=True)],
        effects="idempotent",
    )
    register(
        "screenshots remove",
        "Remove screenshots.",
        _cmd_screens_remove,
        [ArgSpec("screen_ids", kind="int", nargs="+")],
        effects="non_idempotent",
    )

    # chat
    register(
        "chat history",
        "Get chat history.",
        _cmd_chat_history,
        [ArgSpec("before_id", ("--before-id",), kind="int", default=0), ArgSpec("limit", ("--limit",), kind="int", default=50)],
    )
    register(
        "chat search",
        "Search chat messages.",
        _cmd_chat_search,
        [
            ArgSpec("query", ("--query", "-q"), required=True),
            ArgSpec("before_id", ("--before-id",), kind="int", default=0),
            ArgSpec("limit", ("--limit",), kind="int", default=50),
        ],
    )
    register(
        "chat send",
        "Send a chat message.",
        _cmd_chat_send,
        [
            ArgSpec("message"),
            ArgSpec("reply_to_id", ("--reply-to-id",), kind="int", default=0),
            ArgSpec("reply_to_name", ("--reply-to-name",)),
        ],
        effects="non_idempotent",
    )
    register(
        "chat edit",
        "Edit a chat message.",
        _cmd_chat_edit,
        [ArgSpec("message_id", kind="int"), ArgSpec("message")],
        effects="idempotent",
    )
    register("chat delete", "Delete a chat message.", _cmd_chat_delete, [ArgSpec("message_id", kind="int")], effects="non_idempotent")
    register(
        "chat react",
        "Toggle a reaction on a chat message.",
        _cmd_chat_react,
        [ArgSpec("message_id", kind="int"), ArgSpec("emoji", ("--emoji",), required=True)],
        effects="idempotent",
    )
    register("chat todo-get", "Get the shared chat todo.", _cmd_chat_todo_get)
    register(
        "chat todo-update",
        "Update the shared chat todo.",
        _cmd_chat_todo_update,
        [ArgSpec("content")],
        effects="idempotent",
    )
    register("chat clear", "Clear chat history.", _cmd_chat_clear, effects="non_idempotent")

    # logs
    register(
        "logs list",
        "List server logs.",
        _cmd_logs_list,
        [
            ArgSpec("offset", ("--offset",), kind="int", default=0),
            ArgSpec("limit", ("--limit",), kind="int", default=200),
            ArgSpec("before_id", ("--before-id",), kind="int", default=0),
            ArgSpec("source", ("--source",)),
            ArgSpec("category", ("--category",)),
            ArgSpec("contains", ("--contains", "-q")),
        ],
    )

    # tunnels (HTTP management)
    register("tunnels list", "List tunnels.", _cmd_tunnels_list)
    register(
        "tunnels start-socks5",
        "Start a SOCKS5 tunnel entry.",
        _cmd_tunnels_start_socks5,
        [
            ArgSpec("agent_id", kind="int"),
            ArgSpec("l_host", ("--l-host",), required=True),
            ArgSpec("l_port", ("--l-port",), kind="int", required=True),
            ArgSpec("listen", ("--listen",), kind="bool", action="store_true"),
            ArgSpec("desc", ("--desc",)),
            ArgSpec("use_auth", ("--use-auth",), kind="bool", action="store_true"),
            ArgSpec("username", ("--auth-user",)),
            ArgSpec("password", ("--auth-pass",)),
        ],
        effects="non_idempotent",
        description="Creates the server-side tunnel; local SOCKS relay is not maintained by this one-shot CLI.",
    )
    register(
        "tunnels start-socks4",
        "Start a SOCKS4 tunnel entry.",
        _cmd_tunnels_start_socks4,
        [
            ArgSpec("agent_id", kind="int"),
            ArgSpec("l_host", ("--l-host",), required=True),
            ArgSpec("l_port", ("--l-port",), kind="int", required=True),
            ArgSpec("listen", ("--listen",), kind="bool", action="store_true"),
            ArgSpec("desc", ("--desc",)),
        ],
        effects="non_idempotent",
    )
    register(
        "tunnels start-lportfwd",
        "Start a local port forward entry.",
        _cmd_tunnels_start_lpf,
        [
            ArgSpec("agent_id", kind="int"),
            ArgSpec("l_host", ("--l-host",), required=True),
            ArgSpec("l_port", ("--l-port",), kind="int", required=True),
            ArgSpec("t_host", ("--t-host",), required=True),
            ArgSpec("t_port", ("--t-port",), kind="int", required=True),
            ArgSpec("listen", ("--listen",), kind="bool", action="store_true"),
            ArgSpec("desc", ("--desc",)),
        ],
        effects="non_idempotent",
    )
    register(
        "tunnels start-rportfwd",
        "Start a reverse port forward entry.",
        _cmd_tunnels_start_rpf,
        [
            ArgSpec("agent_id", kind="int"),
            ArgSpec("port", ("--port",), kind="int", required=True),
            ArgSpec("t_host", ("--t-host",), required=True),
            ArgSpec("t_port", ("--t-port",), kind="int", required=True),
            ArgSpec("listen", ("--listen",), kind="bool", action="store_true"),
            ArgSpec("desc", ("--desc",)),
        ],
        effects="non_idempotent",
    )
    for action in ("stop", "pause", "resume"):
        register(
            f"tunnels {action}",
            f"{action.title()} a tunnel.",
            _cmd_tunnel_control(action),
            [ArgSpec("tunnel_id", ("--tunnel-id",), kind="int", required=True)],
            effects="idempotent",
        )
    register(
        "tunnels set-info",
        "Update tunnel info.",
        _cmd_tunnels_set_info,
        [ArgSpec("tunnel_id", ("--tunnel-id",), kind="int", required=True), ArgSpec("info", ("--info",), required=True)],
        effects="idempotent",
    )
    register(
        "tunnels channel-nack",
        "NACK a reverse tunnel channel.",
        _cmd_tunnels_channel_nack,
        [
            ArgSpec("tunnel_id", ("--tunnel-id",), kind="int", required=True),
            ArgSpec("channel_id", ("--channel-id",), kind="int", required=True),
        ],
        effects="idempotent",
    )

    # services/plugins
    register("services list", "List plugin services.", _cmd_services_list)
    register("services catalog", "Get service catalog or one entry.", _cmd_services_catalog, [ArgSpec("name", nargs="?", help="Optional service name.")])
    register(
        "services call",
        "Call a plugin service (async).",
        _cmd_services_call,
        [
            ArgSpec("service", ("--service",), required=True),
            ArgSpec("command", ("--command",), required=True),
            ArgSpec("args", ("--args",)),
        ],
        effects="non_idempotent",
    )
    register(
        "services call-wait",
        "Call a plugin service and wait for the result.",
        _cmd_services_call_wait,
        [
            ArgSpec("service", ("--service",), required=True),
            ArgSpec("command", ("--command",), required=True),
            ArgSpec("args", ("--args",)),
            ArgSpec("timeout_ms", ("--timeout-ms",), kind="int", default=30000),
        ],
        effects="non_idempotent",
    )
    register(
        "services agent-call",
        "Call a plugin agent hook.",
        _cmd_services_agent_call,
        [
            ArgSpec("agent_id", kind="int"),
            ArgSpec("command", ("--command",), required=True),
            ArgSpec("args", ("--args",)),
        ],
        effects="non_idempotent",
    )
    register(
        "services listener-call",
        "Call a plugin listener hook.",
        _cmd_services_listener_call,
        [
            ArgSpec("listener", ("--listener",), required=True),
            ArgSpec("command", ("--command",), required=True),
            ArgSpec("args", ("--args",)),
        ],
        effects="non_idempotent",
    )

    # events
    register("events types", "List event types.", _cmd_events_types)
    register(
        "events handlers list",
        "List event handlers.",
        _cmd_events_handlers_list,
        [
            ArgSpec("offset", ("--offset",), kind="int", default=0),
            ArgSpec("limit", ("--limit",), kind="int", default=50),
            ArgSpec("query", ("--query", "-q")),
            ArgSpec("event", ("--event",)),
            ArgSpec("source", ("--source",)),
            ArgSpec("group", ("--group",)),
            ArgSpec("enabled", ("--enabled",), kind="choice", choices=("true", "false")),
        ],
    )
    register("events handlers get", "Get one event handler.", _cmd_events_handlers_get, [ArgSpec("handler_id")])
    register(
        "events handlers register",
        "Register an event handler.",
        _cmd_events_handlers_register,
        [ArgSpec("data", ("--data",), required=True, help="JSON handler body.")],
        effects="non_idempotent",
    )
    for action in ("enable", "disable", "remove"):
        register(
            f"events handlers {action}",
            f"{action.title()} an event handler.",
            _cmd_events_handler_control(action),
            [ArgSpec("handler_id")],
            effects="non_idempotent" if action == "remove" else "idempotent",
        )
    register("events mute", "Mute an event type.", _cmd_events_mute, [ArgSpec("event")], effects="idempotent")
    register("events unmute", "Unmute an event type.", _cmd_events_unmute, [ArgSpec("event")], effects="idempotent")
    register("events mutes", "List muted event types.", _cmd_events_mutes)
    register(
        "events emit",
        "Emit a custom event.",
        _cmd_events_emit,
        [ArgSpec("event"), ArgSpec("text", ("--text",), required=True), ArgSpec("source", ("--source",))],
        effects="non_idempotent",
    )
    register(
        "events watch",
        "Stream realtime WebSocket events as NDJSON.",
        _cmd_events_watch,
        [
            ArgSpec("category", ("--category",), help="Filter by broker category."),
            ArgSpec("packet_type", ("--type",), kind="int_auto", help="Filter by integer packet type (e.g. 0x69)."),
            ArgSpec("agent_id", ("--agent-id",), kind="int", help="Filter events for one agent ID."),
            ArgSpec("count", ("--count",), kind="int", help="Stop after N events."),
            ArgSpec("duration", ("--duration",), kind="float", help="Stop after N seconds."),
            ArgSpec("sync_timeout", ("--sync-timeout",), kind="float", default=60.0),
        ],
        output_kind="stream",
        stream=True,
        description="Requires a unique operator connection; performs initial sync and then emits realtime events.",
    )


# ------------------------------------------------------------------ parser building

class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise UsageError(message, hint="Run 'adaptix-client schema' or '<command> --help'.")


def _add_arg(parser: argparse.ArgumentParser, spec: ArgSpec) -> None:
    kwargs: dict[str, Any] = {"help": spec.help or ""}
    kind = spec.kind
    if spec.flags:
        kwargs["dest"] = spec.name
        kwargs["required"] = spec.required
    if kind == "str":
        kwargs["type"] = str
    elif kind == "int":
        kwargs["type"] = int
    elif kind == "int_auto":
        kwargs["type"] = _int_auto
    elif kind == "float":
        kwargs["type"] = float
    elif kind == "json":
        kwargs["type"] = _json_arg
    elif kind == "choice":
        kwargs["choices"] = spec.choices
    elif kind == "bool":
        if not spec.flags:
            raise UsageError(f"Boolean positional argument not supported: {spec.name}")
        kwargs["action"] = spec.action or "store_true"
    else:
        raise UsageError(f"Unknown argument kind: {kind}")
    if spec.nargs is not None:
        kwargs["nargs"] = spec.nargs
    if spec.metavar:
        kwargs["metavar"] = spec.metavar
    if spec.action and kind != "bool":
        kwargs["action"] = spec.action
    if spec.default is not None:
        kwargs["default"] = spec.default
    elif kind == "bool" and not spec.flags:
        kwargs["default"] = False
    if not spec.flags:
        # Positional argument: use the name directly.
        kwargs.pop("dest", None)
        parser.add_argument(spec.name, **kwargs)
    else:
        parser.add_argument(*spec.flags, **kwargs)


def build_parser() -> tuple[argparse.ArgumentParser, dict[tuple[str, ...], CommandSpec]]:
    parser = _Parser(
        prog=PROG,
        description=(
            "Headless Adaptix v2 client. Data is written to stdout; diagnostics and "
            "structured errors go to stderr. Most global options may appear before or "
            "after the command; connection options (--host/--port/--endpoint/--username/"
            "--password) go before the command. Run 'adaptix-client schema' for the "
            "machine-readable contract."
        ),
        epilog=(
            "Global options: --format/-o {auto,json,text,ndjson}, --json, --compact, --fields LIST, "
            "--profile-file PATH, --profile NAME, --url URL, --request-timeout SEC, --retries N, "
            "--subscriptions CSV, --verify-tls/--insecure, --ca-cert PATH, --console-team-mode, "
            "--verbose, --debug. Connection options --host/--port/--endpoint/--username/--password "
            "must precede the command.\n"
            "Examples: adaptix-client agents list --json | adaptix-client run 1 --cmdline 'shell whoami'"
        ),
    )
    parser.add_argument("--version", action="version", version=f"{PROG} {VERSION}")
    sub = parser.add_subparsers(dest="_command", metavar="COMMAND")

    tree: dict[str, Any] = {}
    specs: dict[tuple[str, ...], CommandSpec] = {}
    for cmd in COMMANDS:
        if cmd.path in specs:
            raise ConfigError(f"Duplicate command registration: {' '.join(cmd.path)}")
        specs[cmd.path] = cmd
        node = tree
        for part in cmd.path:
            node = node.setdefault(part, {})
        node["__spec__"] = cmd

    def add_group_parser(container, name: str, node: dict[str, Any], parent_path: tuple[str, ...]) -> None:
        path = parent_path + (name,)
        leaf: CommandSpec | None = node.get("__spec__")
        if leaf is not None:
            p = container.add_parser(name, help=leaf.help, description=leaf.description)
            for arg in leaf.args:
                _add_arg(p, arg)
            p.set_defaults(_path=path)
            return
        p = container.add_parser(name, help=f"{name} commands")
        sub_parsers = p.add_subparsers(dest="_sub_" + "_".join(path), metavar="SUBCOMMAND")
        for child_name, child in node.items():
            if child_name == "__spec__":
                continue
            add_group_parser(sub_parsers, child_name, child, path)

    for name, child in tree.items():
        add_group_parser(sub, name, child, ())

    parser.set_defaults(_path=None)
    return parser, specs


def build_schema() -> dict:
    commands = []
    for cmd in COMMANDS:
        args_out = []
        for arg in cmd.args:
            entry = {
                "name": arg.name,
                "flags": list(arg.flags),
                "type": arg.kind,
                "required": bool(arg.required),
            }
            if arg.help:
                entry["description"] = arg.help
            if arg.choices:
                entry["choices"] = list(arg.choices)
            if arg.default is not None:
                entry["default"] = arg.default
            args_out.append(entry)
        commands.append(
            {
                "name": " ".join(cmd.path),
                "description": cmd.description,
                "effects": cmd.effects,
                "output_kind": cmd.output_kind,
                "args": args_out,
            }
        )
    return {
        "clispec": "0.3",
        "name": PROG,
        "version": VERSION,
        "description": "Headless Adaptix v2 client designed for scripts and AI agents.",
        "output": {"tty": "text", "piped": "json"},
        "global_args": GLOBAL_ARG_SPECS,
        "env": [
            "ADAPTIX_URL", "ADAPTIX_HOST", "ADAPTIX_PORT", "ADAPTIX_ENDPOINT",
            "ADAPTIX_USERNAME", "ADAPTIX_PASSWORD", "ADAPTIX_TLS_VERIFY", "ADAPTIX_CA_CERT",
            "ADAPTIX_TIMEOUT", "ADAPTIX_RETRIES", "ADAPTIX_SUBSCRIPTIONS",
            "ADAPTIX_CONSOLE_TEAM_MODE", "ADAPTIX_PROFILE_FILE", "ADAPTIX_PROFILE",
            "ADAPTIX_FORMAT", "ADAPTIX_ACCESS_TOKEN", "ADAPTIX_REFRESH_TOKEN",
        ],
        "errors": error_catalog(),
        "commands": commands,
    }


# ------------------------------------------------------------------ main

def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    raw_argv = list(argv)
    g: dict[str, Any] | None = None
    fmt = None
    try:
        g, rest = extract_global_options(raw_argv)
        fmt = g.get("format")
        parser, specs = build_parser()
        if not rest:
            parser.print_help(file=sys.stdout)
            return 0
        if rest == ["--help"] or rest == ["-h"]:
            parser.print_help(file=sys.stdout)
            return 0
        ns = parser.parse_args(rest)
        path = getattr(ns, "_path", None)
        if not path:
            parser.print_help(file=sys.stdout)
            return 2
        spec = specs.get(tuple(path))
        if spec is None:
            raise UsageError(f"Unknown command: {' '.join(path)}")
        result = spec.handler(ns, g)
        if result is not NO_OUTPUT and not spec.stream:
            emit(
                result,
                fmt=g.get("format"),
                compact=bool(g.get("compact")),
                fields=g.get("fields"),
            )
        return 0
    except KeyboardInterrupt:
        err = CancelledError("Interrupted by user")
        return emit_error(err, fmt=fmt, compact=bool(g.get("compact") if g else False))
    except SystemExit as exc:
        # argparse --help/--version exits cleanly.
        code = exc.code if isinstance(exc.code, int) else 0
        return code
    except AdaptixError as exc:
        return emit_error(
            exc,
            fmt=fmt,
            compact=bool(g.get("compact") if g else False),
        )
    except Exception as exc:  # pragma: no cover - defensive top-level boundary
        debug = bool(g.get("debug")) if g else False
        if debug:
            traceback.print_exc(file=sys.stderr)
        err = AdaptixError(
            f"Unexpected error: {type(exc).__name__}: {exc}",
            kind="generic",
            hint="Re-run with --debug for a traceback.",
        )
        return emit_error(err, fmt=fmt, compact=bool(g.get("compact") if g else False))


_register_commands()


if __name__ == "__main__":
    raise SystemExit(main())
