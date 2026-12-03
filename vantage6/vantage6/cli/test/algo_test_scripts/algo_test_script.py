"""
Default script for ``v6 test client-script``.

It logs in to the sandbox, creates a dataframe for each database label in the task
arguments and runs the tasks. Without arguments, it runs the average algorithm and
checks the result against the average computed from the sandbox data.

Set the environment variables ``V6_SANDBOX_USERNAME`` and ``V6_SANDBOX_PASSWORD`` to
log in without a browser. ``v6 test client-script`` sets them for its sandbox.
"""

import importlib.resources as impresources
import json
import logging
import math
import os
import sys
import time

import pandas as pd
from keycloak import KeycloakError

from vantage6.common import error, info
from vantage6.common.enum import TaskStatus
from vantage6.common.globals import Ports

from vantage6.client import Client

import vantage6.cli.sandbox.data as sandbox_data
import vantage6.cli.test.algo_test_scripts.algo_test_arguments as arguments
from vantage6.cli.globals import DefaultDatasets

log = logging.getLogger(__name__)

USERNAME_ENV_VAR = "V6_SANDBOX_USERNAME"
PASSWORD_ENV_VAR = "V6_SANDBOX_PASSWORD"  # nosec B105: name of an env var

# algorithm that creates a dataframe from a CSV file
EXTRACT_IMAGE = "ghcr.io/vantage6/algorithm/extract-basics:latest"
EXTRACT_METHOD = "read_csv"


def authenticate(client: Client) -> None:
    """
    Log in with username and password if they are set in the environment, otherwise
    through the browser.

    Parameters
    ----------
    client : Client
        The client to authenticate.
    """
    username = os.environ.get(USERNAME_ENV_VAR)
    password = os.environ.get(PASSWORD_ENV_VAR)
    if username and password:
        try:
            client.authenticate_sandbox_user(username, password)
        except (KeycloakError, RuntimeError) as exc:
            error(
                f"Could not log in with the username and password from the env: {exc}"
            )
            sys.exit(1)
    else:
        client.authenticate()
    if client.whoami is None:
        error("Could not log in. Please check if a sandbox is running.")
        sys.exit(1)


def get_store_id(client: Client, collaboration_id: int) -> int | None:
    """Get the ID of the first algorithm store of the collaboration, if any."""
    stores = client.store.list(collaboration=collaboration_id)["data"]
    return stores[0]["id"] if stores else None


def create_dataframes(client: Client, task_args: dict, store_id: int | None) -> dict:
    """
    Create a dataframe for each database that is given by label, and refer to the
    dataframe in the task arguments instead.

    Parameters
    ----------
    client : Client
        The authenticated client.
    task_args : dict
        The arguments for ``client.task.create``.
    store_id : int | None
        The algorithm store to retrieve the extraction algorithm from.

    Returns
    -------
    dict
        The task arguments, with dataframe IDs instead of database labels.
    """
    task_args = dict(task_args)
    session_id = task_args.setdefault("session", 1)
    databases = []
    for database in task_args.get("databases") or []:
        if "label" not in database:
            databases.append(database)
            continue
        info(f"Creating dataframe for database '{database['label']}'")
        dataframe = client.dataframe.create(
            label=database["label"],
            image=EXTRACT_IMAGE,
            method=EXTRACT_METHOD,
            arguments={},
            session=session_id,
            store=store_id,
            # dataframe names must be unique within a session
            name=f"{database['label']}_{int(time.time() * 1000)}",
        )
        if "last_session_task" not in dataframe:
            error(f"Could not create the dataframe: {dataframe.get('msg', dataframe)}")
            sys.exit(1)
        extraction_task_id = dataframe["last_session_task"]["id"]
        client.wait_for_results(extraction_task_id)
        if client.task.get(extraction_task_id)["status"] != TaskStatus.COMPLETED:
            error(
                f"Creating the dataframe for '{database['label']}' failed. Check "
                f"the logs of task {extraction_task_id}."
            )
            sys.exit(1)
        databases.append({"dataframe_id": dataframe["id"]})
    task_args["databases"] = databases
    return task_args


def create_and_run_task(
    client: Client, task_args: dict, algo_name: str = "algorithm"
) -> dict:
    """
    Create and run a task, and check that it completed.

    Parameters
    ----------
    client : Client
        The authenticated client.
    task_args : dict
        The arguments to pass to ``client.task.create``.
    algo_name : str, optional
        The name of the algorithm for logging purposes. Default is "algorithm".

    Returns
    -------
    dict
        The results of the task, with the result of each run in ``data``.
    """
    store_id = task_args.get("store") or get_store_id(
        client, task_args["collaboration"]
    )
    task_args = create_dataframes(client, task_args, store_id)
    if store_id is not None:
        task_args.setdefault("store", store_id)

    task = client.task.create(**task_args)
    task_id = task["id"]
    results = client.wait_for_results(task_id)

    status = client.task.get(task_id)["status"]
    if status != TaskStatus.COMPLETED:
        error(
            f"Task for {algo_name} finished with status '{status}'. Check the logs "
            f"of task {task_id} for more information."
        )
        sys.exit(1)
    info(f"Task for {algo_name} completed successfully.")
    return results


def check_average(results: dict) -> None:
    """
    Check the result of the default average task against the average of the data
    that the sandbox nodes share between them.

    Parameters
    ----------
    results : dict
        The results of the average task.
    """
    column = arguments.average["arguments"]["column_name"]
    data_file = impresources.files(sandbox_data) / DefaultDatasets.OLYMPIC_ATHLETES
    expected = pd.read_csv(data_file)[column].mean()

    # the central task has a single run, of which the result is the global average,
    # as a JSON string
    try:
        actual = json.loads(results["data"][0]["result"])["average"]
    except (IndexError, KeyError, TypeError, json.JSONDecodeError):
        error(f"Unexpected result of the average task: {results}")
        sys.exit(1)

    if not math.isclose(actual, expected, rel_tol=1e-9):
        error(f"Average is {actual}, expected {expected}")
        sys.exit(1)
    info(f"Average is {actual}, as expected.")


def run_test(custom_args: dict | None = None) -> None:
    """
    Run a test by creating and running tasks using the provided arguments.

    Parameters
    ----------
    custom_args : dict, optional
        The arguments to pass to the task creation method. If not provided,
        the arguments from the `arguments` module are used.
    """
    client = Client(
        hq_url=f"http://localhost:{Ports.SANDBOX_HQ}/hq",
        auth_url=f"http://localhost:{Ports.SANDBOX_AUTH}",
    )
    authenticate(client)

    if custom_args:
        create_and_run_task(client, custom_args)
        return

    for algo, task_args in arguments.args.items():
        info(f"Running task for {algo}")
        results = create_and_run_task(client, task_args, algo)
        if algo == "average":
            check_average(results)


if __name__ == "__main__":
    # check if arguments are provided
    if len(sys.argv) > 1:
        input_string = sys.argv[1].replace("'", '"')
        json_input = json.loads(input_string)
    else:
        json_input = None

    run_test(json_input)
