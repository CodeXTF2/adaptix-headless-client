"""Client profile loading and configuration precedence.

Precedence (highest first): CLI flags > environment variables > profile file >
defaults. The profile file format is compatible with the Qt client's
``*.adaptixProfile`` JSON files, while also accepting a few headless-only
settings (TLS verification, timeouts, tokens).
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit

from .constants import (
    DEFAULT_ENDPOINT,
    DEFAULT_HOST,
    DEFAULT_PORT,
    DEFAULT_SUBSCRIPTIONS,
)
from .errors import ConfigError


def _parse_bool(value: Any, *, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on", "y"}:
        return True
    if text in {"0", "false", "no", "off", "n"}:
        return False
    raise ConfigError(
        f"Invalid boolean value: {value!r}",
        hint="Use one of: true, false, 1, 0, yes, no.",
    )


def _parse_int(value: Any, *, field_name: str, default: int) -> int:
    if value is None or value == "":
        return default
    try:
        result = int(value)
    except (TypeError, ValueError):
        raise ConfigError(f"{field_name} must be an integer, got {value!r}")
    if result < 0:
        raise ConfigError(f"{field_name} must be non-negative, got {result}")
    return result


def _parse_float(value: Any, *, field_name: str, default: float) -> float:
    if value is None or value == "":
        return default
    try:
        result = float(value)
    except (TypeError, ValueError):
        raise ConfigError(f"{field_name} must be a number, got {value!r}")
    if result <= 0:
        raise ConfigError(f"{field_name} must be positive, got {result}")
    return result


def _parse_subscriptions(value: Any, default: list[str]) -> list[str]:
    if value is None or value == "":
        return list(default)
    if isinstance(value, str):
        items = [part.strip() for part in value.split(",")]
    elif isinstance(value, (list, tuple, set)):
        items = [str(part).strip() for part in value]
    else:
        raise ConfigError(
            "subscriptions must be a comma-separated string or list",
            hint="Example: console_history,tasks_manager,notifications",
        )
    return [item for item in items if item]


def normalize_endpoint(endpoint: str | None) -> str:
    if endpoint is None or str(endpoint).strip() == "":
        return DEFAULT_ENDPOINT
    text = str(endpoint).strip()
    if not text.startswith("/"):
        text = "/" + text
    if len(text) > 1:
        text = text.rstrip("/")
    return text


@dataclass
class Profile:
    host: str = DEFAULT_HOST
    port: str = DEFAULT_PORT
    endpoint: str = DEFAULT_ENDPOINT
    username: str = ""
    password: str = field(default="", repr=False)
    url: str | None = None
    verify_tls: bool = False
    ca_cert: str | None = None
    timeout: float = 30.0
    retries: int = 2
    subscriptions: list[str] = field(default_factory=lambda: list(DEFAULT_SUBSCRIPTIONS))
    console_team_mode: bool = True
    access_token: str = field(default="", repr=False)
    refresh_token: str = field(default="", repr=False)
    profile_source: str | None = None

    def __post_init__(self) -> None:
        self.host = str(self.host).strip()
        self.port = str(self.port).strip()
        self.endpoint = normalize_endpoint(self.endpoint)
        self.username = str(self.username).strip()
        self.subscriptions = _parse_subscriptions(self.subscriptions, DEFAULT_SUBSCRIPTIONS)

    @property
    def base_url(self) -> str:
        if self.url:
            return self.url.rstrip("/")
        scheme = "https"
        return f"{scheme}://{self.host}:{self.port}{self.endpoint}"

    @property
    def ws_base_url(self) -> str:
        base = self.base_url
        if base.startswith("https://"):
            return "wss://" + base[len("https://") :]
        if base.startswith("http://"):
            return "ws://" + base[len("http://") :]
        if base.startswith("wss://") or base.startswith("ws://"):
            return base
        return "wss://" + base

    def ws_url(self, path: str, query: str = "") -> str:
        url = self.ws_base_url + "/" + path.lstrip("/")
        if query:
            url += "?" + query
        return url

    def with_overrides(self, **kwargs: Any) -> "Profile":
        clean = {k: v for k, v in kwargs.items() if v is not None}
        return replace(self, **clean)

    def redacted_summary(self) -> dict:
        return {
            "url": self.base_url,
            "host": self.host,
            "port": self.port,
            "endpoint": self.endpoint,
            "username": self.username,
            "verify_tls": bool(self.verify_tls or self.ca_cert),
            "ca_cert": self.ca_cert,
            "timeout": self.timeout,
            "retries": self.retries,
            "subscriptions": list(self.subscriptions),
            "console_team_mode": self.console_team_mode,
            "profile_source": self.profile_source,
        }


def _pick(primary: Any, fallback: Any) -> Any:
    return fallback if primary is None else primary


def _read_profile_file(path: Path) -> dict:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"Cannot read profile file {path}: {exc}")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigError(
            f"Invalid JSON in profile file {path}: {exc}",
            hint="Profile files are JSON objects (see *.adaptixProfile).",
        )
    if not isinstance(data, dict):
        raise ConfigError(f"Profile file {path} must contain a JSON object")
    return data


def _find_profile_file(
    profile_file: str | None,
    profile_name: str | None,
    environ: Mapping[str, str],
) -> Path | None:
    explicit = profile_file or environ.get("ADAPTIX_PROFILE_FILE")
    if explicit:
        path = Path(explicit).expanduser()
        if not path.is_file():
            raise ConfigError(
                f"Profile file not found: {path}",
                hint="Pass a valid path to --profile-file or ADAPTIX_PROFILE_FILE.",
            )
        return path

    name = profile_name or environ.get("ADAPTIX_PROFILE")
    if name:
        candidate = Path(name).expanduser()
        if candidate.is_file():
            return candidate
        home = Path.home()
        search = [
            Path.cwd() / f"{name}.adaptixProfile",
            home / ".adaptix" / f"{name}.adaptixProfile",
            home / ".config" / "adaptix" / "profiles" / f"{name}.json",
        ]
        for candidate in search:
            if candidate.is_file():
                return candidate
        raise ConfigError(
            f"Profile {name!r} not found",
            hint=(
                "Pass --profile-file PATH, or create "
                "~/.config/adaptix/profiles/<name>.json / "
                "~/.adaptix/<name>.adaptixProfile."
            ),
        )

    for candidate in (
        Path.home() / ".config" / "adaptix" / "client.json",
        Path.home() / ".adaptix" / "client.json",
    ):
        if candidate.is_file():
            return candidate
    return None


def load_profile(
    cli: Mapping[str, Any] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> Profile:
    """Resolve a Profile from CLI flags, environment and profile file."""
    cli = dict(cli or {})
    env = os.environ if environ is None else environ

    source_path = _find_profile_file(
        cli.get("profile_file"),
        cli.get("profile"),
        env,
    )
    file_data: dict[str, Any] = {}
    if source_path is not None:
        file_data = _read_profile_file(source_path)

    file_subs = file_data.get("subscriptions")
    console_team = file_data.get("console_team_mode")
    if console_team is None and "consoleMultiuser" in file_data:
        console_team = file_data.get("consoleMultiuser")

    profile = Profile(
        host=_pick(file_data.get("host"), DEFAULT_HOST),
        port=str(_pick(file_data.get("port"), DEFAULT_PORT)),
        endpoint=normalize_endpoint(_pick(file_data.get("endpoint"), DEFAULT_ENDPOINT)),
        username=_pick(file_data.get("username"), ""),
        password=_pick(file_data.get("password"), ""),
        url=file_data.get("url"),
        verify_tls=_parse_bool(
            _pick(file_data.get("verify_tls", file_data.get("tls_verify")), False)
        ),
        ca_cert=file_data.get("ca_cert"),
        timeout=_parse_float(file_data.get("timeout"), field_name="timeout", default=30.0),
        retries=_parse_int(file_data.get("retries"), field_name="retries", default=2),
        subscriptions=_parse_subscriptions(file_subs, DEFAULT_SUBSCRIPTIONS),
        console_team_mode=_parse_bool(console_team, default=True),
        access_token=_pick(file_data.get("access_token"), ""),
        refresh_token=_pick(file_data.get("refresh_token"), ""),
        profile_source=str(source_path) if source_path else None,
    )

    # Environment overrides.
    env_map: dict[str, Any] = {}
    if env.get("ADAPTIX_URL"):
        env_map["url"] = env["ADAPTIX_URL"]
    if env.get("ADAPTIX_HOST"):
        env_map["host"] = env["ADAPTIX_HOST"]
    if env.get("ADAPTIX_PORT"):
        env_map["port"] = env["ADAPTIX_PORT"]
    if env.get("ADAPTIX_ENDPOINT"):
        env_map["endpoint"] = env["ADAPTIX_ENDPOINT"]
    if env.get("ADAPTIX_USERNAME"):
        env_map["username"] = env["ADAPTIX_USERNAME"]
    if "ADAPTIX_PASSWORD" in env:
        env_map["password"] = env["ADAPTIX_PASSWORD"]
    if env.get("ADAPTIX_TLS_VERIFY") is not None:
        env_map["verify_tls"] = _parse_bool(env.get("ADAPTIX_TLS_VERIFY"))
    if env.get("ADAPTIX_CA_CERT"):
        env_map["ca_cert"] = env["ADAPTIX_CA_CERT"]
    if env.get("ADAPTIX_TIMEOUT"):
        env_map["timeout"] = _parse_float(
            env.get("ADAPTIX_TIMEOUT"), field_name="ADAPTIX_TIMEOUT", default=profile.timeout
        )
    if env.get("ADAPTIX_RETRIES"):
        env_map["retries"] = _parse_int(
            env.get("ADAPTIX_RETRIES"), field_name="ADAPTIX_RETRIES", default=profile.retries
        )
    if env.get("ADAPTIX_SUBSCRIPTIONS"):
        env_map["subscriptions"] = _parse_subscriptions(
            env.get("ADAPTIX_SUBSCRIPTIONS"), DEFAULT_SUBSCRIPTIONS
        )
    if env.get("ADAPTIX_CONSOLE_TEAM_MODE") is not None:
        env_map["console_team_mode"] = _parse_bool(env.get("ADAPTIX_CONSOLE_TEAM_MODE"))
    if env.get("ADAPTIX_ACCESS_TOKEN"):
        env_map["access_token"] = env["ADAPTIX_ACCESS_TOKEN"]
    if env.get("ADAPTIX_REFRESH_TOKEN"):
        env_map["refresh_token"] = env["ADAPTIX_REFRESH_TOKEN"]
    profile = profile.with_overrides(**env_map)

    # CLI overrides (only keys explicitly supplied).
    cli_map: dict[str, Any] = {}
    for key in (
        "url",
        "host",
        "port",
        "endpoint",
        "username",
        "password",
        "ca_cert",
        "access_token",
        "refresh_token",
    ):
        if cli.get(key) is not None:
            cli_map[key] = cli[key]
    if cli.get("verify_tls") is not None:
        cli_map["verify_tls"] = _parse_bool(cli["verify_tls"])
    if cli.get("timeout") is not None:
        cli_map["timeout"] = _parse_float(
            cli["timeout"], field_name="--timeout", default=profile.timeout
        )
    if cli.get("retries") is not None:
        cli_map["retries"] = _parse_int(
            cli["retries"], field_name="--retries", default=profile.retries
        )
    if cli.get("subscriptions") is not None:
        cli_map["subscriptions"] = _parse_subscriptions(
            cli["subscriptions"], DEFAULT_SUBSCRIPTIONS
        )
    if cli.get("console_team_mode") is not None:
        cli_map["console_team_mode"] = _parse_bool(cli["console_team_mode"])
    profile = profile.with_overrides(**cli_map)

    # Handle a full URL override cleanly.
    if profile.url:
        parsed = urlsplit(profile.url)
        if parsed.scheme not in {"http", "https"}:
            raise ConfigError(
                f"Unsupported URL scheme in {profile.url!r}",
                hint="Use https://host:port/endpoint (or http:// for a local test).",
            )
        if not parsed.netloc:
            raise ConfigError(f"Invalid URL: {profile.url!r}")
        path = parsed.path.rstrip("/")
        if not path:
            path = profile.endpoint
            profile.endpoint = path
        else:
            profile.endpoint = path
        hostname = parsed.hostname or profile.host
        port = parsed.port
        profile.host = hostname
        if port is not None:
            profile.port = str(port)
        profile.url = f"{parsed.scheme}://{parsed.netloc}{path}"

    if not profile.host:
        raise ConfigError("Adaptix host is not configured", hint="Pass --host or set ADAPTIX_HOST.")
    if not profile.username:
        raise ConfigError(
            "Adaptix username is not configured",
            hint="Pass --username, set ADAPTIX_USERNAME, or use a profile file.",
        )
    if not profile.password and not profile.access_token and not profile.refresh_token:
        raise ConfigError(
            "Adaptix password is not configured",
            hint="Pass --password or set ADAPTIX_PASSWORD (or provide a profile file).",
        )
    return profile
