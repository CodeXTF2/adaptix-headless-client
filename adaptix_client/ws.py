"""WebSocket transport for the Adaptix client channel."""

from __future__ import annotations

import json
import ssl
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable
from urllib.parse import urlencode

try:  # pragma: no cover - import error is reported through ConfigError at runtime
    import websocket
    from websocket import (
        WebSocketBadStatusException,
        WebSocketConnectionClosedException,
        WebSocketException,
        WebSocketTimeoutException,
    )
except ImportError:  # pragma: no cover
    websocket = None  # type: ignore[assignment]
    WebSocketBadStatusException = Exception  # type: ignore[misc,assignment]
    WebSocketConnectionClosedException = Exception  # type: ignore[misc,assignment]
    WebSocketException = Exception  # type: ignore[misc,assignment]
    WebSocketTimeoutException = Exception  # type: ignore[misc,assignment]

from .constants import (
    TYPE_SYNC_BATCH,
    TYPE_SYNC_CATEGORY_BATCH,
    TYPE_SYNC_FINISH,
    TYPE_SYNC_START,
    category_for_type,
)
from .errors import (
    AdaptixConnectionError,
    AdaptixError,
    AdaptixTimeoutError,
    AuthError,
    ProtocolError,
)


@dataclass
class SyncEvent:
    """One decoded packet from the sync/event stream."""

    category: str | None
    packet: dict

    @property
    def type(self) -> int | None:
        value = self.packet.get("type")
        return value if isinstance(value, int) else None


def _sslopt(profile) -> dict:
    verify = bool(profile.verify_tls or profile.ca_cert)
    if not verify:
        return {"cert_reqs": ssl.CERT_NONE, "check_hostname": False}
    opts: dict[str, Any] = {"cert_reqs": ssl.CERT_REQUIRED}
    if profile.ca_cert:
        opts["ca_certs"] = profile.ca_cert
    return opts


def require_websocket_lib() -> None:
    if websocket is None:
        raise AdaptixError(
            "websocket-client is not installed",
            kind="config",
            hint="Install dependencies with: pip install -r requirements.txt",
        )


def open_channel(client, path: str, otp: str, timeout: float | None = None):
    """Open a wss channel with an OTP query parameter."""
    require_websocket_lib()
    url = client.profile.ws_url(path, urlencode({"otp": otp}))
    wait = client.profile.timeout if timeout is None else timeout
    try:
        ws = websocket.create_connection(
            url,
            timeout=wait,
            sslopt=_sslopt(client.profile),
            enable_multithread=True,
        )
    except WebSocketBadStatusException as exc:
        status = getattr(exc, "status_code", None)
        body = ""
        raw_body = getattr(exc, "resp_body", None)
        if isinstance(raw_body, bytes):
            body = raw_body.decode("utf-8", errors="replace").strip()
        elif isinstance(raw_body, str):
            body = raw_body.strip()
        if status == 511:
            lower = body.lower()
            if "not connected" in lower:
                raise AuthError(
                    "The server rejected the WebSocket channel because no main client "
                    "connection exists for this username",
                    hint=(
                        "Channel OTPs require an active main /connect WebSocket for the "
                        "same operator. Use the HTTP endpoint path or keep a client connected."
                    ),
                    details={"http_status": status, "response": body},
                )
            if "already connected" in lower or not body:
                raise AuthError(
                    "User already connected",
                    hint=(
                        "The server allows one WebSocket per username. Close the other "
                        "client or use a separate operator account."
                    ),
                    details={"http_status": status, "response": body},
                )
            raise AuthError(
                f"WebSocket authentication failed (HTTP 511): {body}",
                details={"http_status": status, "response": body},
            )
        raise AdaptixConnectionError(
            f"WebSocket handshake failed (HTTP {status})",
            hint="Verify the server URL, endpoint, TLS settings and OTP.",
            details={"http_status": status, "response": body},
        )
    except (WebSocketException, OSError, ssl.SSLError) as exc:
        raise AdaptixConnectionError(
            f"WebSocket connection failed: {exc}",
            hint="Verify the server is reachable and check --verify-tls/--ca-cert.",
        )
    return ws


def decode_ws_payload(data: Any) -> dict:
    if isinstance(data, bytes):
        try:
            data = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ProtocolError(f"Invalid UTF-8 in WebSocket message: {exc}")
    if isinstance(data, str):
        text = data.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ProtocolError(f"Invalid JSON in WebSocket message: {exc}")
    else:
        parsed = data
    if not isinstance(parsed, dict):
        raise ProtocolError("WebSocket message is not a JSON object")
    return parsed


class AdaptixWebSocket:
    """Main client WebSocket: receives sync batches and realtime events."""

    def __init__(
        self,
        client,
        ws,
        *,
        subscriptions: list[str],
        console_team_mode: bool,
        username: str,
    ):
        self.client = client
        self.ws = ws
        self.subscriptions = list(subscriptions)
        self.console_team_mode = console_team_mode
        self.username = username
        self._closed = False
        self._last_ping = time.monotonic()

    @classmethod
    def connect(
        cls,
        client,
        *,
        subscriptions: Iterable[str] | None = None,
        console_team_mode: bool | None = None,
        client_type: int = 3,
        timeout: float | None = None,
    ) -> "AdaptixWebSocket":
        profile = client.profile
        subs = list(profile.subscriptions if subscriptions is None else subscriptions)
        team_mode = (
            profile.console_team_mode if console_team_mode is None else bool(console_team_mode)
        )
        otp_data = {
            "client_type": client_type,
            "console_team_mode": team_mode,
            "subscriptions": subs,
        }
        ws = None
        # The server unregisters a closed WebSocket asynchronously. A new
        # one-shot process can briefly see HTTP 511 for its predecessor; retry
        # with a fresh OTP (the first OTP is consumed by the rejected attempt).
        for attempt in range(5):
            otp = client.get_otp("connect", otp_data)
            try:
                ws = open_channel(client, "connect", otp, timeout=timeout)
                break
            except AuthError as exc:
                stale = exc.details.get("http_status") == 511 and "already connected" in exc.message.lower()
                if stale and attempt < 4:
                    time.sleep(0.15 * (attempt + 1))
                    continue
                raise
        if ws is None:  # pragma: no cover - loop always returns or raises
            raise AuthError("Failed to open WebSocket connection")
        instance = cls(
            client,
            ws,
            subscriptions=subs,
            console_team_mode=team_mode,
            username=profile.username,
        )
        client._ws_open = getattr(client, "_ws_open", 0) + 1
        return instance

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.ws.close()
        except Exception:
            pass
        try:
            self.client._ws_open = max(0, getattr(self.client, "_ws_open", 1) - 1)
        except Exception:
            pass

    def __enter__(self) -> "AdaptixWebSocket":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def _recv_json(self, timeout: float | None = None) -> dict:
        if self._closed:
            raise AdaptixConnectionError("WebSocket is closed")
        deadline = None if timeout is None else time.monotonic() + timeout
        ping_every = 15.0
        while True:
            now = time.monotonic()
            if deadline is not None and now >= deadline:
                raise AdaptixTimeoutError(
                    "Timed out waiting for WebSocket message",
                    hint="Increase --timeout or check whether the server is still running.",
                )
            slice_timeout = 1.0
            if deadline is not None:
                slice_timeout = max(0.05, min(slice_timeout, deadline - now))
            self.ws.settimeout(slice_timeout)
            try:
                data = self.ws.recv()
            except WebSocketTimeoutException:
                if time.monotonic() - self._last_ping >= ping_every:
                    self._last_ping = time.monotonic()
                    try:
                        self.ws.ping()
                    except Exception:
                        pass
                continue
            except WebSocketConnectionClosedException as exc:
                self._closed = True
                raise AdaptixConnectionError(f"WebSocket closed by server: {exc}")
            except (WebSocketException, OSError, ssl.SSLError) as exc:
                self._closed = True
                raise AdaptixConnectionError(f"WebSocket receive failed: {exc}")
            if data is None:
                self._closed = True
                raise AdaptixConnectionError("WebSocket closed by server")
            if data == "":
                continue
            return decode_ws_payload(data)

    def recv_event(self, timeout: float | None = None) -> SyncEvent:
        """Read the next logical packet (unpacking sync batches)."""
        msg = self._recv_json(timeout=timeout)
        ptype = msg.get("type")
        if ptype == TYPE_SYNC_CATEGORY_BATCH:
            category = msg.get("category")
            packets = msg.get("packets") or []
            if not packets:
                return SyncEvent(category, msg)
            # Return the first inner packet and stash the rest for subsequent calls.
            for item in packets[1:]:
                if isinstance(item, dict):
                    self._pending.append(SyncEvent(category, item))
            first = packets[0]
            return SyncEvent(category, first if isinstance(first, dict) else {"value": first})
        if ptype == TYPE_SYNC_BATCH:
            packets = msg.get("packets") or []
            if not packets:
                return SyncEvent("sync", msg)
            for item in packets[1:]:
                if isinstance(item, dict):
                    self._pending.append(
                        SyncEvent(category_for_type(item.get("type"), "misc"), item)
                    )
            first = packets[0]
            if isinstance(first, dict):
                return SyncEvent(category_for_type(first.get("type"), "misc"), first)
            return SyncEvent("sync", {"value": first})
        return SyncEvent(category_for_type(ptype), msg)

    # Lazily allocated queue for unpacked batch packets.
    @property
    def _pending(self) -> list[SyncEvent]:
        pending = getattr(self, "_pending_events", None)
        if pending is None:
            pending = []
            self._pending_events = pending
        return pending

    def recv(self, timeout: float | None = None) -> SyncEvent:
        pending = self._pending
        if pending:
            return pending.pop(0)
        return self.recv_event(timeout=timeout)

    def request_sync(self) -> dict:
        return self.client.request("POST", "/sync", {}, auth=True, retry_auth=False)

    def subscribe(self, categories: Iterable[str], console_team_mode: bool | None = None) -> dict:
        body: dict[str, Any] = {"categories": list(categories)}
        if console_team_mode is not None:
            body["console_team_mode"] = bool(console_team_mode)
        return self.client.request("POST", "/subscribe", body, auth=True)

    def wait_sync_finish(
        self,
        timeout: float = 60.0,
        *,
        on_event: Callable[[SyncEvent], None] | None = None,
        request: bool = True,
    ) -> int:
        """Trigger /sync and consume packets until TYPE_SYNC_FINISH."""
        if request:
            self.request_sync()
        deadline = time.monotonic() + timeout
        count = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AdaptixTimeoutError(
                    "Timed out waiting for initial sync to finish",
                    hint="Increase --timeout when histories are large.",
                )
            event = self.recv(timeout=remaining)
            count += 1
            if on_event is not None:
                on_event(event)
            if event.type == TYPE_SYNC_FINISH:
                return count

    def sync_events(
        self,
        timeout: float = 60.0,
        *,
        include_start_finish: bool = False,
        request: bool = True,
    ) -> list[SyncEvent]:
        events: list[SyncEvent] = []

        def collect(event: SyncEvent) -> None:
            if include_start_finish or event.type not in (TYPE_SYNC_START, TYPE_SYNC_FINISH):
                events.append(event)

        self.wait_sync_finish(timeout, on_event=collect, request=request)
        return events

    def stream(
        self,
        *,
        timeout: float | None = None,
        count: int | None = None,
        category: str | None = None,
        packet_type: int | None = None,
        agent_id: int | None = None,
    ):
        """Yield realtime events with optional filters until count/timeout/EOF."""
        deadline = None if timeout is None else time.monotonic() + timeout
        emitted = 0
        while count is None or emitted < count:
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                return
            try:
                event = self.recv(timeout=remaining)
            except AdaptixTimeoutError:
                return
            if event.type in (TYPE_SYNC_START, TYPE_SYNC_FINISH):
                continue
            if category is not None and event.category != category:
                continue
            if packet_type is not None and event.type != packet_type:
                continue
            if agent_id is not None:
                pkt = event.packet
                ids = {
                    pkt.get("a_id"),
                    pkt.get("a_agent_id"),
                    pkt.get("agent_id"),
                }
                if agent_id not in ids:
                    continue
            emitted += 1
            yield event


def connect_websocket(
    client,
    *,
    subscriptions: Iterable[str] | None = None,
    console_team_mode: bool | None = None,
    client_type: int = 3,
    timeout: float | None = None,
) -> AdaptixWebSocket:
    return AdaptixWebSocket.connect(
        client,
        subscriptions=subscriptions,
        console_team_mode=console_team_mode,
        client_type=client_type,
        timeout=timeout,
    )
