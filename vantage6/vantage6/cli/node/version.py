import click

from vantage6.common import info
from vantage6.common.globals import APPNAME, InstanceType

from vantage6.cli import __version__
from vantage6.cli.common.utils import (
    extract_name_and_is_sandbox,
)
from vantage6.cli.common.version import (
    get_version_from_pod,
    select_running_helm_release,
)
from vantage6.cli.globals import DEFAULT_NODE_SYSTEM_FOLDERS as N_FOL
from vantage6.cli.k8s_config import select_k8s_config


@click.command()
@click.option("-n", "--name", default=None, help="Configuration name")
@click.option(
    "--system",
    "system_folders",
    flag_value=True,
    help="Search for configuration in system folders rather than user folders",
)
@click.option(
    "--user",
    "system_folders",
    flag_value=False,
    default=N_FOL,
    help="Search for configuration in user folders rather than "
    "system folders. This is the default",
)
@click.option("--context", default=None, help="Kubernetes context to use")
@click.option("--namespace", default=None, help="Kubernetes namespace to use")
@click.option(
    "--sandbox", "is_sandbox", flag_value=True, help="Is this a sandbox environment?"
)
def cli_node_version(
    name: str, system_folders: bool, context: str, namespace: str, is_sandbox: bool
) -> None:
    """
    Returns current version of a vantage6 node.
    """
    name, is_sandbox = extract_name_and_is_sandbox(name, is_sandbox)
    if is_sandbox:
        system_folders = False

    k8s_config = select_k8s_config(context=context, namespace=namespace)

    helm_release = select_running_helm_release(
        InstanceType.NODE, name, system_folders, context, namespace, is_sandbox
    )
    version = get_version_from_pod(
        helm_release,
        k8s_config,
        label_selector=f"app={APPNAME}-node,release={helm_release}",
        command=["vnode-local", "version"],
    )
    info("")
    info(f"Node version: {version}")
    info(f"CLI version: {__version__}")
