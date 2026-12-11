from pathlib import Path

from vantage6.common.globals import APPNAME

#
#   NODE SETTINGS
#
DEFAULT_NODE_SYSTEM_FOLDERS = False

#
#   INSTALLATION SETTINGS
#
PACKAGE_FOLDER = Path(__file__).parent.parent.parent

# TODO Check and remove
# HCR: This constants is not being used, as well as the other defined in cli/globals.py
# NODE_V6_PROXY_HOSTNAME = "proxyserver"

# Timeout in seconds of the K8S event-stream watch used by the container manager.
# This is the maximum amount of time the container manager will wait
# for a terminal event (job pod created successfuly, creation failed, etc).
# The container manager will wait again (for up to K8S_EVENT_STREAM_LOOP_TIMEOUT seconds)
# for events if the timeout is caused by a long image pull (massive image or slow connection)
# so this parameter doesn't have a significant impact on the container manager
# behaviour.
K8S_EVENT_STREAM_LOOP_TIMEOUT = 120

DATA_FOLDER = PACKAGE_FOLDER / APPNAME / "_data"

# Location in the node container where the Helm chart mounts the node's private key,
# from the `<release name>-private-key` secret created by `v6 node create-private-key`
PRIVATE_KEY_MOUNT_PATH = Path("/app/encryption/private_key.pem")

# constants for retrying node login
SLEEP_BTWN_NODE_LOGIN_TRIES = 10  # retry every 10s
TIME_LIMIT_RETRY_CONNECT_NODE = 60 * 60 * 24 * 7  # i.e. 1 week

# constant for waiting for the initial websocket connection
TIME_LIMIT_INITIAL_CONNECTION_WEBSOCKET = 60

# constants for retrying task start due to a temporary error
TASK_START_RETRIES = 3

# Environment variables that should be set in the Dockerfile and that may not
# be overwritten by the user.
ENV_VARS_NOT_SETTABLE_BY_NODE = ["PKG_NAME"]

# default policies
DEFAULT_REQUIRE_ALGO_IMAGE_PULL = True

# Mount paths within the algorithm containers. Algorithms containers are run as
# jobs in the Kubernetes cluster.
TASK_JOB_INPUT_PATH = "/app/vantage6/task/input"
TASK_JOB_OUTPUT_PATH = "/app/vantage6/task/output"
TASK_JOB_SESSION_FOLDER_PATH = "/app/vantage6/task/session"
TASK_JOB_SESSION_SHARED_FOLDER_PATH = "/app/vantage6/task/session-shared"
TASK_JOB_TMP_PATH = "/tmp"

# User and group algorithm containers run as, unless configured otherwise. A high ID
# avoids mapping onto an existing user on the host.
DEFAULT_ALGORITHM_UID = 10001
DEFAULT_ALGORITHM_GID = 10001

# The mount location of the tasks files, databases and kube config in the node
# container.
TASK_FILES_ROOT = "/app/tasks"
DATABASE_BASE_PATH = "/app/databases/"

ALGORITHM_LOG_FILENAME = "algorithm.log"

# Default proxy server port. It may be changed when starting the proxy if
# the port is already in use
DEFAULT_PROXY_PORT = 7654

# Image used to probe algorithm network isolation at node startup.
ISOLATION_PROBE_IMAGE = "curlimages/curl:latest"

# RFC 2606 example domains that respond on the public internet. These are unlikely
# to appear in production whitelists.
ISOLATION_PROBE_CANDIDATES = (
    "https://example.com",
    "https://example.org",
    "https://example.net",
)

# Maximum curl time for each isolation probe request.
ISOLATION_PROBE_CURL_MAX_TIME_SECONDS = 5

# Maximum time to wait for the isolation probe pod to complete.
ISOLATION_PROBE_TIMEOUT_SECONDS = 15
