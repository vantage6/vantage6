from enum import IntEnum
from pathlib import Path

from vantage6.common.enum import DatabaseMountMode, StrEnumBase

#
#   PACKAGE GLOBALS
#
STRING_ENCODING = "utf-8"

APPNAME = "vantage6"

MAIN_VERSION_NAME = "uluru"

DEFAULT_DOCKER_REGISTRY = "ghcr.io/vantage6"

DEFAULT_NODE_IMAGE = (
    f"{DEFAULT_DOCKER_REGISTRY}/infrastructure/node:{MAIN_VERSION_NAME}"
)

DEFAULT_NODE_IMAGE_WO_TAG = f"{DEFAULT_DOCKER_REGISTRY}/infrastructure/node"

DEFAULT_HQ_IMAGE = f"{DEFAULT_DOCKER_REGISTRY}/infrastructure/hq:{MAIN_VERSION_NAME}"

DEFAULT_STORE_IMAGE = (
    f"{DEFAULT_DOCKER_REGISTRY}/infrastructure/algorithm-store:{MAIN_VERSION_NAME}"
)

DEFAULT_UI_IMAGE = f"{DEFAULT_DOCKER_REGISTRY}/infrastructure/ui:{MAIN_VERSION_NAME}"

DEFAULT_ALPINE_IMAGE = f"{DEFAULT_DOCKER_REGISTRY}/infrastructure/alpine:latest"

# CHART GLOBALS (Helm OCI in GHCR — see release workflow helm-charts job)
DEFAULT_HELM_CHART_OCI_PREFIX = f"oci://{DEFAULT_DOCKER_REGISTRY}/helm"

#
#   COMMON GLOBALS
#
PACKAGE_FOLDER = Path(__file__).parent.parent.parent

DATABASE_TYPES = ["csv", "parquet", "sql", "sparql", "excel", "other"]
FILE_BASED_DATABASE_TYPES = ["csv", "parquet", "excel", "other"]
SERVICE_BASED_DATABASE_TYPES = ["sql", "sparql", "other"]

# Default when database.mount_mode is omitted. Only applies to file/folder databases.
DEFAULT_DB_MOUNT_MODE = DatabaseMountMode.READ_ONLY

PING_INTERVAL_SECONDS = 60

# Maximum number of packets that engine.io accepts in a single HTTP long-polling
# payload. The library default (16) is too low: a polling client sends its whole
# send queue in one request, and a payload above the limit is rejected entirely,
# losing all messages in it. The total payload size is still bounded by engine.io's
# max_http_buffer_size. Only relevant when the long-polling transport is used.
SOCKETIO_MAX_DECODE_PACKETS = 128

# Character to replace '=' with in encoded environment variables
ENV_VAR_EQUALS_REPLACEMENT = "!"

# default API path (for HQ and algorithm store)
DEFAULT_API_PATH = "/api"
DEFAULT_PROMETHEUS_EXPORTER_PORT = 7603

# Keycloak token audiences. HQ only accepts tokens for HQ and algorithm stores only
# tokens for stores, so a store cannot replay a token it receives at HQ.
HQ_TOKEN_AUDIENCE = "vantage6-hq"
STORE_TOKEN_AUDIENCE = "vantage6-store"
# Keycloak client scopes that add the audiences above
HQ_AUDIENCE_SCOPE = "vantage6-hq-audience"
STORE_AUDIENCE_SCOPE = "vantage6-store-audience"
# Default Keycloak client users log in with, for both HQ and algorithm stores
DEFAULT_KEYCLOAK_PUBLIC_CLIENT = "public_client"

# Default validity period (in hours) of a container token, before it expires
# independent of the task's status.
DEFAULT_CONTAINER_TOKEN_EXPIRES_HOURS = 168

# Maximum interval to wait for requesting results from a task
MAX_INTERVAL = 300

# Constant multiplier to make interval for requesting results from a task progressively
# longer
INTERVAL_MULTIPLIER = 1.5

# keyword for the multiple dataframes in single argument decorator
DATAFRAME_MULTIPLE_KEYWORD = "multiple"
DATAFRAME_WITHIN_GROUP_SEPARATOR = ","
DATAFRAME_BETWEEN_GROUPS_SEPARATOR = ";"

# Default timeout for requests
REQUEST_TIMEOUT = 300

# Default chunk size for streaming inputs and results
DEFAULT_CHUNK_SIZE = 1024 * 1024  # 1MB

# session state file name
SESSION_STATE_FILENAME = "session_state"

# session state file name
SESSION_STATE_FILENAME = "session_state"

# sandbox configuration suffix
SANDBOX_SUFFIX = ".sandbox"

# Localhost addresses
LOCALHOST = "localhost"
HTTP_LOCALHOST = "http://localhost"
LINUX_LOCALHOST = "http://127.0.0.1"


class InstanceType(StrEnumBase):
    """The types of instances that can be created."""

    NODE = "node"
    HQ = "hq"
    ALGORITHM_STORE = "algorithm-store"
    UI = "ui"
    AUTH = "auth"
    HUB = "hub"


class NodePolicy(StrEnumBase):
    """Enum containing the names of the names of the node policies"""

    ALLOWED_ALGORITHMS = "allowed_algorithms"
    ALLOWED_ALGORITHM_STORES = "allowed_algorithm_stores"
    ALLOWED_ORGANIZATIONS = "allowed_organizations"
    ALLOWED_USERS = "allowed_users"
    REQUIRE_ALGORITHM_PULL = "require_algorithm_pull"


class NodeConfigKey(StrEnumBase):
    """Enum containing the keys of the node configuration"""

    ENCRYPTION = "encryption"
    ALLOWED_ALGORITHMS = "allowed_algorithms"
    ALLOWED_ORGANIZATIONS = "allowed_orgs"
    ALLOWED_USERS = "allowed_users"
    DATABASE_LABELS = "database_labels"
    DATABASE_TYPES = "database_types"


class Ports(IntEnum):
    """Enum containing the default ports used by the vantage6 components"""

    HTTP = 80
    HTTPS = 443
    DEV_HQ = 7601
    DEV_UI = 7600
    DEV_ALGO_STORE = 7602
    DEV_PROMETHEUS = 7603
    DEV_AUTH = 7680
    SANDBOX_UI = 30760
    SANDBOX_HQ = 30761
    SANDBOX_ALGO_STORE = 30762
    SANDBOX_PROMETHEUS = 30763
    SANDBOX_AUTH = 30764


class ContainerEnvNames(StrEnumBase):
    """Enum containing the names of the container environment variables"""

    FUNCTION_ACTION = "FUNCTION_ACTION"
    INPUT_FILE = "INPUT_FILE"
    ALGORITHM_METHOD = "ALGORITHM_METHOD"
    OUTPUT_FILE = "OUTPUT_FILE"
    SESSION_FOLDER = "SESSION_FOLDER"
    SESSION_FILE = "SESSION_FILE"
    SESSION_SHARED_FOLDER = "SESSION_SHARED_FOLDER"
    HOST = "HOST"
    PORT = "PORT"
    API_PATH = "API_PATH"
    CONTAINER_TOKEN = "CONTAINER_TOKEN"
    DATABASE_URI = "DATABASE_URI"
    DATABASE_TYPE = "DATABASE_TYPE"
    DB_PARAM_PREFIX = "DB_PARAM_"
    USER_REQUESTED_DATAFRAMES = "USER_REQUESTED_DATAFRAMES"
    USER_REQUESTED_DATABASES = "USER_REQUESTED_DATABASES"
    TASK_ID = "TASK_ID"
    NODE_ID = "NODE_ID"
    ORGANIZATION_ID = "ORGANIZATION_ID"
    COLLABORATION_ID = "COLLABORATION_ID"


class RequiredNodeEnvVars(StrEnumBase):
    """Enum containing the required node environment variables"""

    V6_API_KEY = "V6_API_KEY"
    V6_NODE_NAME = "V6_NODE_NAME"
    KEYCLOAK_URL = "KEYCLOAK_URL"
    KEYCLOAK_REALM = "KEYCLOAK_REALM"


class AuthStatus(StrEnumBase):
    """Enum containing the different statuses of the authenticable (node/user)"""

    ONLINE = "online"
    OFFLINE = "offline"
