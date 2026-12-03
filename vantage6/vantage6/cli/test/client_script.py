import json
import os
import subprocess
import sys
from pathlib import Path

import click
from rich.console import Console

from vantage6.cli.sandbox.new import cli_new_sandbox
from vantage6.cli.sandbox.remove import cli_sandbox_remove
from vantage6.cli.sandbox.start import (
    cli_sandbox_start,
    get_sandbox_admin_credentials,
)
from vantage6.cli.sandbox.stop import cli_sandbox_stop
from vantage6.cli.test.algo_test_scripts.algo_test_script import (
    PASSWORD_ENV_VAR,
    USERNAME_ENV_VAR,
)
from vantage6.cli.utils import prompt_config_name

TEST_FILE_PATH = Path(__file__).parent / "algo_test_scripts" / "algo_test_script.py"


@click.command()
@click.option(
    "--script",
    type=click.Path(exists=True),
    default=None,
    help="Path of the script to test the algorithm. By default, a script is used that "
    "runs the average algorithm, or the task given with --task-arguments.",
)
@click.option(
    "--task-arguments",
    type=str,
    default=None,
    help="Arguments to be provided to the Task.create function, used by the default "
    "script. Databases given by label are turned into dataframes first. Cannot be "
    "combined with --script.",
)
@click.option(
    "--create-sandbox",
    is_flag=True,
    help="Create a new sandbox to run the test",
)
@click.option(
    "--start-sandbox",
    is_flag=True,
    help="Start a sandbox to run the test",
)
@click.option("-n", "--name", default=None, type=str, help="Name for your sandbox")
@click.option("--hq-image", type=str, default=None, help="HQ Docker image to use")
@click.option(
    "--store-image", type=str, default=None, help="Algorithm store Docker image to use"
)
@click.option("--node-image", type=str, default=None, help="Node Docker image to use")
@click.option(
    "--extra-hq-config",
    type=click.Path(exists=True),
    default=None,
    help="YAML File with additional HQ configuration. This will be appended to the HQ "
    "configuration file",
)
@click.option(
    "--extra-store-config",
    type=click.Path(exists=True),
    default=None,
    help="YAML File with additional algorithm store configuration. This will be "
    "appended to the algorithm store configuration file",
)
@click.option(
    "--extra-auth-config",
    type=click.Path(exists=True),
    default=None,
    help="YAML File with additional auth configuration. This will be appended to the "
    "auth configuration file",
)
@click.option(
    "--extra-node-config",
    type=click.Path(exists=True),
    default=None,
    help="YAML File with additional node configuration. This will be appended to the "
    "node configuration file",
)
@click.option(
    "--keep",
    type=bool,
    flag_value=True,
    default=False,
    help="Keep the sandbox after finishing the test",
)
@click.option(
    "--add-dataset",
    type=(str, click.Path()),
    default=[],
    multiple=True,
    help="Add a dataset to the nodes. The first argument is the label of the database, "
    "the second is the path to the dataset file.",
)
@click.option(
    "--data-dir",
    type=click.Path(exists=True, path_type=Path),
    default=None,
    help="Path to a custom data directory for the sandbox. Only used with "
    "--create-sandbox.",
)
@click.option(
    "--local-chart-dir",
    type=click.Path(exists=True),
    default=None,
    help="Local chart repository to use to create or start the sandbox.",
)
@click.pass_context
def cli_test_client_script(
    click_ctx: click.Context,
    script: Path | None,
    task_arguments: str | None,
    name: str,
    create_sandbox: bool,
    start_sandbox: bool,
    hq_image: str,
    store_image: str,
    node_image: str,
    extra_hq_config: Path,
    extra_store_config: Path,
    extra_auth_config: Path,
    extra_node_config: Path,
    keep: bool,
    add_dataset: list[tuple[str, Path]] = (),
    data_dir: Path | None = None,
    local_chart_dir: Path | None = None,
) -> None:
    """
    Run a script for testing an algorithm on a sandbox network.

    Without --script and --task-arguments, the default script runs the average
    algorithm and checks its result. The command exits with the exit code of the
    script, so that it can be used in CI.
    """
    if script and task_arguments:
        raise click.UsageError("--script and --task-arguments cannot be set together.")
    script = script or TEST_FILE_PATH

    # Check if the task_arguments is a valid JSON string
    if task_arguments:
        try:
            json.loads(task_arguments.replace("'", '"'))
        except json.JSONDecodeError:
            raise click.UsageError("task-arguments must be a valid JSON string.")

    name = prompt_config_name(name)

    # create the network
    if create_sandbox:
        click_ctx.invoke(
            cli_new_sandbox,
            name=name,
            num_nodes=3,
            hq_image=hq_image,
            store_image=store_image,
            node_image=node_image,
            extra_hq_config=extra_hq_config,
            extra_store_config=extra_store_config,
            extra_auth_config=extra_auth_config,
            extra_node_config=extra_node_config,
            add_dataset=add_dataset,
            data_dir=data_dir,
            local_chart_dir=local_chart_dir,
        )

    # start the server and nodes
    if start_sandbox and not create_sandbox:
        click_ctx.invoke(
            cli_sandbox_start,
            name=name,
            node_image=node_image,
            extra_node_config=extra_node_config,
            add_dataset=add_dataset,
            local_chart_dir=local_chart_dir,
        )

    # run the test script and get the result. Pass the credentials of the sandbox
    # admin, so that the script can log in without a browser.
    subprocess_args = [sys.executable, str(script)]
    if task_arguments:
        subprocess_args.append(task_arguments)

    env = os.environ.copy()
    credentials = get_sandbox_admin_credentials(name)
    if credentials:
        env.setdefault(USERNAME_ENV_VAR, credentials[0])
        env.setdefault(PASSWORD_ENV_VAR, credentials[1])

    result = subprocess.run(
        subprocess_args, stdout=sys.stdout, stderr=sys.stderr, env=env, check=False
    )

    # check the exit code. If the test passed, it should be 0
    if result.returncode == 0:
        msg = ":heavy_check_mark: [green]Test passed[/green]"
    else:
        msg = ":x: [red]Test failed[/red]"

    console = Console()
    console.print(msg)

    # clean up the test resources. Keep the network if --keep is set, or if the network
    # was created for this test. If the network was started for this test, stop it but
    # do not remove it.
    if not keep:
        if start_sandbox or create_sandbox:
            click_ctx.invoke(cli_sandbox_stop, name=name)
        if create_sandbox:
            click_ctx.invoke(cli_sandbox_remove, name=name, custom_data_dir=data_dir)

    # click ignores the return value of a command, so exit explicitly to give the
    # exit code of the test script
    sys.exit(result.returncode)
