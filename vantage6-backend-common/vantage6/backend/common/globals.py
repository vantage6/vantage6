from vantage6.common.enum import StrEnumBase

# pagination settings
DEFAULT_PAGE = 1
DEFAULT_PAGE_SIZE = 10

# environment variable name for host URI
HOST_URI_ENV = "HOST_URI_ENV_VAR"

# database attempts setting
MAX_NUMBER_OF_ATTEMPTS = 10
RETRY_DELAY_IN_SECONDS = 30

# default support email address to make users aware of
DEFAULT_SUPPORT_EMAIL_ADDRESS = "support@vantage6.ai"

# default email address used in 'from' header
DEFAULT_EMAIL_FROM_ADDRESS = "noreply@vantage6.ai"

# Default name of the Keycloak client HQ uses to read approved algorithms from
# algorithm stores as itself
DEFAULT_HQ_STORE_READER_KEYCLOAK_CLIENT = "hq-store-reader-client"

# Secrets used in the sandbox and development setups, and as defaults by earlier
# versions. HQ and the algorithm store refuse to start with these in production.
WELL_KNOWN_DEFAULT_SECRETS = frozenset(
    {
        "admin",
        "keycloak",
        "myadminclientsecret",
        "mystoreadminclientsecret",
        "rabbitmquserpassword",
        "vantage6",
    }
)


class RequiredBackendEnvVars(StrEnumBase):
    """
    Environment variables required by both HQ and the algorithm store. Each uses its
    own Keycloak admin client.
    """

    KEYCLOAK_URL = "KEYCLOAK_URL"
    KEYCLOAK_REALM = "KEYCLOAK_REALM"
    KEYCLOAK_ADMIN_CLIENT = "KEYCLOAK_ADMIN_CLIENT"
    KEYCLOAK_ADMIN_CLIENT_SECRET = "KEYCLOAK_ADMIN_CLIENT_SECRET"
