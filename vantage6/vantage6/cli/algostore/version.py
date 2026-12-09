import click

from vantage6.common import info
from vantage6.common.globals import InstanceType

from vantage6.cli import __version__
from vantage6.cli.common.utils import extract_name_and_is_sandbox
from vantage6.cli.common.version import (
    get_version_from_pod,
    select_running_helm_release,
)
from vantage6.cli.globals import DEFAULT_API_SERVICE_SYSTEM_FOLDERS
from vantage6.cli.k8s_config import select_k8s_config


@click.command()
@click.option("-n", "--name", default=None, help="Configuration name")
@click.option("--system", "system_folders", flag_value=True)
@click.option(
    "--user",
    "system_folders",
    flag_value=False,
    default=DEFAULT_API_SERVICE_SYSTEM_FOLDERS,
)
@click.option("--context", default=None, help="Kubernetes context to use")
@click.option("--namespace", default=None, help="Kubernetes namespace to use")
@click.option(
    "--sandbox", "is_sandbox", flag_value=True, help="Is this a sandbox environment?"
)
def cli_algo_store_version(
    name: str, system_folders: bool, context: str, namespace: str, is_sandbox: bool
) -> None:
    """
    Print the version of the vantage6 algorithm store.
    """
    name, is_sandbox = extract_name_and_is_sandbox(name, is_sandbox)
    if is_sandbox:
        system_folders = False

    helm_release = select_running_helm_release(
        InstanceType.ALGORITHM_STORE,
        name,
        system_folders,
        context,
        namespace,
        is_sandbox,
    )
    algorithm_store_version = get_version_from_pod(
        helm_release,
        select_k8s_config(context=context, namespace=namespace),
        label_selector=f"component=store,release={helm_release}",
        command=[
            "python",
            "-c",
            "from vantage6.algorithm.store import __version__; print(__version__)",
        ],
    )

    info("")
    info(f"Algorithm store version: {algorithm_store_version}")
    info(f"CLI version: {__version__}")
