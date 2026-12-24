"""Headless Python client for Adaptix v2."""

from .client import AdaptixClient
from .config import Profile, load_profile
from .errors import (
    AdaptixConnectionError,
    AdaptixError,
    AdaptixTimeoutError,
    AuthError,
    ConfigError,
    NotFoundError,
    ProtocolError,
    ServerError,
    UsageError,
    VersionMismatchError,
)
from .ws import AdaptixWebSocket, SyncEvent

__all__ = [
    "AdaptixClient",
    "AdaptixWebSocket",
    "SyncEvent",
    "Profile",
    "load_profile",
    "AdaptixError",
    "AdaptixConnectionError",
    "AdaptixTimeoutError",
    "AuthError",
    "ConfigError",
    "NotFoundError",
    "ProtocolError",
    "ServerError",
    "UsageError",
    "VersionMismatchError",
]

__version__ = "0.1.0"
