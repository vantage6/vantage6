import sys
import time
from pathlib import Path

import click
import requests
from colorama import Fore, Style

from vantage6.common import error, info, warning
from vantage6.common.globals import HTTP_LOCALHOST, InstanceType, Ports

from vantage6.client import Client
from vantage6.client.utils import LogLevel

from vantage6.cli.common.decorator import click_insert_context
from vantage6.cli.common.start import execute_cli_start
from vantage6.cli.context.hub import HubContext
from vantage6.cli.context.node import NodeContext
from vantage6.cli.globals import CLICommandName
from vantage6.cli.k8s_config import KubernetesConfig, select_k8s_config
from vantage6.cli.node.common.private_key import KeyPolicy
from vantage6.cli.node.create_private_key import create_and_store_private_key
from vantage6.cli.sandbox.config.node import NodeDataset, NodeSandboxConfigManager
from vantage6.cli.sandbox.populate import populate_hub_sandbox


@click.command()
@click.option("--context", default=None, help="Kubernetes context to use")
@click.option("--namespace", default=None, help="Kubernetes namespace to use")
@click.option(
    "--local-chart-dir",
    type=click.Path(exists=True),
    default=None,
    help="Local chart repository to use.",
)
@click.option(
    "--chart-version",
    default=None,
    help="Chart version to use. Ignored if --local-chart-dir is set.",
)
@click.option(
    "--re-initialize",
    is_flag=True,
    default=False,
    help="Re-initialize the sandbox. This will repopulate HQ and create new "
    "node configurations.",
)
@click.option(
    "--num-nodes",
    type=int,
    default=3,
    help="Generate this number of nodes in the development network. Only used if "
    "--re-initialize flag is provided.",
)
@click.option(
    "--node-image",
    type=str,
    default=None,
    help="Node image to use. Only used if --re-initialize flag is provided.",
)
@click.option(
    "--extra-node-config",
    type=click.Path("rb"),
    default=None,
    help="YAML File with additional node configuration. This will be "
    "appended to each of the node configuration files. Only used if --re-initialize "
    "flag is provided",
)
@click.option(
    "--add-dataset",
    type=(str, click.Path()),
    default=None,
    multiple=True,
    help="Add a dataset to the nodes. The first argument is the label of the database, "
    "the second is the path to the dataset file. Only used if the --re-initialize flag "
    "is provided.",
)
@click.option(
    "--data-dir",
    "custom_data_dir",
    type=click.Path(exists=True),
    default=None,
    help="Path to a custom data directory to use. This option is especially useful "
    "on WSL because of mount issues for default directories. Only used if the "
    "--re-initialize flag is provided.",
)
@click.option(
    "--encrypted",
    is_flag=True,
    default=False,
    help="Create an encrypted collaboration, with a private key secret for each node. "
    "Only used if the --re-initialize flag is provided.",
)
@click_insert_context(type_=InstanceType.HUB, is_sandbox=True)
def cli_sandbox_start(
    ctx: HubContext,
    context: str | None,
    namespace: str | None,
    local_chart_dir: Path | None,
    chart_version: str | None,
    re_initialize: bool,
    num_nodes: int,
    node_image: str | None,
    extra_node_config: Path | None,
    add_dataset: tuple[str, Path] | None,
    custom_data_dir: Path | None,
    encrypted: bool,
) -> None:
    """
    Start a sandbox environment.
    """
    k8s_config = select_k8s_config(context=context, namespace=namespace)

    # TODO if re-initalize is specified, we must remove the existing node configs
    execute_sandbox_start(
        ctx=ctx,
        hub_name=ctx.name,
        k8s_config=k8s_config,
        num_nodes=num_nodes,
        initialize=re_initialize,
        node_image=node_image,
        extra_node_config=extra_node_config,
        add_dataset=add_dataset,
        custom_data_dir=custom_data_dir,
        local_chart_dir=local_chart_dir,
        chart_version=chart_version,
        encrypted=encrypted,
    )


def execute_sandbox_start(
    ctx: HubContext,
    hub_name: str,
    k8s_config: KubernetesConfig,
    num_nodes: int,
    initialize: bool,
    node_image: str | None = None,
    extra_node_config: Path | None = None,
    add_dataset: tuple[str, Path] | None = None,
    custom_data_dir: Path | None = None,
    local_chart_dir: str | None = None,
    chart_version: str | None = None,
    encrypted: bool = False,
) -> None:
    with_prometheus = (
        ctx.config.get("hq", {}).get("prometheus", {}).get("enabled", False)
    )

    execute_cli_start(
        command_name=CLICommandName.HUB,
        name=hub_name,
        k8s_config=k8s_config,
        local_chart_dir=local_chart_dir,
        system_folders=False,
        is_sandbox=True,
        chart_version=chart_version,
    )

    hq_url = f"{ctx.config['global']['urls']['external']['hq']}{ctx.config['hq']['hq']['apiPath']}"
    # TODO this wait may not be needed anymore, because the hub charts waits for the
    # hq to be ready almost
    _wait_for_hq_to_be_ready(hq_url)

    # Then we need to populate HQ
    if initialize:
        node_config_names = _initialize_sandbox(
            hq_url=hq_url,
            hub_name=hub_name,
            num_nodes=num_nodes,
            ctx=ctx,
            node_image=node_image,
            extra_node_config=extra_node_config,
            add_dataset=add_dataset,
            k8s_config=k8s_config,
            custom_data_dir=custom_data_dir,
            with_prometheus=with_prometheus,
            encrypted=encrypted,
        )
    else:
        node_configs, _ = NodeContext.available_configurations(
            system_folders=False, is_sandbox=True
        )
        node_config_names = [
            config.name
            for config in node_configs
            if config.name.startswith(f"{hub_name}-node-")
        ]

    # Then start the nodes
    info("Starting nodes")
    for node_config_name in node_config_names:
        execute_cli_start(
            command_name=CLICommandName.NODE,
            name=node_config_name,
            k8s_config=k8s_config,
            local_chart_dir=local_chart_dir,
            system_folders=False,
            is_sandbox=True,
            chart_version=chart_version,
        )

    # Print the authentication credentials
    _print_auth_credentials(hub_name)


def _initialize_sandbox(
    hq_url: str,
    hub_name: str,
    num_nodes: int,
    ctx: HubContext,
    node_image: str | None,
    extra_node_config: Path | None,
    add_dataset: tuple[str, Path] | None,
    k8s_config: KubernetesConfig,
    custom_data_dir: Path | None,
    with_prometheus: bool,
    encrypted: bool = False,
) -> list[str]:
    info("Populating vantage6 hub")
    node_details = populate_hub_sandbox(
        hq_url=hq_url,
        auth_url=f"{HTTP_LOCALHOST}:{Ports.SANDBOX_AUTH}",
        number_of_nodes=num_nodes,
        encrypted=encrypted,
        admin_credentials=get_sandbox_admin_credentials(hub_name),
    )

    api_keys = [node["api_key"] for node in node_details]
    node_names = [node["name"] for node in node_details]

    extra_dataset = (
        NodeDataset(
            label=add_dataset[0],
            path=add_dataset[1],
        )
        if add_dataset is not None and add_dataset != ()
        else None
    )

    # Create node config files from the nodes that were just registered in the HQ
    node_config_manager = NodeSandboxConfigManager(
        hub_name=hub_name,
        api_keys=api_keys,
        node_names=node_names,
        hq_port=ctx.config["hq"]["hq"]["port"],
        node_image=node_image,
        extra_node_config=extra_node_config,
        extra_dataset=extra_dataset,
        k8s_config=k8s_config,
        custom_data_dir=custom_data_dir,
        with_prometheus=with_prometheus,
        encrypted=encrypted,
    )
    node_config_manager.generate_node_configs()

    if encrypted:
        _create_node_private_keys(node_config_manager.node_config_names, k8s_config)

    return node_config_manager.node_config_names


def _create_node_private_keys(
    node_config_names: list[str], k8s_config: KubernetesConfig
) -> None:
    """
    Store a new private key in a Kubernetes secret for each sandbox node.

    The public keys are not uploaded here: each node uploads its public key when it
    starts, as its (new) organization has no public key at HQ yet.
    """
    info("Creating private keys for the nodes")
    for node_config_name in node_config_names:
        # contexts are singletons: clear the cache to get the context of this node
        NodeContext._instances.pop(NodeContext, None)
        node_ctx = NodeContext(node_config_name, system_folders=False, is_sandbox=True)
        create_and_store_private_key(
            node_ctx, k8s_config, key_policy=KeyPolicy.LOCAL_ONLY
        )


def get_sandbox_admin_credentials(hub_name: str) -> tuple[str, str] | None:
    """
    Get the username and password of the sandbox admin from the hub config file

    Parameters
    ----------
    hub_name : str
        Name of the hub.

    Returns
    -------
    tuple[str, str] | None
        Username and password, or None if they are not in the config file.
    """
    hub_ctx = HubContext(
        instance_name=hub_name,
        system_folders=False,
        is_sandbox=True,
    )
    try:
        keycloak_config = hub_ctx.config["global"]["keycloak"]
        return keycloak_config["adminUsername"], keycloak_config["adminPassword"]
    except KeyError:
        return None


def _print_auth_credentials(hub_name: str) -> None:
    """
    Find user credentials to print, from the auth config file

    Parameters
    ----------
    hub_name : str
        Name of the hub.
    """
    credentials = get_sandbox_admin_credentials(hub_name)
    if credentials is None:
        warning("No user credentials found in the auth config.")
        return
    username, password = credentials
    info("--------------------------------")
    info("Login with the following credentials:")
    info(
        f"Open the browser at: {Fore.GREEN}{HTTP_LOCALHOST}:"
        f"{Ports.SANDBOX_UI.value}{Style.RESET_ALL}"
    )
    info(f"Username: {Fore.GREEN}{username}{Style.RESET_ALL}")
    info(f"Password: {Fore.GREEN}{password}{Style.RESET_ALL}")
    info("--------------------------------")


def _wait_for_hq_to_be_ready(hq_url: str) -> None:
    """
    Wait for the HQ to be initialized.

    Parameters
    ----------
    hq_url : str
        URL of the hq.
    """
    info("Waiting for HQ to become ready...")
    client = Client(
        hq_url=hq_url,
        auth_url=f"{HTTP_LOCALHOST}:{Ports.SANDBOX_AUTH}",
        log_level=LogLevel.ERROR,
    )
    max_retries = 100
    wait_time = 3
    ready = False
    for _ in range(max_retries):
        try:
            result = client.util.get_hq_health(silent_on_connection_error=True)
            if result and result.get("api"):
                info("HQ is ready.")
                ready = True
                break
        except requests.RequestException:
            info("Waiting for HQ to be ready...")
            time.sleep(wait_time)

    if not ready:
        error("HQ did not become ready in time. Exiting...")
        sys.exit(1)
