"""
Script to populate the hub with basic fixtures.
"""

import sys
import time
import traceback

import requests
from keycloak import KeycloakError

from vantage6.common import error, info
from vantage6.common.globals import Ports

from vantage6.client import Client
from vantage6.client.utils import LogLevel

from vantage6.cli.sandbox.populate.helpers.connect_store import connect_store
from vantage6.cli.sandbox.populate.helpers.delete_fixtures import delete_fixtures
from vantage6.cli.sandbox.populate.helpers.load_fixtures import create_fixtures
from vantage6.cli.sandbox.populate.helpers.utils import NodeConfigCreationDetails


def populate_hub_dev(
    hq_url: str,
    auth_url: str,
    number_of_nodes: int,
    node_config_creation_details: NodeConfigCreationDetails,
    admin_credentials: tuple[str, str] | None = None,
) -> str | None:
    """
    Populate the hub with basic fixtures.

    Parameters
    ----------
    hq_url : str
        The URL of the HQ to connect to.
    auth_url : str
        The URL of the auth service to connect to.
    number_of_nodes : int
        The number of nodes to create.
    node_config_creation_details : NodeConfigCreationDetails | None
        The details of the node config creation. If None, the node configs will not be
        created.
    clear_dev_folders : bool
        Whether to clear everything inthe dev directory before creating the new
        resources.
    create_node_configs: bool
        Whether to create the node configs. Default is True.
    admin_credentials : tuple[str, str] | None
        Username and password of the admin. If given, log in with them instead of
        through the browser.

    Returns
    -------
    str | None
        A report of the creation process, or None if an error occurred.

    Raises
    ------
    Exception
        If connection/authentication to the HQ fails.
    """
    client = _initalize_client(hq_url, auth_url, admin_credentials)

    # Create new resources in the HQ and store
    # Delete existing resources in the HQ first, before creating new ones.
    try:
        report_deletion = delete_fixtures(client)
        report_creation = create_fixtures(
            client,
            number_of_nodes,
            node_config_creation_details=node_config_creation_details,
            clear_dev_folders=True,
        )
        report_store = connect_store(client)

        return report_deletion + "\n" + report_creation + "\n" + report_store

    except Exception:  # noqa: BLE001
        error("=" * 80)
        error("Failed to populate hub")
        error(traceback.format_exc())
        error("=" * 80)


def populate_hub_sandbox(
    hq_url: str,
    auth_url: str,
    number_of_nodes: int,
    encrypted: bool = False,
    admin_credentials: tuple[str, str] | None = None,
) -> dict:
    """
    Populate sandbox hub with basic resources.

    Parameters
    ----------
    hq_url : str
        The URL of the HQ to connect to.
    auth_url : str
        The URL of the auth service to connect to.
    number_of_nodes : int
        The number of nodes to create.
    encrypted : bool
        Whether to create an encrypted collaboration.
    admin_credentials : tuple[str, str] | None
        Username and password of the sandbox admin. If given, log in with them
        instead of through the browser.

    Returns
    -------
    dict
        A dictionary containing the report of the creation process.

    Raises
    ------
    Exception
        If connection/authentication to the HQ fails.
    """
    client = _initalize_client(hq_url, auth_url, admin_credentials)

    try:
        delete_fixtures(client)
        report_creation = create_fixtures(
            client,
            number_of_nodes,
            clear_dev_folders=False,
            return_as_dict=True,
            encrypted=encrypted,
        )
        connect_store(client, store_port=Ports.SANDBOX_ALGO_STORE.value)
    except Exception:  # noqa: BLE001
        error("=" * 80)
        error("Failed to populate hub")
        error(traceback.format_exc())
        error("=" * 80)
        sys.exit(1)

    # return the details of the created nodes so that config files can be created
    return report_creation["nodes"]["created"]


def _wait_for_keycloak_realm(
    auth_url: str, realm_name: str = "vantage6", timeout: int = 120
) -> None:
    """
    Wait for Keycloak realm to be available before attempting authentication.

    This prevents race conditions where authentication is attempted before
    the realm import job has completed.

    Parameters
    ----------
    auth_url : str
        The URL of the Keycloak auth service.
    realm_name : str
        The name of the realm to wait for. Default is "vantage6".
    timeout : int
        Maximum time to wait in seconds. Default is 120.
    """
    info("Waiting for Keycloak realm to be ready...")
    well_known_url = f"{auth_url}/realms/{realm_name}/.well-known/openid-configuration"
    start_time = time.time()
    attempt = 0

    while (time.time() - start_time) < timeout:
        attempt += 1
        try:
            resp = requests.get(well_known_url, timeout=5)
            if resp.status_code == 200:
                info("Keycloak realm is ready.")
                return
            elif resp.status_code == 404:
                # Realm doesn't exist yet - wait and retry
                if attempt % 5 == 0:  # Log every 5th attempt
                    info(f"Realm not ready yet (attempt {attempt})...")
                time.sleep(2)
            else:
                # Other HTTP errors - log and retry
                if attempt % 10 == 0:  # Log every 10th attempt
                    info(f"Keycloak returned status {resp.status_code}, retrying...")
                time.sleep(2)
        except requests.exceptions.RequestException:
            # Network errors - wait and retry
            if attempt % 5 == 0:
                info(f"Keycloak not reachable yet (attempt {attempt})...")
            time.sleep(2)

    error(
        f"Timeout: Keycloak realm '{realm_name}' did not become available "
        f"within {timeout} seconds. The realm import job may have failed."
    )
    raise TimeoutError(
        f"Keycloak realm '{realm_name}' not ready after {timeout} seconds"
    )


def _initalize_client(
    hq_url: str, auth_url: str, credentials: tuple[str, str] | None = None
) -> Client:
    """
    Initialize an authenticated client to the HQ.

    The HQ may not be ready yet, so we retry until it is.

    Parameters
    ----------
    hq_url : str
        The URL of the HQ to connect to.
    auth_url : str
        The URL of the auth service to connect to.
    credentials : tuple[str, str] | None
        Username and password to log in with. If not given, or if the hub does not
        allow logging in with them (sandboxes created before this was enabled), the
        user logs in through the browser.

    Returns
    -------
    Client
        An authenticated client to the vantage6 hub.
    """
    # Wait for Keycloak realm and HQ to be ready before attempting authentication
    _wait_for_keycloak_realm(auth_url)
    _wait_for_hq(hq_url)

    client = Client(
        hq_url=hq_url,
        auth_url=auth_url,
        log_level=LogLevel.WARN,
    )

    info("Waiting for authentication...")
    max_attempts = 120

    for _ in range(max_attempts):
        print(".", end="", flush=True)
        try:
            if credentials:
                client.authenticate_sandbox_user(*credentials)
            else:
                client.authenticate()
        except KeycloakError as exc:
            if credentials and _password_login_refused(exc):
                # Fall back to the browser, for sandboxes created before logging in
                # with a password was enabled
                info("This sandbox does not allow logging in with a password.")
                credentials = None
                continue
        except (requests.RequestException, AttributeError, RuntimeError):
            pass
        # authenticate() logs failures without raising, so check that it got as far as
        # retrieving the user
        if client.whoami is not None:
            info("Successfully authenticated!")
            return client
        time.sleep(5)

    error(
        f"Failed to authenticate after {max_attempts} attempts. "
        "Vantage6 hub may not be online."
    )
    raise RuntimeError("Could not authenticate to the vantage6 hub")


def _password_login_refused(exc: KeycloakError) -> bool:
    """
    Whether Keycloak refused a login because the client does not allow logging in
    with a password, as opposed to an error that may be temporary.
    """
    return exc.response_code == 400 and b"unauthorized_client" in (
        exc.response_body or b""
    )


def _wait_for_hq(hq_url: str, timeout: int = 600) -> None:
    """
    Wait for HQ to be online before attempting authentication.

    HQ creates the Keycloak client scopes that give tokens their audience before it
    starts serving requests. A login approved before that yields tokens that HQ
    refuses, and refreshing them does not help.

    Parameters
    ----------
    hq_url : str
        The URL of the HQ, including its API path.
    timeout : int
        Maximum time to wait in seconds. Default is 600.
    """
    info("Waiting for HQ to be ready...")
    start_time = time.time()
    while (time.time() - start_time) < timeout:
        try:
            if requests.get(f"{hq_url}/version", timeout=5).status_code == 200:
                info("HQ is ready.")
                return
        except requests.exceptions.RequestException:
            pass
        time.sleep(2)

    error(f"Timeout: HQ did not become available within {timeout} seconds.")
    raise TimeoutError(f"HQ not ready after {timeout} seconds")
