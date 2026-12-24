"""Client-side command parsing mirroring the Qt Commander.

The server exposes /agent/command/raw for server-side parsing, but local file
arguments and client-side help need the same command definitions the Qt client
uses. Those definitions are delivered in extenders/scripts sync packets.
"""

from __future__ import annotations

import base64
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from .constants import TYPE_AGENT_REG, TYPE_AXSCRIPT_COMMANDS
from .errors import UsageError

_PAYLOAD_RE = re.compile(r"^__payload:#(\d+)$", re.IGNORECASE)
_LARGE_FILE_LIMIT = 3 * 1024 * 1024


@dataclass
class ArgumentDef:
    type: str = "STRING"
    name: str = ""
    required: bool = False
    flag: bool = False
    mark: str = ""
    description: str = ""
    default_used: bool = False
    default_value: Any = None


@dataclass
class CommandDef:
    name: str = ""
    message: str = ""
    description: str = ""
    example: str = ""
    args: list[ArgumentDef] = field(default_factory=list)
    subcommands: list["CommandDef"] = field(default_factory=list)
    has_pre_hook: bool = False


@dataclass
class CommandGroup:
    name: str
    description: str = ""
    default_enabled: bool = True
    enabled: bool = True
    source: str = "agent"
    commands: list[CommandDef] = field(default_factory=list)


@dataclass
class CommandBatch:
    agent: str
    listener: str
    os_type: int
    groups: list[CommandGroup]
    source: str = "agent"


def parse_argument(obj: dict) -> ArgumentDef:
    return ArgumentDef(
        type=str(obj.get("type") or "STRING"),
        name=str(obj.get("name") or ""),
        required=bool(obj.get("required", False)),
        flag=bool(obj.get("flag", False)),
        mark=str(obj.get("mark") or ""),
        description=str(obj.get("description") or ""),
        default_used=bool(obj.get("default_used", False)),
        default_value=obj.get("default_value"),
    )


def parse_command(obj: dict) -> CommandDef:
    return CommandDef(
        name=str(obj.get("name") or ""),
        message=str(obj.get("message") or ""),
        description=str(obj.get("description") or ""),
        example=str(obj.get("example") or ""),
        args=[parse_argument(a) for a in (obj.get("args") or []) if isinstance(a, dict)],
        subcommands=[
            parse_command(s) for s in (obj.get("subcommands") or []) if isinstance(s, dict)
        ],
        has_pre_hook=bool(obj.get("has_pre_hook", False)),
    )


def _parse_group_array(raw: Any, source: str, fallback_name: str) -> list[CommandGroup]:
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return []
    else:
        parsed = raw
    if isinstance(parsed, dict):
        parsed = [parsed]
    if not isinstance(parsed, list):
        return []
    groups: list[CommandGroup] = []
    for item in parsed:
        if not isinstance(item, dict):
            continue
        name = item.get("groupName") or item.get("group_name") or fallback_name
        desc = item.get("groupDescription") or item.get("group_description") or ""
        default_enabled = True
        if "default_enabled" in item:
            default_enabled = bool(item.get("default_enabled"))
        elif "defaultEnabled" in item:
            default_enabled = bool(item.get("defaultEnabled"))
        cmds = [parse_command(c) for c in (item.get("commands") or []) if isinstance(c, dict)]
        if not cmds:
            continue
        groups.append(
            CommandGroup(
                name=str(name),
                description=str(desc),
                default_enabled=default_enabled,
                enabled=default_enabled,
                source=source,
                commands=cmds,
            )
        )
    return groups


def parse_command_batches(packets: Iterable[Any]) -> list[CommandBatch]:
    """Extract agent/script command batches from sync packets."""
    batches: list[CommandBatch] = []
    for item in packets:
        pkt = item.packet if hasattr(item, "packet") else item
        if not isinstance(pkt, dict):
            continue
        ptype = pkt.get("type")
        if ptype == TYPE_AGENT_REG:
            agent_name = str(pkt.get("agent") or "")
            for raw in pkt.get("groups") or []:
                if not isinstance(raw, dict):
                    continue
                groups = _parse_group_array(
                    raw.get("commands"),
                    source="agent",
                    fallback_name=agent_name,
                )
                batches.append(
                    CommandBatch(
                        agent=str(raw.get("agent") or agent_name),
                        listener=str(raw.get("listener") or ""),
                        os_type=int(raw.get("os") or 0),
                        groups=groups,
                        source="agent",
                    )
                )
        elif ptype == TYPE_AXSCRIPT_COMMANDS:
            script_name = str(pkt.get("name") or "")
            for raw in pkt.get("groups") or []:
                if not isinstance(raw, dict):
                    continue
                groups = _parse_group_array(
                    raw.get("commands"),
                    source="script",
                    fallback_name=script_name,
                )
                batches.append(
                    CommandBatch(
                        agent=str(raw.get("agent") or ""),
                        listener=str(raw.get("listener") or ""),
                        os_type=int(raw.get("os") or 0),
                        groups=groups,
                        source=script_name or "script",
                    )
                )
    return batches


def groups_for_agent(
    batches: Iterable[CommandBatch],
    *,
    agent_name: str,
    agent_os: int,
    listener_reg_name: str,
    enabled_overrides: dict[str, bool] | None = None,
) -> list[CommandGroup]:
    """Select command groups applicable to an agent, matching the Qt client."""
    selected: list[CommandGroup] = []
    seen: set[tuple[str, str]] = set()
    overrides = enabled_overrides or {}
    for batch in batches:
        if batch.agent and batch.agent != agent_name:
            continue
        if batch.os_type != agent_os:
            continue
        if batch.listener and listener_reg_name and batch.listener != listener_reg_name:
            continue
        for group in batch.groups:
            key = (group.source, group.name)
            if key in seen:
                continue
            seen.add(key)
            enabled = group.default_enabled
            if group.name in overrides:
                enabled = overrides[group.name]
            enabled = overrides.get(f"{group.source}:{group.name}", enabled)
            group.enabled = bool(enabled)
            selected.append(group)
    return selected


def groups_to_json(groups: Iterable[CommandGroup]) -> list[dict]:
    result = []
    for group in groups:
        result.append(
            {
                "name": group.name,
                "description": group.description,
                "source": group.source,
                "default_enabled": group.default_enabled,
                "enabled": group.enabled,
                "commands": [command_to_json(c) for c in group.commands],
            }
        )
    return result


def command_to_json(command: CommandDef) -> dict:
    def arg_dict(arg: ArgumentDef) -> dict:
        out = {
            "name": arg.name,
            "type": arg.type,
            "required": arg.required,
            "flag": arg.flag,
            "mark": arg.mark,
            "description": arg.description,
        }
        if arg.default_used:
            out["default_value"] = arg.default_value
        return out

    out = {
        "name": command.name,
        "description": command.description,
        "example": command.example,
        "args": [arg_dict(a) for a in command.args],
        "subcommands": [
            {
                "name": sub.name,
                "description": sub.description,
                "example": sub.example,
                "args": [arg_dict(a) for a in sub.args],
            }
            for sub in command.subcommands
        ],
    }
    if command.message:
        out["message"] = command.message
    if command.has_pre_hook:
        out["has_pre_hook"] = True
    return out


def unserialize_params(commandline: str) -> list[str]:
    """Port of the Qt client's quote-aware command line tokenizer."""
    tokens: list[str] = []
    token: list[str] = []
    in_quotes = False
    i = 0
    length = len(commandline)
    while i < length:
        ch = commandline[i]
        if ch.isspace() and not in_quotes:
            if token:
                tokens.append("".join(token))
                token.clear()
            i += 1
            continue
        if ch == '"':
            in_quotes = not in_quotes
            i += 1
            continue
        if ch == "\\":
            num_bs = 0
            while i < length and commandline[i] == "\\":
                num_bs += 1
                i += 1
            if i < length and commandline[i] == '"':
                token.append("\\" * (num_bs // 2))
                if num_bs % 2 == 0:
                    in_quotes = not in_quotes
                else:
                    token.append('"')
                i += 1
            else:
                token.append("\\" * num_bs)
            continue
        token.append(ch)
        i += 1
    if token:
        tokens.append("".join(token))
    return tokens


def _arg_usage(arg: ArgumentDef) -> str:
    if arg.required and not arg.default_used:
        left, right = "<", ">"
    else:
        left, right = "[", "]"
    middle = " ".join(part for part in (arg.mark, arg.name) if part)
    return f"{left}{middle}{right}"


def generate_command_help(command: CommandDef, parent_name: str = "") -> str:
    full_name = command.name if not parent_name else f"{parent_name} {command.name}"
    lines: list[str] = []
    if command.subcommands:
        lines.append("")
        lines.append("")
        lines.append("  SubCommands:")
        for sub in command.subcommands:
            tab = " " * max(0, 20 - min(len(sub.name), 20))
            lines.append(f"    {sub.name}{tab}  {sub.description}")
    elif command.args:
        usage = full_name + "".join(" " + _arg_usage(a) for a in command.args)
        lines.append("")
        lines.append("")
        lines.append(f"  Usage: {usage}")
        lines.append("")
        lines.append("  Arguments:")
        max_len = max(len(_arg_usage(a)) for a in command.args)
        for arg in command.args:
            text = _arg_usage(arg)
            padding = " " * (max_len - len(text))
            default = f" (default: '{arg.default_value}'). " if arg.default_used else " "
            lines.append(
                f"    {text}{padding}  : {(arg.type + '.').ljust(9)}{default}{arg.description}"
            )
    return "\n".join(lines)


def _find_command(
    groups: Iterable[CommandGroup], name: str
) -> tuple[CommandDef | None, CommandGroup | None]:
    for group in groups:
        for command in group.commands:
            if command.name == name:
                return command, group
    return None, None


class CommandParser:
    """Resolve and parse a command line against command definitions."""

    def __init__(
        self,
        groups: list[CommandGroup],
        *,
        upload_file: Callable[[str], int] | None = None,
    ):
        self.groups = groups
        self.upload_file = upload_file

    def parse(self, cmdline: str) -> dict:
        parts = unserialize_params(cmdline)
        if not parts:
            raise UsageError("Empty command line")
        command_name = parts[0]
        rest = parts[1:]
        if command_name == "help":
            return {"__help__": True, "text": self.help_text(rest[0] if rest else None)}
        command, group = _find_command(self.groups, command_name)
        if command is None:
            raise UsageError(
                f"Command not found: {command_name}",
                hint="Use 'commands list --agent-id ID' to see available commands.",
            )
        if group is not None and not group.enabled:
            raise UsageError(
                f"Command group '{group.name}' is disabled for this session",
                hint=f"Enable it with: agents command-groups set <agent_id> --group {group.name} --enabled true",
            )
        return self._process_input_for_group(command, rest, command_name)

    def _process_input_for_group(
        self, command: CommandDef, args: list[str], parent_name: str
    ) -> dict:
        json_obj: dict[str, Any] = {"command": command.name}
        if not command.subcommands:
            return self._process_command(command, "", args, json_obj)
        if not args:
            raise UsageError(
                "Subcommand must be set" + generate_command_help(command, parent_name),
                hint=f"Run 'commands show --agent-id ID --name {parent_name}' for details.",
            )
        sub_name = args[0]
        args = args[1:]
        for sub in command.subcommands:
            if sub.name != sub_name:
                continue
            json_obj["subcommand"] = sub.name
            return self._process_command(sub, command.name, args, json_obj)
        raise UsageError(
            f"Subcommand not found: {sub_name}"
            + generate_command_help(command, parent_name),
            hint=f"Run 'commands show --agent-id ID --name {parent_name}' for details.",
        )

    def _process_command(
        self,
        command: CommandDef,
        parent_name: str,
        args: list[str],
        json_obj: dict[str, Any],
    ) -> dict:
        parsed_args: dict[str, str] = {}
        wide_key = args[0] if args else ""
        i = 0
        while i < len(args):
            arg = args[i]
            is_wide = True
            for cmd_arg in command.args:
                if cmd_arg.flag:
                    if cmd_arg.type.upper() == "BOOL" and cmd_arg.mark == arg:
                        parsed_args[cmd_arg.mark] = "true"
                        wide_key = cmd_arg.mark
                        is_wide = False
                        break
                    if cmd_arg.mark == arg and len(args) > i + 1:
                        i += 1
                        parsed_args[cmd_arg.name] = args[i]
                        wide_key = cmd_arg.name
                        is_wide = False
                        break
                elif cmd_arg.name not in parsed_args:
                    parsed_args[cmd_arg.name] = arg
                    wide_key = cmd_arg.name
                    is_wide = False
                    break
            if is_wide:
                wide_str = "".join(" " + args[j] for j in range(i, len(args)))
                parsed_args[wide_key] = parsed_args.get(wide_key, "") + wide_str
                break
            i += 1

        for cmd_arg in command.args:
            typ = cmd_arg.type.upper()
            present_name = cmd_arg.name in parsed_args
            present_mark = cmd_arg.mark in parsed_args
            if present_name or present_mark:
                if typ == "STRING":
                    json_obj[cmd_arg.name] = parsed_args.get(cmd_arg.name, "")
                elif typ == "INT":
                    raw = parsed_args.get(cmd_arg.name, parsed_args.get(cmd_arg.mark, "0"))
                    try:
                        json_obj[cmd_arg.name] = int(raw)
                    except (TypeError, ValueError):
                        raise UsageError(
                            f"Argument '{cmd_arg.name}' must be an integer, got {raw!r}"
                        )
                elif typ == "BOOL":
                    raw = parsed_args.get(cmd_arg.mark, parsed_args.get(cmd_arg.name, ""))
                    json_obj[cmd_arg.mark or cmd_arg.name] = str(raw).lower() == "true"
                elif typ == "FILE":
                    path = parsed_args.get(cmd_arg.name, "").strip()
                    self._resolve_file_arg(cmd_arg, path, json_obj)
                else:
                    json_obj[cmd_arg.name] = parsed_args.get(cmd_arg.name, "")
            elif cmd_arg.required:
                if not cmd_arg.default_used:
                    raise UsageError(
                        f"Missing required argument: {cmd_arg.name}"
                        + generate_command_help(command, parent_name),
                        hint="Check the command arguments with 'commands show'.",
                    )
                default = cmd_arg.default_value
                if typ == "STRING":
                    json_obj[cmd_arg.name] = "" if default is None else str(default)
                elif typ == "INT":
                    try:
                        json_obj[cmd_arg.name] = int(default)
                    except (TypeError, ValueError):
                        raise UsageError(
                            f"Invalid default for argument '{cmd_arg.name}': {default!r}"
                        )
                elif typ == "BOOL":
                    json_obj[cmd_arg.mark or cmd_arg.name] = bool(default)

        msg = command.message
        if msg:
            for key, value in parsed_args.items():
                placeholder = f"<{key}>"
                if placeholder in msg:
                    msg = msg.replace(placeholder, value)
            json_obj["message"] = msg
        return json_obj

    def _resolve_file_arg(
        self, cmd_arg: ArgumentDef, path: str, json_obj: dict[str, Any]
    ) -> None:
        if not path:
            return
        payload_match = _PAYLOAD_RE.match(path)
        if payload_match:
            payload_id = int(payload_match.group(1))
            if payload_id <= 0:
                raise UsageError(f"Invalid payload id: {path}")
            json_obj[cmd_arg.name] = {"__payload_id": payload_id}
            json_obj[cmd_arg.name + "_path"] = path
            return

        expanded = os.path.expanduser(path)
        file_path = Path(expanded)
        if not file_path.exists() or not file_path.is_file():
            raise UsageError(
                f"File not found: {path}",
                hint="Pass a local file path or a payload store reference like __payload:#12.",
            )
        size = file_path.stat().st_size
        if size < _LARGE_FILE_LIMIT:
            try:
                content = file_path.read_bytes()
            except OSError as exc:
                raise UsageError(f"Failed to open file: {path}: {exc}")
            json_obj[cmd_arg.name] = base64.b64encode(content).decode("ascii")
            json_obj[cmd_arg.name + "_path"] = expanded
            return

        if self.upload_file is None:
            raise UsageError(
                f"File is too large to embed ({size} bytes): {path}",
                hint="Use a server-side path, a payload reference, or a client that supports OTP uploads.",
            )
        object_id = self.upload_file(expanded)
        json_obj[cmd_arg.name] = {"__file_ref": object_id, "__file_path": expanded}

    def help_text(self, command_name: str | None = None) -> str:
        if command_name:
            command, _group = _find_command(self.groups, command_name)
            if command is None:
                raise UsageError(f"Command not found: {command_name}")
            return command.name + generate_command_help(command)
        lines = ["", "  Command                  Description", "  -------                  -----------"]
        for group in self.groups:
            group_title = group.name
            if group.name not in {"", "Default"}:
                header = f"[{group_title}]" if group.enabled else f"[{group_title} · off]"
                lines.append("")
                lines.append(header)
            for command in group.commands:
                if command.subcommands:
                    for sub in command.subcommands:
                        name = f"{command.name} {sub.name}"
                        tab = " " * max(1, 24 - len(name))
                        lines.append(f"  {name}{tab}  {sub.description}")
                else:
                    tab = " " * max(1, 24 - len(command.name))
                    lines.append(f"  {command.name}{tab}  {command.description}")
        return "\n".join(lines)
