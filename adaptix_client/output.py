"""Output helpers implementing the agent-facing CLI contract."""

from __future__ import annotations

import json
import os
import sys
from typing import Any

from .errors import AdaptixError, ERROR_EXIT_CODES


def resolve_format(fmt: str | None) -> str:
    value = (fmt or os.environ.get("ADAPTIX_FORMAT") or "auto").strip().lower()
    if value in {"json", "text", "ndjson"}:
        return value
    if value != "auto":
        return "json"
    return "text" if sys.stdout.isatty() else "json"


def is_structured(fmt: str | None) -> bool:
    return resolve_format(fmt) in {"json", "ndjson"}


def _json_dumps(data: Any, compact: bool = False) -> str:
    if compact:
        return json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return json.dumps(data, ensure_ascii=False, indent=2)


def project_fields(data: Any, fields: str | None) -> Any:
    if not fields:
        return data
    keys = [part.strip() for part in fields.split(",") if part.strip()]
    if not keys:
        return data

    def project(obj: Any) -> Any:
        if isinstance(obj, dict):
            return {key: obj.get(key) for key in keys}
        return obj

    if isinstance(data, list):
        return [project(item) for item in data]
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        out = dict(data)
        out["items"] = [project(item) for item in data["items"]]
        return out
    return project(data)


def _cell(value: Any, width: int = 42) -> str:
    if value is None:
        text = ""
    elif isinstance(value, bool):
        text = "true" if value else "false"
    elif isinstance(value, (dict, list)):
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    else:
        text = str(value)
    text = text.replace("\r", " ").replace("\n", " ")
    if len(text) > width:
        text = text[: width - 1] + "…"
    return text


def _render_table(items: list[dict]) -> str:
    if not items:
        return "(no items)"
    columns: list[str] = []
    for item in items[:20]:
        if isinstance(item, dict):
            for key in item.keys():
                if key not in columns:
                    columns.append(str(key))
    if not columns:
        return "\n".join(str(item) for item in items)
    rows = [[_cell(item.get(col) if isinstance(item, dict) else None) for col in columns] for item in items]
    widths = [max(len(col), *(len(row[i]) for row in rows)) for i, col in enumerate(columns)]
    header = "  ".join(col.ljust(widths[i]) for i, col in enumerate(columns))
    sep = "  ".join("-" * widths[i] for i in range(len(columns)))
    lines = [header, sep]
    for row in rows:
        lines.append("  ".join(row[i].ljust(widths[i]) for i in range(len(columns))))
    return "\n".join(lines)


def render_text(data: Any) -> str:
    if data is None:
        return ""
    if isinstance(data, str):
        return data
    if isinstance(data, bool):
        return "true" if data else "false"
    if isinstance(data, (int, float)):
        return str(data)
    if isinstance(data, list):
        if data and all(isinstance(x, dict) for x in data):
            return _render_table(data)
        return "\n".join(str(x) for x in data)
    if isinstance(data, dict):
        if isinstance(data.get("help"), str) and isinstance(data.get("ok"), bool):
            return data["help"].rstrip("\n")
        if isinstance(data.get("items"), list):
            return _render_table([x for x in data["items"] if isinstance(x, dict)])
        lines: list[str] = []
        for key, value in data.items():
            if isinstance(value, (dict, list)):
                rendered = json.dumps(value, ensure_ascii=False)
            elif value is None:
                rendered = ""
            elif isinstance(value, bool):
                rendered = "true" if value else "false"
            else:
                rendered = str(value)
            lines.append(f"{key}: {rendered}")
        return "\n".join(lines)
    return str(data)


def emit(
    data: Any,
    *,
    fmt: str | None = None,
    compact: bool = False,
    fields: str | None = None,
) -> None:
    data = project_fields(data, fields)
    mode = resolve_format(fmt)
    if mode == "json":
        print(_json_dumps(data, compact=compact))
        return
    if mode == "ndjson":
        records = data
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            records = data["items"]
        if isinstance(records, list):
            for record in records:
                print(_json_dumps(record, compact=True))
        else:
            print(_json_dumps(data, compact=True))
        return
    text = render_text(data)
    if text:
        print(text)


def emit_event(packet: dict, *, fmt: str | None = None, compact: bool = True) -> None:
    """Emit a single stream event (NDJSON for machine formats)."""
    mode = resolve_format(fmt)
    if mode in {"json", "ndjson"}:
        print(_json_dumps(packet, compact=compact), flush=True)
        return
    # Human stream line: short, single line.
    print(_cell(packet, width=200), flush=True)


def emit_error(
    exc: AdaptixError,
    *,
    fmt: str | None = None,
    compact: bool = False,
) -> int:
    mode = resolve_format(fmt)
    if mode in {"json", "ndjson"}:
        print(_json_dumps(exc.to_dict(), compact=True), file=sys.stderr, flush=True)
    else:
        print(f"Error: {exc.message}", file=sys.stderr, flush=True)
        if exc.hint:
            print(f"Hint: {exc.hint}", file=sys.stderr, flush=True)
    return exc.exit_code


def error_catalog() -> dict:
    return {
        kind: {
            "exit_code": code,
            "retryable": kind in {"retryable", "timeout", "connection", "rate_limited"},
        }
        for kind, code in ERROR_EXIT_CODES.items()
    }
