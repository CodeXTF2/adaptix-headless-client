"""Protocol constants mirrored from the Adaptix v2 server and Qt client."""

EXPECTED_VERSION = "v2.0"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = "4321"
DEFAULT_ENDPOINT = "/endpoint"

# Default WebSocket subscriptions used by the Qt client when a profile has none.
DEFAULT_SUBSCRIPTIONS = [
    "chat_history",
    "chat_realtime",
    "chat_todo",
    "downloads_history",
    "downloads_realtime",
    "screenshot_history",
    "screenshot_realtime",
    "credentials_history",
    "credentials_realtime",
    "targets_history",
    "targets_realtime",
    "notifications",
    "tunnels",
    "agents_only_active",
    "console_history",
    "tasks_history",
    "tasks_manager",
]

# Client types understood by the connector.
CLIENT_TYPE_UI = 1
CLIENT_TYPE_WEB = 2
CLIENT_TYPE_CLI = 3

# Sync packet types (AdaptixServer/core/server/ts_syncpacket.go).
SP_TYPE_NOTIFICATION = 0x13

TYPE_SYNC_START = 0x11
TYPE_SYNC_FINISH = 0x12
TYPE_SYNC_BATCH = 0x14
TYPE_SYNC_CATEGORY_BATCH = 0x15
TYPE_LOG_BATCH = 0x16

TYPE_CHAT_MESSAGE = 0x18
TYPE_CHAT_EDIT = 0x19
TYPE_CHAT_DELETE = 0x1A
TYPE_CHAT_REACTION = 0x1B
TYPE_CHAT_TODO = 0x1C
TYPE_CHAT_SEARCH_RESULT = 0x20

TYPE_PLUGIN_SERVICE_DATA = 0x1D
TYPE_PLUGIN_AGENT_DATA = 0x1E
TYPE_PLUGIN_LISTENER_DATA = 0x1F

TYPE_LISTENER_REG = 0x21
TYPE_AGENT_REG = 0x22
TYPE_SERVICE_REG = 0x23

TYPE_LISTENER_START = 0x31
TYPE_LISTENER_EDIT = 0x32
TYPE_LISTENER_STOP = 0x33

TYPE_AGENT_NEW = 0x41
TYPE_AGENT_UPDATE = 0x42
TYPE_AGENT_REMOVE = 0x43
TYPE_AGENT_TICK = 0x44
TYPE_AGENT_LINK = 0x45
TYPE_AGENT_IO = 0x46

TYPE_AGENT_TASK_SYNC = 0x49
TYPE_AGENT_TASK_UPDATE = 0x4A
TYPE_AGENT_TASK_SEND = 0x4B
TYPE_AGENT_TASK_REMOVE = 0x4C
TYPE_AGENT_TASK_HOOK = 0x4D

TYPE_TRANSFER_CREATE = 0x51
TYPE_TRANSFER_UPDATE = 0x52
TYPE_TRANSFER_DELETE = 0x53
TYPE_TRANSFER_ACTUAL = 0x54
TYPE_TRANSFER_SET_TAG = 0x55

TYPE_TUNNEL_CREATE = 0x57
TYPE_TUNNEL_EDIT = 0x58
TYPE_TUNNEL_DELETE = 0x59
TYPE_TUNNEL_ACCEPT = 0x5A

TYPE_SCREEN_CREATE = 0x5B
TYPE_SCREEN_UPDATE = 0x5C
TYPE_SCREEN_DELETE = 0x5D

TYPE_BROWSER_DISKS = 0x61
TYPE_BROWSER_FILES = 0x62
TYPE_BROWSER_FILES_STATUS = 0x63
TYPE_BROWSER_PROCESS = 0x64

TYPE_AGENT_CONSOLE_LOCAL = 0x67
TYPE_AGENT_CONSOLE_ERROR = 0x68
TYPE_AGENT_CONSOLE_OUT = 0x69
TYPE_AGENT_CONSOLE_TASK_SYNC = 0x6A
TYPE_AGENT_CONSOLE_TASK_UPD = 0x6B

TYPE_PIVOT_CREATE = 0x71
TYPE_PIVOT_DELETE = 0x72

TYPE_CREDS_CREATE = 0x81
TYPE_CREDS_EDIT = 0x82
TYPE_CREDS_DELETE = 0x83
TYPE_CREDS_SET_TAG = 0x84

TYPE_TARGETS_CREATE = 0x87
TYPE_TARGETS_EDIT = 0x88
TYPE_TARGETS_DELETE = 0x89
TYPE_TARGETS_SET_TAG = 0x8A

TYPE_AXSCRIPT_COMMANDS = 0x91
TYPE_AXSCRIPT_LIST = 0x92
TYPE_EVENT_HANDLERS = 0x93

TYPE_GROUP_CREATE = 0xA1
TYPE_GROUP_RENAME = 0xA2
TYPE_GROUP_DELETE = 0xA3
TYPE_GROUP_MEMBERS = 0xA4
TYPE_GROUP_REPARENT = 0xA5

TYPE_PAYLOAD_CREATE = 0xB1
TYPE_PAYLOAD_UPDATE = 0xB2
TYPE_PAYLOAD_DELETE = 0xB3
TYPE_PAYLOAD_EDIT = 0xB4
TYPE_PAYLOAD_SET_TAG = 0xB5

# Console output message types.
CONSOLE_OUT_LOCAL = 1
CONSOLE_OUT_LOCAL_INFO = 2
CONSOLE_OUT_LOCAL_ERROR = 3
CONSOLE_OUT_LOCAL_SUCCESS = 4
CONSOLE_OUT_INFO = 5
CONSOLE_OUT_ERROR = 6
CONSOLE_OUT_SUCCESS = 7

# Task types.
TASK_TYPE_LOCAL = 0
TASK_TYPE_TASK = 1
TASK_TYPE_BROWSER = 2
TASK_TYPE_JOB = 3
TASK_TYPE_TUNNEL = 4
TASK_TYPE_PROXY_DATA = 5

# Transfer states.
TRANSFER_STATE_RUNNING = 1
TRANSFER_STATE_STOPPED = 2
TRANSFER_STATE_FINISHED = 3
TRANSFER_STATE_CANCELED = 4

# OS identifiers.
OS_UNKNOWN = 0
OS_WINDOWS = 1
OS_LINUX = 2
OS_MAC = 3

# Map wire types to the broker category names where one exists. Sync batches
# carry their own category; this is used for unsolicited realtime packets.
TYPE_CATEGORIES = {
    TYPE_SYNC_START: "sync",
    TYPE_SYNC_FINISH: "sync",
    TYPE_SYNC_BATCH: "sync",
    TYPE_SYNC_CATEGORY_BATCH: "sync",
    SP_TYPE_NOTIFICATION: "notifications",
    TYPE_LOG_BATCH: "logs",
    TYPE_CHAT_MESSAGE: "chat_history",
    TYPE_CHAT_EDIT: "chat_realtime",
    TYPE_CHAT_DELETE: "chat_realtime",
    TYPE_CHAT_REACTION: "chat_realtime",
    TYPE_CHAT_TODO: "chat_todo",
    TYPE_PLUGIN_SERVICE_DATA: "services",
    TYPE_PLUGIN_AGENT_DATA: "agents",
    TYPE_PLUGIN_LISTENER_DATA: "listeners",
    TYPE_LISTENER_REG: "extenders",
    TYPE_AGENT_REG: "extenders",
    TYPE_SERVICE_REG: "extenders",
    TYPE_LISTENER_START: "listeners",
    TYPE_LISTENER_EDIT: "listeners",
    TYPE_LISTENER_STOP: "listeners",
    TYPE_AGENT_NEW: "agents",
    TYPE_AGENT_UPDATE: "agents",
    TYPE_AGENT_REMOVE: "agents",
    TYPE_AGENT_TICK: "agents",
    TYPE_AGENT_LINK: "agents",
    TYPE_AGENT_IO: "agents",
    TYPE_AGENT_TASK_SYNC: "tasks_manager",
    TYPE_AGENT_TASK_UPDATE: "tasks_manager",
    TYPE_AGENT_TASK_SEND: "tasks_manager",
    TYPE_AGENT_TASK_REMOVE: "tasks_manager",
    TYPE_AGENT_TASK_HOOK: "tasks_manager",
    TYPE_TRANSFER_CREATE: "downloads_history",
    TYPE_TRANSFER_UPDATE: "downloads_history",
    TYPE_TRANSFER_DELETE: "downloads_history",
    TYPE_TRANSFER_ACTUAL: "downloads_history",
    TYPE_TRANSFER_SET_TAG: "downloads_history",
    TYPE_TUNNEL_CREATE: "tunnels",
    TYPE_TUNNEL_EDIT: "tunnels",
    TYPE_TUNNEL_DELETE: "tunnels",
    TYPE_TUNNEL_ACCEPT: "tunnels",
    TYPE_SCREEN_CREATE: "screenshot_history",
    TYPE_SCREEN_UPDATE: "screenshot_history",
    TYPE_SCREEN_DELETE: "screenshot_history",
    TYPE_BROWSER_DISKS: "agents",
    TYPE_BROWSER_FILES: "agents",
    TYPE_BROWSER_FILES_STATUS: "agents",
    TYPE_BROWSER_PROCESS: "agents",
    TYPE_AGENT_CONSOLE_LOCAL: "console_history",
    TYPE_AGENT_CONSOLE_ERROR: "console_history",
    TYPE_AGENT_CONSOLE_OUT: "console_history",
    TYPE_AGENT_CONSOLE_TASK_SYNC: "console_history",
    TYPE_AGENT_CONSOLE_TASK_UPD: "console_history",
    TYPE_PIVOT_CREATE: "pivots",
    TYPE_PIVOT_DELETE: "pivots",
    TYPE_CREDS_CREATE: "credentials_history",
    TYPE_CREDS_EDIT: "credentials_history",
    TYPE_CREDS_DELETE: "credentials_history",
    TYPE_CREDS_SET_TAG: "credentials_history",
    TYPE_TARGETS_CREATE: "targets_history",
    TYPE_TARGETS_EDIT: "targets_history",
    TYPE_TARGETS_DELETE: "targets_history",
    TYPE_TARGETS_SET_TAG: "targets_history",
    TYPE_AXSCRIPT_COMMANDS: "scripts",
    TYPE_AXSCRIPT_LIST: "scripts",
    TYPE_EVENT_HANDLERS: "scripts",
    TYPE_GROUP_CREATE: "groups",
    TYPE_GROUP_RENAME: "groups",
    TYPE_GROUP_DELETE: "groups",
    TYPE_GROUP_MEMBERS: "groups",
    TYPE_GROUP_REPARENT: "groups",
    TYPE_PAYLOAD_CREATE: "payloads",
    TYPE_PAYLOAD_UPDATE: "payloads",
    TYPE_PAYLOAD_DELETE: "payloads",
    TYPE_PAYLOAD_EDIT: "payloads",
    TYPE_PAYLOAD_SET_TAG: "payloads",
}


def category_for_type(packet_type, default=None):
    """Return the broker category for a wire packet type, if known."""
    return TYPE_CATEGORIES.get(packet_type, default)
