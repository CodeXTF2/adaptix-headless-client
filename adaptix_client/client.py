"""Headless Python client for the Adaptix v2 teamserver.

The client mirrors the protocol and payloads used by the Qt client plus the
JSON HTTP endpoints exposed by AdaptixServer. It is synchronous, non-interactive
and returns plain Python objects, which makes it directly usable from scripts
and AI agents.
"""

from __future__ import annotations

import base64
import json
import os
import random
import threading
import time
import warnings
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import unquote

import requests
from requests import RequestException

try:
    from urllib3.exceptions import InsecureRequestWarning
except Exception:  # pragma: no cover
    InsecureRequestWarning = Warning  # type: ignore[misc,assignment]

from .commands import (
    CommandParser,
    groups_for_agent,
    groups_to_json,
    parse_command_batches,
)
from .config import Profile
from .constants import (
    CLIENT_TYPE_CLI,
    EXPECTED_VERSION,
    TYPE_AGENT_CONSOLE_LOCAL,
)
from .errors import (
    AdaptixConnectionError,
    AdaptixError,
    AdaptixTimeoutError,
    AuthError,
    NotFoundError,
    ProtocolError,
    RetryableError,
    ServerError,
    UsageError,
    VersionMismatchError,
    server_error,
)
from .ws import AdaptixWebSocket, decode_ws_payload, open_channel

_UNSET = object()

# Completed/error states for console helpers.
_CONSOLE_LOCAL_TYPES = {TYPE_AGENT_CONSOLE_LOCAL}


def _clean_params(params: dict | None) -> dict | None:
    if not params:
        return None
    return {k: v for k, v in params.items() if v is not None and v != ""}


def _b64decode_strict(value: str) -> bytes:
    try:
        return base64.b64decode(value, validate=True)
    except Exception:
        try:
            return base64.b64decode(value)
        except Exception as exc:
            raise ProtocolError(f"Invalid base64 payload: {exc}")


def _parse_content_disposition(header_value: str | None) -> str | None:
    if not header_value:
        return None
    for part in header_value.split(";"):
        part = part.strip()
        if part.lower().startswith("filename="):
            name = part.split("=", 1)[1].strip().strip('"')
            return unquote(name)
    return None


class AdaptixClient:
    """Synchronous Adaptix teamserver client."""

    def __init__(
        self,
        profile: Profile,
        *,
        session: requests.Session | None = None,
        timeout: float | None = None,
        retries: int | None = None,
    ):
        self.profile = profile
        self.timeout = float(profile.timeout if timeout is None else timeout)
        self.retries = int(profile.retries if retries is None else retries)
        self.access_token = profile.access_token
        self.refresh_token = profile.refresh_token
        self._auth_lock = threading.RLock()
        self._defs_cache: dict[int, tuple[float, list]] = {}

        self.session = session or requests.Session()
        verify: Any = profile.ca_cert if profile.ca_cert else bool(profile.verify_tls)
        if not verify:
            verify = False
            warnings.filterwarnings("ignore", category=InsecureRequestWarning)
        self.session.verify = verify
        if profile.access_token:
            self.session.headers.setdefault("Authorization", f"Bearer {profile.access_token}")

    # ------------------------------------------------------------------ HTTP core

    def _url(self, path: str) -> str:
        if not path.startswith("/"):
            path = "/" + path
        return self.profile.base_url + path

    def _perform_http(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = _UNSET,
        params: dict | None = None,
        timeout: float | None = None,
        bearer: str | None = None,
        stream: bool = False,
    ) -> requests.Response:
        headers: dict[str, str] = {"Accept": "application/json"}
        if json_body is not _UNSET:
            headers["Content-Type"] = "application/json"
        if bearer:
            headers["Authorization"] = f"Bearer {bearer}"
        kwargs: dict[str, Any] = {
            "params": _clean_params(params),
            "headers": headers,
            "timeout": self.timeout if timeout is None else timeout,
            "stream": stream,
        }
        if json_body is not _UNSET:
            kwargs["json"] = json_body
        try:
            return self.session.request(method, self._url(path), **kwargs)
        except requests.exceptions.Timeout as exc:
            raise AdaptixTimeoutError(
                f"Request timed out after {kwargs['timeout']}s: {method} {path}",
                hint="Increase --timeout or check connectivity to the server.",
            ) from exc
        except requests.exceptions.SSLError as exc:
            raise AdaptixConnectionError(
                f"TLS error: {exc}",
                hint="The stock server uses a self-signed cert; use --insecure (default) or --ca-cert PATH.",
            ) from exc
        except requests.exceptions.RequestException as exc:
            raise AdaptixConnectionError(
                f"HTTP request failed: {exc}",
                hint="Verify host/port/endpoint and that the teamserver is running.",
            ) from exc

    def _decode_response(self, resp: requests.Response, *, raw: bool = False) -> Any:
        if raw:
            if resp.status_code >= 400:
                raise server_error(
                    _response_error_text(resp),
                    http_status=resp.status_code,
                )
            return resp.content

        status = resp.status_code
        content_type = (resp.headers.get("Content-Type") or "").lower()
        text = resp.text if resp.content else ""
        parsed: Any = None
        parse_error: Exception | None = None
        if text.strip():
            try:
                parsed = json.loads(text)
            except Exception as exc:
                parse_error = exc

        if isinstance(parsed, dict):
            if parsed.get("ok") is False:
                message = parsed.get("message") or parsed.get("error")
                if isinstance(message, str):
                    message = message.strip()
                if not message:
                    message = f"Server returned ok=false for HTTP {status}"
                raise server_error(str(message), http_status=status, details={"response": parsed})
            if parsed.get("message") == "error" and isinstance(parsed.get("error"), str):
                raise server_error(parsed["error"], http_status=status, details={"response": parsed})

        if status in (401, 403):
            raise AuthError(
                _response_error_text(resp) or "Authentication required",
                hint="Check credentials or refresh the access token.",
                details={"http_status": status},
            )
        if status == 404 and parsed is None and "AdaptixC2 404" in text:
            raise AuthError(
                "Authentication or endpoint rejected by server",
                hint=(
                    "Verify --username/--password and the endpoint path. "
                    "The server also returns this page for expired tokens."
                ),
                details={"http_status": status},
            )
        if status == 429:
            raise RetryableError(
                _response_error_text(resp) or "Rate limited by server",
                hint="Back off and retry shortly.",
                details={"http_status": status},
            )
        if status >= 500:
            raise RetryableError(
                _response_error_text(resp) or f"Server error (HTTP {status})",
                hint="Transient server failure; retry the request.",
                details={"http_status": status},
            )
        if status >= 400:
            raise server_error(_response_error_text(resp), http_status=status)

        if parsed is not None:
            return parsed
        if not text.strip():
            return {}
        if parse_error is not None:
            raise ProtocolError(
                f"Server returned non-JSON response (HTTP {status})",
                details={"http_status": status, "body": text[:500]},
            )
        return parsed

    def _request_once(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = _UNSET,
        params: dict | None = None,
        timeout: float | None = None,
        bearer: str | None = None,
        raw: bool = False,
        stream: bool = False,
    ) -> Any:
        resp = self._perform_http(
            method,
            path,
            json_body=json_body,
            params=params,
            timeout=timeout,
            bearer=bearer,
            stream=stream,
        )
        return self._decode_response(resp, raw=raw)

    def request(
        self,
        method: str,
        path: str,
        json_body: Any = _UNSET,
        *,
        params: dict | None = None,
        timeout: float | None = None,
        raw: bool = False,
        auth: bool = True,
        retry_auth: bool = True,
        retryable: bool | None = None,
    ) -> Any:
        """Perform an HTTP request against the configured endpoint.

        ``json_body`` omitted means no body; pass ``{}`` for an empty JSON object.
        """
        if auth:
            self._ensure_auth()
        safe = method.upper() in {"GET", "HEAD"}
        if retryable is not None:
            safe = bool(retryable)

        attempts = (self.retries + 1) if safe else 1
        last_exc: Exception | None = None
        for attempt in range(attempts):
            try:
                return self._request_once(
                    method,
                    path,
                    json_body=json_body,
                    params=params,
                    timeout=timeout,
                    bearer=self.access_token if auth else None,
                    raw=raw,
                )
            except AuthError as exc:
                if auth and retry_auth:
                    try:
                        self._reauth()
                    except AdaptixError as reauth_exc:
                        raise exc from reauth_exc
                    return self._request_once(
                        method,
                        path,
                        json_body=json_body,
                        params=params,
                        timeout=timeout,
                        bearer=self.access_token,
                        raw=raw,
                    )
                raise
            except (AdaptixConnectionError, AdaptixTimeoutError, RetryableError) as exc:
                last_exc = exc
                if attempt + 1 >= attempts:
                    raise
                time.sleep(min(2.0, 0.25 * (2 ** attempt)))
            except AdaptixError:
                raise
        if last_exc is not None:
            raise last_exc
        raise ServerError("Request failed without an error")

    # --------------------------------------------------------------- authentication

    def _ensure_auth(self) -> None:
        if self.access_token:
            return
        with self._auth_lock:
            if self.access_token:
                return
            self.login()

    def login(self) -> dict:
        with self._auth_lock:
            body = {"username": self.profile.username, "password": self.profile.password}
            try:
                data = self._request_once("POST", "/login", json_body=body, bearer=None)
            except AuthError as exc:
                raise AuthError(
                    "Login failed",
                    hint="Check --username/--password and the server URL/endpoint.",
                    details=exc.details,
                ) from exc
            if not isinstance(data, dict):
                raise ProtocolError("Unexpected /login response")
            token = data.get("access_token")
            refresh = data.get("refresh_token")
            version = data.get("version")
            if not token or not refresh:
                raise AuthError(
                    "Login failed: server did not return tokens",
                    hint="Check the server endpoint and that the profile allows this operator.",
                )
            if version is not None and str(version) != EXPECTED_VERSION:
                raise VersionMismatchError(
                    f"Version mismatch: server {version}, client {EXPECTED_VERSION}",
                    hint="Use a client version matching the teamserver.",
                    details={"server_version": version, "client_version": EXPECTED_VERSION},
                )
            self.access_token = str(token)
            self.refresh_token = str(refresh)
            self.profile.access_token = self.access_token
            self.profile.refresh_token = self.refresh_token
            self.session.headers["Authorization"] = f"Bearer {self.access_token}"
            return data

    def refresh(self) -> dict:
        with self._auth_lock:
            if not self.refresh_token:
                raise AuthError("No refresh token is available")
            try:
                data = self._request_once(
                    "POST",
                    "/refresh",
                    json_body={},
                    bearer=self.refresh_token,
                )
            except AdaptixError as exc:
                raise AuthError("Token refresh failed", details=exc.details) from exc
            if not isinstance(data, dict) or not data.get("access_token"):
                raise AuthError("Token refresh failed: no access_token returned")
            self.access_token = str(data["access_token"])
            self.profile.access_token = self.access_token
            self.session.headers["Authorization"] = f"Bearer {self.access_token}"
            return data

    def _reauth(self) -> None:
        with self._auth_lock:
            if self.refresh_token:
                try:
                    self.refresh()
                    return
                except AdaptixError:
                    pass
            if self.profile.password:
                self.login()
                return
            raise AuthError(
                "Session is not authenticated and no password/refresh token is available",
                hint="Provide --username/--password or a valid token.",
            )

    def auth_check(self) -> dict:
        version = None
        if self.profile.password:
            data = self.login()
            version = data.get("version")
        else:
            self._ensure_auth()
            self.request("GET", "/agent/list")
        return {
            "ok": True,
            "version": version,
            "username": self.profile.username,
            "url": self.profile.base_url,
        }

    def get_otp(self, otp_type: str, data: dict | None = None) -> str:
        payload = {"type": otp_type, "data": {} if data is None else data}
        resp = self.request("POST", "/otp/generate", payload)
        if not isinstance(resp, dict) or not resp.get("ok"):
            raise ProtocolError("Failed to generate OTP")
        otp = resp.get("message")
        if not isinstance(otp, str) or not otp:
            raise ProtocolError("OTP response did not contain a token")
        return otp

    # ------------------------------------------------------------------ WebSocket

    def connect_ws(
        self,
        *,
        subscriptions: Iterable[str] | None = None,
        console_team_mode: bool | None = None,
        client_type: int = CLIENT_TYPE_CLI,
        timeout: float | None = None,
    ) -> AdaptixWebSocket:
        self._ensure_auth()
        return AdaptixWebSocket.connect(
            self,
            subscriptions=subscriptions,
            console_team_mode=console_team_mode,
            client_type=client_type,
            timeout=timeout,
        )

    def subscribe(self, categories: Iterable[str], console_team_mode: bool | None = None) -> dict:
        body: dict[str, Any] = {"categories": list(categories)}
        if console_team_mode is not None:
            body["console_team_mode"] = bool(console_team_mode)
        return self.request("POST", "/subscribe", body)

    # ------------------------------------------------------------------ Agents

    def list_agents(self) -> list[dict]:
        data = self.request("GET", "/agent/list")
        return data if isinstance(data, list) else []

    def get_agent(self, agent_id: int) -> dict:
        for agent in self.list_agents():
            if _as_int(agent.get("a_id")) == int(agent_id):
                return agent
        raise NotFoundError(
            f"Agent {agent_id} not found",
            hint="Use 'agents list' to find a valid agent ID.",
        )

    def agent_catalog(self) -> list[dict]:
        data = self.request("GET", "/agent/catalog")
        return data if isinstance(data, list) else []

    def build_agent(
        self,
        agent_name: str,
        config: str,
        listeners: list[str],
        *,
        save_to_store: bool = True,
        description: str | None = None,
        timeout: float = 180.0,
        on_log: Callable[[int, str], None] | None = None,
        live: bool = False,
    ) -> dict:
        """Build an agent payload, using the live channel with HTTP fallback."""
        self._ensure_auth()
        logs: list[dict] = []

        def record(status: int, message: str) -> None:
            logs.append({"status": status, "message": message})
            if on_log is not None:
                on_log(status, message)

        if live:
            temp_ws = None
            try:
                # Channel OTPs require a main client connection for the same
                # username. Open a short-lived one when this client has none;
                # an existing GUI/client connection also satisfies the server.
                if getattr(self, "_ws_open", 0) == 0:
                    try:
                        temp_ws = self.connect_ws(
                            subscriptions=["agents_only_active"],
                            timeout=min(10.0, timeout),
                        )
                    except AuthError as exc:
                        if "already connected" not in exc.message.lower():
                            record(2, f"Live log channel unavailable: {exc.message}")
                result = self._build_agent_channel(
                    agent_name,
                    config,
                    listeners,
                    save_to_store=save_to_store,
                    description=description,
                    timeout=timeout,
                    record=record,
                )
                if result is not None:
                    result["logs"] = logs
                    result["source"] = "channel"
                    return result
            except VersionMismatchError:
                raise
            except AdaptixError as exc:
                record(2, f"Live log channel unavailable: {exc.message}")
            finally:
                if temp_ws is not None:
                    temp_ws.close()

        result = self._build_agent_http(
            agent_name,
            config,
            listeners,
            save_to_store=save_to_store,
            description=description,
            timeout=timeout,
        )
        result["logs"] = logs
        result["source"] = "http"
        return result

    def _build_agent_channel(
        self,
        agent_name: str,
        config: str,
        listeners: list[str],
        *,
        save_to_store: bool,
        description: str | None,
        timeout: float,
        record: Callable[[int, str], None],
    ) -> dict | None:
        build_data: dict[str, Any] = {
            "agent_name": agent_name,
            "listeners_name": listeners,
            "save_to_store": save_to_store,
        }
        if description:
            build_data["description"] = description
        otp = self.get_otp("channel_agent_build", build_data)
        ws = open_channel(self, "channel", otp, timeout=min(10.0, timeout))
        try:
            ws.send(config)
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AdaptixTimeoutError(
                        f"Agent build timed out after {timeout}s",
                        hint="Increase --timeout or use --no-live for the HTTP build path.",
                    )
                ws.settimeout(max(0.1, min(5.0, remaining)))
                try:
                    raw = ws.recv()
                except Exception as exc:
                    name = type(exc).__name__
                    if "Timeout" in name:
                        continue
                    return None
                if raw is None or raw == "":
                    return None
                try:
                    msg = decode_ws_payload(raw)
                except ProtocolError:
                    record(0, str(raw))
                    continue
                status = int(msg.get("status", 0))
                if status == 4:
                    filename = str(msg.get("filename") or "")
                    content_b64 = msg.get("content") or ""
                    if not filename or not content_b64:
                        raise ProtocolError("Build channel returned an empty payload")
                    return {
                        "filename": filename,
                        "content": _b64decode_strict(str(content_b64)),
                    }
                message = str(msg.get("message") or "")
                if message:
                    record(status, message)
                elif status == 0:
                    record(0, str(raw))
        finally:
            try:
                ws.close()
            except Exception:
                pass

    def _build_agent_http(
        self,
        agent_name: str,
        config: str,
        listeners: list[str],
        *,
        save_to_store: bool,
        description: str | None,
        timeout: float,
    ) -> dict:
        body: dict[str, Any] = {
            "agent": agent_name,
            "listener_name": listeners,
            "config": config,
            "save_to_store": save_to_store,
        }
        if description:
            body["description"] = description
        resp = self.request("POST", "/agent/generate", body, timeout=timeout)
        if not isinstance(resp, dict) or not resp.get("ok"):
            raise ProtocolError("Unexpected /agent/generate response")
        message = resp.get("message")
        if not isinstance(message, str) or ":" not in message:
            raise ProtocolError("Malformed /agent/generate payload")
        encoded_name, encoded_content = message.split(":", 1)
        filename = _b64decode_strict(encoded_name).decode("utf-8", errors="replace")
        content = _b64decode_strict(encoded_content)
        return {"filename": filename, "content": content}

    def remove_agents(self, agent_ids: list[int]) -> dict:
        return self.request("POST", "/agent/remove", {"agent_id_array": [int(i) for i in agent_ids]})

    def set_agent_tag(self, agent_ids: list[int], tag: str) -> dict:
        return self.request(
            "POST",
            "/agent/set/tag",
            {"agent_id_array": [int(i) for i in agent_ids], "tag": tag},
        )

    def set_agent_mark(self, agent_ids: list[int], mark: str) -> dict:
        return self.request(
            "POST",
            "/agent/set/mark",
            {"agent_id_array": [int(i) for i in agent_ids], "mark": mark},
        )

    def set_agent_color(
        self,
        agent_ids: list[int],
        background: str = "",
        foreground: str = "",
        *,
        reset: bool = False,
    ) -> dict:
        return self.request(
            "POST",
            "/agent/set/color",
            {
                "agent_id_array": [int(i) for i in agent_ids],
                "bc": background,
                "fc": foreground,
                "reset": reset,
            },
        )

    def update_agent(self, agent_id: int, data: dict) -> dict:
        body = dict(data)
        body["agent_id"] = int(agent_id)
        return self.request("POST", "/agent/update/data", body)

    def list_agent_command_groups(self, agent_id: int) -> list[dict]:
        resp = self.request("GET", "/agent/command_group/list", params={"agent_id": int(agent_id)})
        if isinstance(resp, dict) and resp.get("ok") is False:
            raise server_error(str(resp.get("message") or "Failed to list command groups"))
        if isinstance(resp, dict) and "message" in resp:
            msg = resp.get("message")
            if isinstance(msg, list):
                return msg
        if isinstance(resp, list):
            return resp
        return []

    def set_agent_command_group(self, agent_id: int, group: str, enabled: bool) -> dict:
        return self.request(
            "POST",
            "/agent/command_group/set",
            {"agent_id": int(agent_id), "group": group, "enabled": bool(enabled)},
        )

    def agent_console(
        self,
        agent_id: int,
        *,
        after_id: int = 0,
        around_id: int = 0,
        limit: int = 200,
    ) -> dict:
        params: dict[str, Any] = {"agent_id": int(agent_id), "limit": int(limit)}
        if around_id:
            params["around_id"] = int(around_id)
        elif after_id:
            params["after_id"] = int(after_id)
        data = self.request("GET", "/agent/console/list", params=params)
        return data if isinstance(data, dict) else {"items": data, "total": len(data)}

    def agent_console_search(
        self, agent_id: int, query: str, *, limit: int = 50, offset: int = 0
    ) -> dict:
        params: dict[str, Any] = {
            "agent_id": int(agent_id),
            "q": query,
            "limit": int(limit),
            "offset": int(offset),
        }
        data = self.request("GET", "/agent/console/search", params=params)
        return data if isinstance(data, dict) else {"items": data}

    # ------------------------------------------------------------------ Commands

    def execute_command(
        self,
        agent_id: int,
        cmdline: str,
        args: dict | None = None,
        *,
        ui: bool = False,
        hook_id: str = "",
        handler_id: str = "",
        wait_answer: bool = True,
    ) -> dict:
        """Execute an agent command.

        With ``args is None`` the server parses the raw command line. Passing a
        structured args dict uses the same /agent/command/execute path as the
        Qt client (needed for local file arguments).
        """
        if args is None:
            return self.request(
                "POST",
                "/agent/command/raw",
                {"id": int(agent_id), "cmdline": cmdline},
            )
        body = {
            "id": int(agent_id),
            "ui": bool(ui),
            "cmdline": cmdline,
            "data": json.dumps(args, separators=(",", ":")),
            "ax_hook_id": hook_id,
            "ax_handler_id": handler_id,
            "wait_answer": bool(wait_answer),
        }
        return self.request("POST", "/agent/command/execute", body)

    def execute_command_file(self, object_id: int) -> dict:
        return self.request("POST", "/agent/command/file", {"object_id": int(object_id)})

    def command_definitions(self, agent_id: int, *, refresh: bool = False) -> list:
        """Fetch command groups applicable to an agent via a short WS sync."""
        agent_id = int(agent_id)
        if not refresh:
            cached = self._defs_cache.get(agent_id)
            if cached and time.monotonic() - cached[0] < 60.0:
                return cached[1]

        agent = self.get_agent(agent_id)
        agent_name = str(agent.get("a_name") or "")
        agent_os = int(agent.get("a_os") or 0)
        listener_name = str(agent.get("a_listener") or "")
        listener_reg = ""
        if listener_name:
            for listener in self.list_listeners():
                if listener.get("l_name") == listener_name:
                    listener_reg = str(listener.get("l_reg_name") or "")
                    break

        packets: list = []
        with self.connect_ws(subscriptions=["agents_only_active"], timeout=min(15.0, self.timeout)) as ws:
            ws.wait_sync_finish(
                timeout=min(60.0, max(10.0, self.timeout)),
                on_event=packets.append,
            )
        batches = parse_command_batches(packets)
        overrides: dict[str, bool] = {}
        try:
            for item in self.list_agent_command_groups(agent_id):
                name = item.get("name")
                if isinstance(name, str) and name:
                    overrides[name] = bool(item.get("enabled", True))
        except AdaptixError:
            pass
        groups = groups_for_agent(
            batches,
            agent_name=agent_name,
            agent_os=agent_os,
            listener_reg_name=listener_reg,
            enabled_overrides=overrides,
        )
        self._defs_cache[agent_id] = (time.monotonic(), groups)
        return groups

    def command_groups_json(self, agent_id: int, *, refresh: bool = False) -> list[dict]:
        return groups_to_json(self.command_definitions(agent_id, refresh=refresh))

    def command_help(self, agent_id: int, command_name: str | None = None) -> str:
        parser = CommandParser(self.command_definitions(agent_id))
        return parser.help_text(command_name)

    def run_command(
        self,
        agent_id: int,
        cmdline: str,
        *,
        timeout: float = 60.0,
        poll_interval: float = 0.25,
        wait: bool = True,
        mode: str = "auto",
        detect_timeout: float = 2.0,
    ) -> dict:
        """Execute a command and wait for its task result.

        ``mode`` is ``auto`` (raw server parsing with structured fallback for
        local-file args), ``raw``, or ``structured`` (client-side parsing using
        synced command definitions, needed for local file uploads).
        """
        agent_id = int(agent_id)
        cmdline = str(cmdline)
        if mode not in {"auto", "raw", "structured"}:
            raise UsageError("mode must be one of: auto, raw, structured")

        stripped = cmdline.strip()
        if mode != "raw" and (stripped == "help" or stripped.startswith("help ")):
            parts = stripped.split(None, 1)
            name = parts[1].strip() if len(parts) > 1 else None
            text = self.command_help(agent_id, name or None)
            return {
                "ok": True,
                "agent_id": agent_id,
                "cmdline": cmdline,
                "local": True,
                "task_id": None,
                "completed": True,
                "help": text,
            }

        max_task_before = self._latest_task_id(agent_id)
        console_before = self._console_total(agent_id)

        response = None
        structured_used = False

        def run_structured() -> dict:
            groups = self.command_definitions(agent_id)
            parser = CommandParser(groups, upload_file=self.upload_temp_file)
            parsed = parser.parse(cmdline)
            if parsed.get("__help__"):
                return parsed
            return self.execute_command(agent_id, cmdline, args=parsed, wait_answer=True)

        if mode in {"auto", "raw"}:
            try:
                response = self.execute_command(agent_id, cmdline, args=None)
            except AdaptixError as exc:
                if mode == "auto" and _is_file_argument_error(exc):
                    structured_used = True
                    try:
                        response = run_structured()
                    except AuthError as ws_exc:
                        raise UsageError(
                            "Local file arguments need client-side command parsing, "
                            f"but the definitions sync failed: {ws_exc.message}",
                            hint=(
                                "The server returns the raw command line error and the "
                                "client cannot open its WebSocket (possibly the username is "
                                "already connected). Close the other client, use another "
                                "operator account, or store the file in the server payload store."
                            ),
                            details={"raw_error": exc.message, "ws_error": ws_exc.message},
                        ) from exc
                else:
                    raise
        else:
            structured_used = True
            response = run_structured()

        if isinstance(response, dict) and response.get("__help__"):
            return {
                "ok": True,
                "agent_id": agent_id,
                "cmdline": cmdline,
                "local": True,
                "task_id": None,
                "completed": True,
                "help": response.get("text", ""),
            }

        common = {
            "ok": True,
            "agent_id": agent_id,
            "cmdline": cmdline,
            "mode": "structured" if structured_used else mode,
        }

        if not wait:
            task = self._detect_new_task(
                agent_id, cmdline, max_task_before, timeout=min(1.0, timeout), poll_interval=poll_interval
            )
            if task is not None:
                return {**common, "task_id": task.get("a_task_id"), "task": task, "completed": task.get("a_completed")}
            local = self._find_new_console_local(agent_id, cmdline, console_before)
            if local is not None:
                return {**common, "task_id": None, "task": None, "completed": True, "local": True,
                        "message": local.get("a_message", ""), "text": local.get("a_text", "")}
            return {**common, "task_id": None, "task": None, "completed": None, "local": False}

        task = self._detect_new_task(
            agent_id, cmdline, max_task_before, timeout=detect_timeout, poll_interval=poll_interval
        )
        if task is None:
            local = self._find_new_console_local(agent_id, cmdline, console_before)
            if local is not None:
                return {**common, "task_id": None, "task": None, "completed": True, "local": True,
                        "message": local.get("a_message", ""), "text": local.get("a_text", "")}
            return {
                **common,
                "task_id": None,
                "task": None,
                "completed": None,
                "local": False,
                "note": "No task was created (command may have been handled by a pre-hook or locally).",
            }

        task_id = int(task.get("a_task_id") or 0)
        if task.get("a_completed"):
            return _run_result(common, task)
        final = self.wait_task(agent_id, task_id, timeout=timeout, poll_interval=poll_interval)
        return _run_result(common, final)

    # ------------------------------------------------------------------ Tasks

    def list_tasks(
        self,
        *,
        agent_id: int = 0,
        offset: int = 0,
        limit: int = 100,
        filter: str | None = None,
        sort: str | None = None,
        order: str | None = None,
        completed: bool | None = None,
    ) -> dict:
        params: dict[str, Any] = {
            "agent_id": int(agent_id) if agent_id else None,
            "offset": int(offset),
            "limit": int(limit),
            "q": filter,
            "sort": sort,
            "order": order,
        }
        if completed is not None:
            params["completed"] = "true" if completed else "false"
        data = self.request("GET", "/agent/task/list", params=params)
        if isinstance(data, dict):
            data.setdefault("items", [])
            return data
        if isinstance(data, list):
            return {"items": data, "total": len(data), "offset": offset, "limit": limit}
        return {"items": [], "total": 0, "offset": offset, "limit": limit}

    def get_task(self, agent_id: int, task_id: int) -> dict:
        agent_id = int(agent_id)
        task_id = int(task_id)
        offset = 0
        limit = 500
        while True:
            page = self.list_tasks(
                agent_id=agent_id,
                offset=offset,
                limit=limit,
                sort="TaskId",
                order="desc",
            )
            items = page.get("items") or []
            for task in items:
                if _as_int(task.get("a_task_id")) == task_id:
                    return task
            total = int(page.get("total") or 0)
            offset += limit
            if not items or offset >= total:
                break
        raise NotFoundError(
            f"Task {task_id} not found for agent {agent_id}",
            hint="Use 'tasks list --agent-id ID' to see recent task IDs.",
        )

    def wait_task(
        self,
        agent_id: int,
        task_id: int,
        *,
        timeout: float = 60.0,
        poll_interval: float = 0.25,
    ) -> dict:
        deadline = time.monotonic() + timeout
        last_task: dict | None = None
        while True:
            try:
                task = self.get_task(agent_id, task_id)
                last_task = task
                if task.get("a_completed"):
                    return task
            except NotFoundError as exc:
                last_task = last_task or exc.details.get("task")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                details: dict[str, Any] = {"agent_id": int(agent_id), "task_id": int(task_id)}
                if last_task is not None:
                    details["task"] = last_task
                raise AdaptixTimeoutError(
                    f"Timed out waiting for task {task_id} to complete",
                    hint="Call 'tasks get' or 'tasks wait' again with a larger --timeout.",
                    details=details,
                )
            time.sleep(min(poll_interval, remaining))

    def cancel_tasks(self, agent_id: int, task_ids: list[int]) -> dict:
        return self.request(
            "POST",
            "/agent/task/cancel",
            {"agent_id": int(agent_id), "tasks_array": [int(i) for i in task_ids]},
        )

    def delete_tasks(self, agent_id: int, task_ids: list[int]) -> dict:
        return self.request(
            "POST",
            "/agent/task/delete",
            {"agent_id": int(agent_id), "tasks_array": [int(i) for i in task_ids]},
        )

    def hook_task(self, data: dict) -> dict:
        return self.request("POST", "/agent/task/hook", data)

    def save_task(
        self,
        agent_id: int,
        command_line: str,
        message_type: int,
        message: str,
        clear_text: str,
    ) -> dict:
        return self.request(
            "POST",
            "/agent/task/save",
            {
                "agent_id": int(agent_id),
                "command_line": command_line,
                "message_type": int(message_type),
                "message": message,
                "clear_text": clear_text,
            },
        )

    def _latest_task_id(self, agent_id: int) -> int:
        try:
            page = self.list_tasks(
                agent_id=agent_id, limit=1, sort="TaskId", order="desc"
            )
            items = page.get("items") or []
            if items:
                return _as_int(items[0].get("a_task_id"))
        except AdaptixError:
            pass
        return 0

    def _console_total(self, agent_id: int) -> int:
        try:
            page = self.agent_console(agent_id, limit=1)
            return int(page.get("total") or 0)
        except AdaptixError:
            return 0

    def _detect_new_task(
        self,
        agent_id: int,
        cmdline: str,
        max_task_before: int,
        *,
        timeout: float,
        poll_interval: float,
    ) -> dict | None:
        deadline = time.monotonic() + timeout
        while True:
            try:
                page = self.list_tasks(
                    agent_id=agent_id,
                    limit=100,
                    sort="TaskId",
                    order="desc",
                )
                candidates = []
                for task in page.get("items") or []:
                    tid = _as_int(task.get("a_task_id"))
                    if tid <= max_task_before:
                        continue
                    if _as_int(task.get("a_id")) != int(agent_id):
                        continue
                    if str(task.get("a_cmdline") or "") != cmdline:
                        continue
                    client = str(task.get("a_client") or "")
                    if client and self.profile.username and client != self.profile.username:
                        continue
                    candidates.append((tid, task))
                if candidates:
                    candidates.sort(key=lambda item: item[0])
                    return candidates[0][1]
            except AdaptixError:
                pass
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            time.sleep(min(poll_interval, remaining))

    def _find_new_console_local(
        self, agent_id: int, cmdline: str, console_before: int
    ) -> dict | None:
        try:
            page = self.agent_console(agent_id, limit=50)
        except AdaptixError:
            return None
        total = int(page.get("total") or 0)
        if total <= console_before:
            return None
        items = page.get("items") or []
        for pkt in reversed(items):
            if not isinstance(pkt, dict):
                continue
            if int(pkt.get("type") or 0) in _CONSOLE_LOCAL_TYPES and str(
                pkt.get("a_cmdline") or ""
            ) == cmdline:
                return pkt
        return None

    # ------------------------------------------------------------------ Listeners

    def list_listeners(self) -> list[dict]:
        data = self.request("GET", "/listener/list")
        return data if isinstance(data, list) else []

    def listener_catalog(self) -> list[dict]:
        data = self.request("GET", "/listener/catalog")
        return data if isinstance(data, list) else []

    def start_listener(self, name: str, config_type: str, config: str, tags: str = "") -> dict:
        return self.request(
            "POST",
            "/listener/create",
            {"name": name, "type": config_type, "config": config, "tags": tags},
        )

    def edit_listener(self, name: str, config_type: str, config: str, tags: str = "") -> dict:
        return self.request(
            "POST",
            "/listener/edit",
            {"name": name, "type": config_type, "config": config, "tags": tags},
        )

    def stop_listener(self, name: str, config_type: str) -> dict:
        return self.request("POST", "/listener/stop", {"name": name, "type": config_type})

    def pause_listener(self, name: str, config_type: str) -> dict:
        return self.request("POST", "/listener/pause", {"name": name, "type": config_type})

    def resume_listener(self, name: str, config_type: str) -> dict:
        return self.request("POST", "/listener/resume", {"name": name, "type": config_type})

    def listener_connector(self, listener_name: str, data: str) -> dict:
        return self.request(
            "POST",
            "/listener/connector",
            {"listener_name": listener_name, "data": data},
        )

    def set_listener_tags(self, name: str, tags: str) -> dict:
        return self.request("POST", "/listener/tags", {"name": name, "tags": tags})

    # ------------------------------------------------------------------ Groups

    def list_groups(self, scope: str | None = None) -> list[dict]:
        params = {"scope": scope} if scope else None
        data = self.request("GET", "/group/list", params=params)
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            inner = data.get("items")
            if isinstance(inner, list):
                return inner
            msg = data.get("message")
            if isinstance(msg, list):
                return msg
        return []

    def create_group(self, name: str, scope: str, parent_id: int = 0) -> dict:
        return self.request(
            "POST",
            "/group/create",
            {"parent_id": int(parent_id), "name": name, "scope": scope},
        )

    def rename_group(self, group_id: int, name: str) -> dict:
        return self.request("POST", "/group/rename", {"group_id": int(group_id), "name": name})

    def delete_group(self, group_id: int) -> dict:
        return self.request("POST", "/group/delete", {"group_id": int(group_id)})

    def set_group_members(
        self,
        group_id: int,
        *,
        add: list[int] | None = None,
        remove: list[int] | None = None,
    ) -> dict:
        return self.request(
            "POST",
            "/group/members",
            {
                "group_id": int(group_id),
                "add": [int(i) for i in (add or [])],
                "remove": [int(i) for i in (remove or [])],
            },
        )

    def move_group_member(self, agent_id: int, from_group_id: int, to_group_id: int) -> dict:
        return self.request(
            "POST",
            "/group/move_member",
            {
                "agent_id": int(agent_id),
                "from_group_id": int(from_group_id),
                "to_group_id": int(to_group_id),
            },
        )

    def reparent_group(self, group_id: int, new_parent_id: int) -> dict:
        return self.request(
            "POST",
            "/group/reparent",
            {"group_id": int(group_id), "new_parent_id": int(new_parent_id)},
        )

    # ------------------------------------------------------------------ Logs

    def list_logs(
        self,
        *,
        offset: int = 0,
        limit: int = 200,
        before_id: int = 0,
        source: str | None = None,
        category: str | None = None,
        contains: str | None = None,
    ) -> dict:
        params: dict[str, Any] = {
            "limit": int(limit),
            "source": source,
            "category": category,
            "q": contains,
        }
        if before_id:
            params["before_id"] = int(before_id)
        else:
            params["offset"] = int(offset)
        data = self.request("GET", "/logs/list", params=params)
        if isinstance(data, list):
            return {"items": data, "total": len(data), "offset": offset, "limit": limit}
        return data if isinstance(data, dict) else {"items": []}

    # ------------------------------------------------------------------ Chat

    def chat_history(self, *, before_id: int = 0, limit: int = 50) -> dict:
        params: dict[str, Any] = {"limit": int(limit)}
        if before_id:
            params["before_id"] = int(before_id)
        return self.request("GET", "/chat/history", params=params)

    def chat_search(self, query: str, *, before_id: int = 0, limit: int = 50) -> dict:
        params: dict[str, Any] = {"q": query, "limit": int(limit)}
        if before_id:
            params["before_id"] = int(before_id)
        return self.request("GET", "/chat/search", params=params)

    def chat_send(self, message: str, *, reply_to_id: int = 0, reply_to_name: str = "") -> dict:
        return self.request(
            "POST",
            "/chat/send",
            {"message": message, "reply_to_id": int(reply_to_id), "reply_to_name": reply_to_name},
        )

    def chat_edit(self, message_id: int, message: str) -> dict:
        return self.request("POST", f"/chat/{int(message_id)}/edit", {"message": message})

    def chat_delete(self, message_id: int) -> dict:
        return self.request("POST", f"/chat/{int(message_id)}/delete", {})

    def chat_react(self, message_id: int, emoji: str) -> dict:
        return self.request("POST", f"/chat/{int(message_id)}/react", {"emoji": emoji})

    def chat_todo_get(self) -> dict:
        return self.request("GET", "/chat/todo")

    def chat_todo_update(self, content: str) -> dict:
        return self.request("POST", "/chat/todo", {"content": content})

    def chat_clear(self) -> dict:
        return self.request("POST", "/chat/clear", {})

    # ------------------------------------------------------------------ Downloads/uploads

    def list_downloads(
        self,
        *,
        agent_id: int = 0,
        offset: int = 0,
        limit: int = 100,
        filter: str | None = None,
        sort: str | None = None,
        order: str | None = None,
    ) -> dict:
        return self._paged(
            "/download/list",
            agent_id=agent_id,
            offset=offset,
            limit=limit,
            filter=filter,
            sort=sort,
            order=order,
        )

    def list_uploads(
        self,
        *,
        agent_id: int = 0,
        offset: int = 0,
        limit: int = 100,
        filter: str | None = None,
        sort: str | None = None,
        order: str | None = None,
    ) -> dict:
        return self._paged(
            "/upload/list",
            agent_id=agent_id,
            offset=offset,
            limit=limit,
            filter=filter,
            sort=sort,
            order=order,
        )

    def delete_downloads(self, file_ids: list[int]) -> dict:
        return self.request(
            "POST", "/download/delete", {"file_id_array": [int(i) for i in file_ids]}
        )

    def set_download_tag(self, file_ids: list[int], tag: str) -> dict:
        return self.request(
            "POST", "/download/set/tag", {"id_array": [int(i) for i in file_ids], "tag": tag}
        )

    def delete_uploads(self, file_ids: list[int]) -> dict:
        return self.request("POST", "/upload/delete", {"id_array": [int(i) for i in file_ids]})

    def sync_download(self, file_id: int) -> dict:
        return self.request("POST", "/download/sync", {"file_id": int(file_id)})

    # ------------------------------------------------------------------ Files via OTP

    def upload_temp(self, data: bytes | str | os.PathLike, object_id: int | None = None) -> int:
        """Upload bytes or a local file to the server's temp-upload store."""
        self._ensure_auth()
        if object_id is None:
            object_id = random.getrandbits(63) or 1
        object_id = int(object_id)
        otp = self.get_otp("tmp_upload", {"id": object_id})
        url = self._url("/otp/upload/temp")
        close_file = None
        try:
            if isinstance(data, (str, os.PathLike)):
                fh = open(os.fspath(data), "rb")
                close_file = fh
                body = fh
            else:
                body = bytes(data)
            resp = self.session.post(
                url,
                params={"otp": otp},
                files={"file": ("command", body)},
                timeout=max(self.timeout, 30.0),
                verify=self.session.verify,
            )
        except OSError as exc:
            raise UsageError(f"Failed to read upload source: {exc}")
        except RequestException as exc:
            raise AdaptixConnectionError(f"Upload failed: {exc}") from exc
        finally:
            if close_file is not None:
                close_file.close()
        if resp.status_code != 200:
            raise server_error(
                resp.text.strip() or f"Upload failed (HTTP {resp.status_code})",
                http_status=resp.status_code,
            )
        return object_id

    def upload_temp_file(self, path: str) -> int:
        return self.upload_temp(path)

    def download_file(
        self,
        file_id: int,
        dest: str | os.PathLike | None = None,
    ) -> dict:
        """Download a completed agent download via OTP streaming.

        If ``dest`` is None the content is returned in memory. Otherwise the
        file is written to ``dest``.
        """
        self._ensure_auth()
        otp = self.get_otp("download", {"id": int(file_id)})
        url = self._url("/otp/download/sync")
        try:
            resp = self.session.get(
                url,
                params={"otp": otp},
                timeout=max(self.timeout, 60.0),
                stream=True,
            )
        except RequestException as exc:
            raise AdaptixConnectionError(f"Download failed: {exc}") from exc
        try:
            if resp.status_code != 200:
                raise server_error(
                    resp.text.strip() or f"Download failed (HTTP {resp.status_code})",
                    http_status=resp.status_code,
                )
            filename = _parse_content_disposition(resp.headers.get("Content-Disposition"))
            chunks: list[bytes] = []
            size = 0
            if dest is None:
                for chunk in resp.iter_content(chunk_size=65536):
                    if chunk:
                        chunks.append(chunk)
                        size += len(chunk)
                content = b"".join(chunks)
                return {
                    "ok": True,
                    "file_id": int(file_id),
                    "filename": filename,
                    "content": content,
                    "size": size,
                }
            path = Path(os.fspath(dest)).expanduser()
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".part")
            try:
                with open(tmp, "wb") as fh:
                    for chunk in resp.iter_content(chunk_size=65536):
                        if chunk:
                            fh.write(chunk)
                            size += len(chunk)
                os.replace(tmp, path)
            except Exception:
                try:
                    tmp.unlink()
                except OSError:
                    pass
                raise
            return {
                "ok": True,
                "file_id": int(file_id),
                "filename": filename,
                "path": str(path),
                "size": size,
            }
        finally:
            resp.close()

    # ------------------------------------------------------------------ Payloads

    def list_payloads(
        self,
        *,
        show_hidden: bool = False,
        offset: int = 0,
        limit: int = 100,
        filter: str | None = None,
        sort: str | None = None,
        order: str | None = None,
    ) -> dict:
        params: dict[str, Any] = {
            "show_hidden": "1" if show_hidden else "0",
            "offset": int(offset),
            "limit": int(limit),
            "q": filter,
            "sort": sort,
            "order": order,
        }
        data = self.request("GET", "/payload/list", params=params)
        return data if isinstance(data, dict) else {"items": data, "total": len(data)}

    def payload_sync(self) -> dict:
        data = self.request("GET", "/payload/sync")
        return data if isinstance(data, dict) else {"items": data, "total": len(data)}

    def get_payload(self, payload_id: int) -> dict:
        data = self.request("POST", "/payload/get", {"payload_id": int(payload_id)})
        if isinstance(data, dict) and isinstance(data.get("payload"), dict):
            return data["payload"]
        if isinstance(data, dict):
            return data
        raise ProtocolError("Unexpected /payload/get response")

    def download_payload(self, payload_id: int) -> dict:
        data = self.request(
            "POST", "/payload/download", {"payload_id": int(payload_id)}, timeout=max(self.timeout, 60.0)
        )
        if not isinstance(data, dict):
            raise ProtocolError("Unexpected /payload/download response")
        filename = str(data.get("filename") or f"payload_{payload_id}")
        content = _b64decode_strict(str(data.get("content") or ""))
        return {"filename": filename, "content": content}

    def hide_payloads(self, ids: list[int], hidden: bool) -> dict:
        return self.request(
            "POST", "/payload/hide", {"id_array": [int(i) for i in ids], "hidden": bool(hidden)}
        )

    def set_payload_color(
        self,
        ids: list[int],
        background: str = "",
        foreground: str = "",
        *,
        reset: bool = False,
    ) -> dict:
        return self.request(
            "POST",
            "/payload/set_color",
            {
                "id_array": [int(i) for i in ids],
                "background": background,
                "foreground": foreground,
                "reset": reset,
            },
        )

    def set_payload_tag(self, ids: list[int], tag: str) -> dict:
        return self.request(
            "POST", "/payload/set/tag", {"id_array": [int(i) for i in ids], "tag": tag}
        )

    def update_payload(
        self,
        payload_id: int,
        *,
        name: str = "",
        notes: str = "",
        artifact: str = "",
        arch: str = "",
        hidden: bool = False,
    ) -> dict:
        return self.request(
            "POST",
            "/payload/update",
            {
                "payload_id": int(payload_id),
                "name": name,
                "notes": notes,
                "artifact": artifact,
                "arch": arch,
                "hidden": bool(hidden),
            },
        )

    def remove_payloads(self, ids: list[int], *, hard: bool = False) -> dict:
        return self.request(
            "POST", "/payload/remove", {"id_array": [int(i) for i in ids], "hard": bool(hard)}
        )

    def import_payload(
        self,
        *,
        name: str,
        agent_type: str,
        artifact: str,
        arch: str,
        listeners: list[str],
        content: bytes,
        config: str = "",
    ) -> dict:
        return self.request(
            "POST",
            "/payload/import",
            {
                "name": name,
                "agent_type": agent_type,
                "artifact": artifact,
                "arch": arch,
                "listeners": list(listeners),
                "content": base64.b64encode(content).decode("ascii"),
                "config": config,
            },
            timeout=max(self.timeout, 60.0),
        )

    # ------------------------------------------------------------------ Screenshots

    def list_screenshots(
        self,
        *,
        offset: int = 0,
        limit: int = 100,
        filter: str | None = None,
        sort: str | None = None,
        order: str | None = None,
    ) -> dict:
        params: dict[str, Any] = {
            "offset": int(offset),
            "limit": int(limit),
            "q": filter,
            "sort": sort,
            "order": order,
        }
        data = self.request("GET", "/screen/list", params=params)
        return data if isinstance(data, dict) else {"items": data, "total": len(data)}

    def get_screenshot_image(self, screen_id: int) -> bytes:
        try:
            data = self.request(
                "GET", "/screen/image", params={"screen_id": int(screen_id)}, raw=True
            )
        except AdaptixError as exc:
            if exc.kind == "not_found":
                raise
            raise
        if isinstance(data, bytes):
            return data
        if isinstance(data, str):
            return data.encode()
        raise ProtocolError("Unexpected screenshot response")

    def set_screenshot_note(self, screen_ids: list[int], note: str) -> dict:
        return self.request(
            "POST",
            "/screen/setnote",
            {"screen_id_array": [int(i) for i in screen_ids], "note": note},
        )

    def remove_screenshots(self, screen_ids: list[int]) -> dict:
        return self.request(
            "POST", "/screen/remove", {"screen_id_array": [int(i) for i in screen_ids]}
        )

    # ------------------------------------------------------------------ Credentials

    def list_creds(
        self,
        *,
        agent_id: int = 0,
        offset: int = 0,
        limit: int = 100,
        filter: str | None = None,
        sort: str | None = None,
        order: str | None = None,
    ) -> dict:
        return self._paged(
            "/creds/list",
            agent_id=agent_id,
            offset=offset,
            limit=limit,
            filter=filter,
            sort=sort,
            order=order,
        )

    def add_creds(self, creds: list[dict]) -> dict:
        return self.request("POST", "/creds/add", {"creds": creds})

    def edit_cred(
        self,
        cred_id: int,
        *,
        username: str = "",
        password: str = "",
        realm: str = "",
        type: str = "",
        tag: str = "",
        storage: str = "",
        host: str = "",
    ) -> dict:
        return self.request(
            "POST",
            "/creds/edit",
            {
                "cred_id": int(cred_id),
                "username": username,
                "password": password,
                "realm": realm,
                "type": type,
                "tag": tag,
                "storage": storage,
                "host": host,
            },
        )

    def remove_creds(self, cred_ids: list[int]) -> dict:
        return self.request(
            "POST", "/creds/remove", {"cred_id_array": [int(i) for i in cred_ids]}
        )

    def set_cred_tag(self, cred_ids: list[int], tag: str) -> dict:
        return self.request(
            "POST", "/creds/set/tag", {"id_array": [int(i) for i in cred_ids], "tag": tag}
        )

    # ------------------------------------------------------------------ Targets

    def list_targets(
        self,
        *,
        offset: int = 0,
        limit: int = 100,
        filter: str | None = None,
        sort: str | None = None,
        order: str | None = None,
    ) -> dict:
        return self._paged(
            "/targets/list",
            offset=offset,
            limit=limit,
            filter=filter,
            sort=sort,
            order=order,
        )

    def add_targets(self, targets: list[dict]) -> dict:
        return self.request("POST", "/targets/add", {"targets": targets})

    def edit_target(
        self,
        target_id: int,
        *,
        computer: str = "",
        domain: str = "",
        address: str = "",
        os: int = 0,
        os_desk: str = "",
        tag: str = "",
        info: str = "",
        alive: bool = False,
    ) -> dict:
        return self.request(
            "POST",
            "/targets/edit",
            {
                "t_target_id": int(target_id),
                "t_computer": computer,
                "t_domain": domain,
                "t_address": address,
                "t_os": int(os),
                "t_os_desk": os_desk,
                "t_tag": tag,
                "t_info": info,
                "t_alive": bool(alive),
            },
        )

    def remove_targets(self, target_ids: list[int]) -> dict:
        return self.request(
            "POST", "/targets/remove", {"target_id_array": [int(i) for i in target_ids]}
        )

    def set_target_tag(self, target_ids: list[int], tag: str) -> dict:
        return self.request(
            "POST", "/targets/set/tag", {"id_array": [int(i) for i in target_ids], "tag": tag}
        )

    # ------------------------------------------------------------------ Tunnels

    def list_tunnels(self) -> list[dict]:
        data = self.request("GET", "/tunnel/list")
        return data if isinstance(data, list) else []

    def start_socks5(
        self,
        agent_id: int,
        *,
        l_host: str,
        l_port: int,
        listen: bool = False,
        desc: str = "",
        use_auth: bool = False,
        username: str = "",
        password: str = "",
    ) -> dict:
        return self.request(
            "POST",
            "/tunnel/start/socks5",
            {
                "agent_id": int(agent_id),
                "listen": bool(listen),
                "desc": desc,
                "l_host": l_host,
                "l_port": int(l_port),
                "use_auth": bool(use_auth),
                "username": username,
                "password": password,
            },
        )

    def start_socks4(
        self,
        agent_id: int,
        *,
        l_host: str,
        l_port: int,
        listen: bool = False,
        desc: str = "",
    ) -> dict:
        return self.request(
            "POST",
            "/tunnel/start/socks4",
            {
                "agent_id": int(agent_id),
                "listen": bool(listen),
                "desc": desc,
                "l_host": l_host,
                "l_port": int(l_port),
            },
        )

    def start_lportfwd(
        self,
        agent_id: int,
        *,
        l_host: str,
        l_port: int,
        t_host: str,
        t_port: int,
        listen: bool = False,
        desc: str = "",
    ) -> dict:
        return self.request(
            "POST",
            "/tunnel/start/lportfwd",
            {
                "agent_id": int(agent_id),
                "listen": bool(listen),
                "desc": desc,
                "l_host": l_host,
                "l_port": int(l_port),
                "t_host": t_host,
                "t_port": int(t_port),
            },
        )

    def start_rportfwd(
        self,
        agent_id: int,
        *,
        port: int,
        t_host: str,
        t_port: int,
        listen: bool = False,
        desc: str = "",
    ) -> dict:
        return self.request(
            "POST",
            "/tunnel/start/rportfwd",
            {
                "agent_id": int(agent_id),
                "listen": bool(listen),
                "desc": desc,
                "port": int(port),
                "t_host": t_host,
                "t_port": int(t_port),
            },
        )

    def stop_tunnel(self, tunnel_id: int) -> dict:
        return self.request("POST", "/tunnel/stop", {"p_tunnel_id": int(tunnel_id)})

    def pause_tunnel(self, tunnel_id: int) -> dict:
        return self.request("POST", "/tunnel/pause", {"p_tunnel_id": int(tunnel_id)})

    def resume_tunnel(self, tunnel_id: int) -> dict:
        return self.request("POST", "/tunnel/resume", {"p_tunnel_id": int(tunnel_id)})

    def set_tunnel_info(self, tunnel_id: int, info: str) -> dict:
        return self.request(
            "POST", "/tunnel/set/info", {"p_tunnel_id": int(tunnel_id), "p_info": info}
        )

    def tunnel_channel_nack(self, tunnel_id: int, channel_id: int) -> dict:
        return self.request(
            "POST",
            "/tunnel/channel/nack",
            {"p_tunnel_id": int(tunnel_id), "p_channel_id": int(channel_id)},
        )

    # ------------------------------------------------------------------ Services/plugins

    def list_services(self) -> dict:
        return self.request("GET", "/service/list")

    def service_catalog(self, name: str | None = None) -> Any:
        if name:
            return self.request("GET", f"/service/catalog/{name}")
        return self.request("GET", "/service/catalog")

    def call_service(self, service: str, command: str, args: str = "") -> dict:
        return self.request(
            "POST",
            "/plugin/service/call",
            {"service": service, "command": command, "args": args},
        )

    def call_service_wait(
        self, service: str, command: str, args: str = "", *, timeout_ms: int = 30000
    ) -> dict:
        timeout = timeout_ms / 1000.0 + 5.0 if timeout_ms > 0 else self.timeout
        return self.request(
            "POST",
            "/plugin/service/call_wait",
            {"service": service, "command": command, "args": args, "timeout_ms": int(timeout_ms)},
            timeout=timeout,
        )

    def call_plugin_agent(self, agent_id: int, command: str, args: str = "") -> dict:
        return self.request(
            "POST",
            "/plugin/agent/call",
            {"agent_id": int(agent_id), "command": command, "args": args},
        )

    def call_plugin_listener(self, listener: str, command: str, args: str = "") -> dict:
        return self.request(
            "POST",
            "/plugin/listener/call",
            {"listener": listener, "command": command, "args": args},
        )

    # ------------------------------------------------------------------ Events

    def list_event_types(self) -> Any:
        return self.request("GET", "/events/types")

    def list_event_handlers(
        self,
        *,
        offset: int = 0,
        limit: int = 50,
        q: str | None = None,
        event: str | None = None,
        source: str | None = None,
        group: str | None = None,
        enabled: str | None = None,
    ) -> dict:
        params: dict[str, Any] = {
            "offset": int(offset),
            "limit": int(limit),
            "q": q,
            "event": event,
            "source": source,
            "group": group,
            "enabled": enabled,
        }
        data = self.request("GET", "/events/handlers", params=params)
        return data if isinstance(data, dict) else {"items": data, "total": len(data)}

    def list_all_event_handlers(self) -> Any:
        return self.request("POST", "/events/handlers/list", {})

    def get_event_handler(self, handler_id: str) -> Any:
        return self.request("POST", "/events/handlers/get", {"id": handler_id})

    def register_event_handler(self, body: dict) -> Any:
        return self.request("POST", "/events/handlers/register", body)

    def enable_event_handler(self, handler_id: str) -> dict:
        return self.request("POST", "/events/handlers/enable", {"id": handler_id})

    def disable_event_handler(self, handler_id: str) -> dict:
        return self.request("POST", "/events/handlers/disable", {"id": handler_id})

    def remove_event_handler(self, handler_id: str) -> dict:
        return self.request("POST", "/events/handlers/remove", {"id": handler_id})

    def mute_event(self, event_type: str) -> dict:
        return self.request("POST", "/events/mute", {"event": event_type})

    def unmute_event(self, event_type: str) -> dict:
        return self.request("POST", "/events/unmute", {"event": event_type})

    def event_mutes(self) -> Any:
        return self.request("POST", "/events/mutes", {})

    def emit_event(self, event_type: str, text: str, source: str | None = None) -> dict:
        body: dict[str, Any] = {"event": event_type, "text": text}
        if source:
            body["source"] = source
        return self.request("POST", "/events/emit", body)

    # ------------------------------------------------------------------ internal helpers

    def _paged(
        self,
        path: str,
        *,
        agent_id: int = 0,
        offset: int = 0,
        limit: int = 100,
        filter: str | None = None,
        sort: str | None = None,
        order: str | None = None,
    ) -> dict:
        params: dict[str, Any] = {
            "agent_id": int(agent_id) if agent_id else None,
            "offset": int(offset),
            "limit": int(limit),
            "q": filter,
            "sort": sort,
            "order": order,
        }
        data = self.request("GET", path, params=params)
        if isinstance(data, dict):
            data.setdefault("items", [])
            return data
        if isinstance(data, list):
            return {"items": data, "total": len(data), "offset": offset, "limit": limit}
        return {"items": [], "total": 0, "offset": offset, "limit": limit}

    def close(self) -> None:
        self.session.close()


# ------------------------------------------------------------------ module helpers


def _as_int(value: Any, default: int = 0) -> int:
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return default


def _response_error_text(resp: requests.Response) -> str:
    try:
        parsed = resp.json()
    except Exception:
        parsed = None
    if isinstance(parsed, dict):
        for key in ("message", "error"):
            value = parsed.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    text = (resp.text or "").strip()
    if "AdaptixC2 404" in text:
        return "Server returned its 404 page (invalid credentials, token, or endpoint)"
    if len(text) > 500:
        text = text[:500] + "..."
    return text or f"HTTP {resp.status_code}"


def _is_file_argument_error(exc: AdaptixError) -> bool:
    msg = exc.message.lower()
    return any(
        marker in msg
        for marker in (
            "cannot read file",
            "missing required file argument",
            "file arg error",
            "file not found",
        )
    )


def _run_result(common: dict, task: dict) -> dict:
    return {
        **common,
        "task_id": task.get("a_task_id"),
        "task": task,
        "completed": bool(task.get("a_completed")),
        "message": task.get("a_message", ""),
        "message_type": task.get("a_msg_type"),
        "output": task.get("a_text", ""),
    }
