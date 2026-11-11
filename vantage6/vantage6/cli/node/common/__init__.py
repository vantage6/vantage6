"""
Common functions that are used in node CLI commands
"""

import os
import sys

import requests
from colorama import Fore, Style

from vantage6.common import debug, error, info
from vantage6.common.client.node_client import NodeClient
from vantage6.common.globals import (
    HTTP_LOCALHOST,
    InstanceType,
    Ports,
    RequiredNodeEnvVars,
)

from vantage6.client import UserClient
from vantage6.client.utils import LogLevel

from vantage6.cli.configuration_create import select_configuration_questionnaire
from vantage6.cli.context.node import NodeContext


def _convert_k8s_url_to_localhost(url: str) -> str:
    """
    Convert a Kubernetes URL to a localhost URL.
    """
    if "svc.cluster.local" in url:
        port_and_api_path = url.split(":")[-1]
        return f"{HTTP_LOCALHOST}:{port_and_api_path}"
    return url


def _get_hq_and_auth_url(ctx: NodeContext, use_sandbox_port: bool) -> tuple[str, str]:
    """
    Get the HQ and auth URLs of a node, as reachable from the CLI.

    Parameters
    ----------
    ctx : NodeContext
        Context of the node loaded from the configuration file
    use_sandbox_port : bool
        Whether to use the sandbox port or not

    Returns
    -------
    tuple[str, str]
        HQ URL (including API path) and auth URL
    """
    host = ctx.config["node"]["hq"]["url"]
    port = ctx.config["node"]["hq"]["port"]
    api_path = ctx.config["node"]["hq"]["path"]
    # if the hq is run locally in Docker, we need to use localhost here instead of
    # the host address of docker
    if host in ["http://host.docker.internal", "http://172.17.0.1"]:
        host = HTTP_LOCALHOST

    url = f"{host}:{port}{api_path}"

    auth_url = ctx.config.get("node", {}).get("keycloak", {}).get(
        "url", None
    ) or os.environ.get(RequiredNodeEnvVars.KEYCLOAK_URL.value)
    # append the port to the auth URL as it is not included in the config
    if use_sandbox_port:
        auth_url = f"{auth_url}:{Ports.SANDBOX_AUTH.value}"
    else:
        auth_url = f"{auth_url}:{Ports.DEV_AUTH.value}"

    # if the URL is a Kubernetes address, we need to use localhost because here
    # we are connecting from the CLI outside the cluster
    url = _convert_k8s_url_to_localhost(url)
    auth_url = _convert_k8s_url_to_localhost(auth_url)
    return url, auth_url


def create_client(ctx: NodeContext, use_sandbox_port: bool = False) -> UserClient:
    """
    Create a client instance.

    Parameters
    ----------
    ctx : NodeContext
        Context of the node loaded from the configuration file
    use_sandbox_port : bool
        Whether to use the sandbox port or not

    Returns
    -------
    UserClient
        vantage6 client
    """
    url, auth_url = _get_hq_and_auth_url(ctx, use_sandbox_port)

    info(f"Connecting to HQ at '{url}' using auth URL '{auth_url}'")
    return UserClient(
        hq_url=url,
        auth_url=auth_url,
        log_level=LogLevel.WARN,
    )


def get_hq_version_as_node(
    ctx: NodeContext, use_sandbox_port: bool = False
) -> str | None:
    """
    Get the version of HQ by authenticating with the API key of the node.

    Parameters
    ----------
    ctx : NodeContext
        Context of the node loaded from the configuration file
    use_sandbox_port : bool
        Whether to use the sandbox port or not

    Returns
    -------
    str | None
        HQ version, or None if the node configuration does not contain the node
        name and API key, or if HQ did not return a version.
    """
    node_config = ctx.config.get("node", {})
    node_name = node_config.get("name")
    api_key = node_config.get("apiKey")
    if not node_name or not api_key:
        return None

    url, auth_url = _get_hq_and_auth_url(ctx, use_sandbox_port)
    client = NodeClient(
        node_account_name=node_name,
        api_key=api_key,
        hq_url=url,
        auth_url=auth_url,
        auth_realm=node_config.get("keycloak", {}).get("realm"),
    )
    client.obtain_new_token()
    return client.request("version", attempts_on_timeout=3).get("version")


def create_client_and_authenticate(
    ctx: NodeContext, use_sandbox_port: bool = False
) -> UserClient:
    """
    Generate a client and authenticate.

    Parameters
    ----------
    ctx : NodeContext
        Context of the node loaded from the configuration file
    use_sandbox_port : bool
        Whether to use the sandbox port or not

    Returns
    -------
    UserClient
        vantage6 client
    """
    client = create_client(ctx, use_sandbox_port)

    try:
        client.authenticate()
    except (requests.RequestException, AttributeError) as exc:
        error("Could not authenticate!")
        debug(str(exc))
        sys.exit(1)

    return client


def select_node(name: str, system_folders: bool) -> str:
    """
    Let user select node through questionnaire if name is not given.

    Parameters
    ----------
    name : str
        Name of the node to select
    system_folders : bool
        Whether to use system folders or not

    Returns
    -------
    str
        Name of the configuration file
    """
    try:
        name = (
            name
            if name
            else select_configuration_questionnaire(InstanceType.NODE, system_folders)
        )
    except FileNotFoundError:
        error("No configurations could be found!")
        sys.exit()

    # raise error if config could not be found
    if not NodeContext.config_exists(name, system_folders):
        error(
            f"The configuration {Fore.RED}{name}{Style.RESET_ALL} could not be found."
        )
        sys.exit(1)
    return name
