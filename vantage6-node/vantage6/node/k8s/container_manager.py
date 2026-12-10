import base64
import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
from collections.abc import Callable
from itertools import groupby
from pathlib import Path

from kubernetes import client as k8s_client, config, watch
from kubernetes.client.rest import ApiException
from kubernetes.watch.watch import iter_resp_lines
from socketio import Client as SocketIO

from vantage6.common import logger_name
from vantage6.common.client.node_client import NodeClient
from vantage6.common.dataclass import TaskDB
from vantage6.common.docker.addons import (
    get_digest,
    get_image_name_wo_tag,
)
from vantage6.common.enum import (
    AlgorithmStepType,
    DatabaseMountMode,
    RunStatus,
    TaskDatabaseType,
)
from vantage6.common.globals import (
    DATAFRAME_BETWEEN_GROUPS_SEPARATOR,
    DATAFRAME_WITHIN_GROUP_SEPARATOR,
    DEFAULT_ALPINE_IMAGE,
    DEFAULT_DB_MOUNT_MODE,
    ENV_VAR_EQUALS_REPLACEMENT,
    SESSION_STATE_FILENAME,
    STRING_ENCODING,
    ContainerEnvNames,
    NodePolicy,
)
from vantage6.common.kubernetes.utils import database_env_label

from vantage6.cli.context.node import NodeContext
from vantage6.cli.node.common.task_cleanup import delete_run_related_pods
from vantage6.cli.utils_kubernetes import replace_localhost_for_k8s

from vantage6.node.enum import KillInitiator
from vantage6.node.globals import (
    DATABASE_BASE_PATH,
    DEFAULT_ALGORITHM_GID,
    DEFAULT_ALGORITHM_UID,
    DEFAULT_PROXY_PORT,
    ENV_VARS_NOT_SETTABLE_BY_NODE,
    K8S_EVENT_STREAM_LOOP_TIMEOUT,
    TASK_FILES_ROOT,
    TASK_JOB_INPUT_PATH,
    TASK_JOB_OUTPUT_PATH,
    TASK_JOB_SESSION_FOLDER_PATH,
    TASK_JOB_SESSION_SHARED_FOLDER_PATH,
    TASK_JOB_TMP_PATH,
    TASK_START_RETRIES,
)
from vantage6.node.k8s.data_classes import KilledRun, Result, ToBeKilled
from vantage6.node.k8s.exceptions import (
    DataFrameNotFound,
    PermanentAlgorithmStartFail,
)
from vantage6.node.k8s.jobpod_state_to_run_status_mapper import (
    compute_run_pod_status,
)
from vantage6.node.k8s.network_isolation import validate_algorithm_isolation
from vantage6.node.k8s.run_io import RunIO
from vantage6.node.util import get_parent_id


class ContainerManager:
    def __init__(self, ctx: NodeContext, client: NodeClient):
        """
        Initialization of ``ContainerManager`` that handles communication with the
        Kubernetes cluster.

        Parameters
        ----------
        ctx: NodeContext
            Context object from which some settings are obtained
        """
        self.log = logging.getLogger(logger_name(__name__))
        self.log.debug("Initializing ContainerManager")
        self.ctx = ctx
        self.client = client
        self.socket_io = None
        self.num_active_tasks = 0

        # When a pod runs in Kubernetes with a ServiceAccount, Kubernetes automatically
        # mounts the service account credentials at
        # /var/run/secrets/kubernetes.io/serviceaccount/.
        try:
            config.load_incluster_config()
        except Exception:
            self.log.exception("Error loading Kubernetes configuration")
            raise

        # Get the location where the file is stored on the host system,
        self.host_data_dir = self.ctx.config["task_dir"]

        # needed before the databases are set up, as database copies are chowned
        self._setup_algorithm_security(self.ctx.config)

        self.databases = self._get_database_metadata()

        # before a task is executed it gets exposed to these policies
        self._policies = self._setup_policies(self.ctx.config)

        # K8S Batch API
        self.batch_api = k8s_client.BatchV1Api()
        # K8S Core API instance
        self.core_api = k8s_client.CoreV1Api()
        # namespace to run the tasks in
        self.task_namespace = self.ctx.config["task_namespace"]

        # labels to identify the task jobs of this node
        self.task_job_labels = {"node_id": self.ctx.identifier}
        self.task_job_label_selector = ",".join(
            [f"{k}={v}" for k, v in self.task_job_labels.items()]
        )

        # whether to share or not algorithm logs with HQ
        # TODO: config loading could be centralized in a class, then validate,
        # set defaults, warn about dangers, etc
        self.share_algorithm_logs = self.ctx.config.get("share_algorithm_logs", True)
        if self.share_algorithm_logs:
            self.log.warning("Algorithm logs and errors will be shared with HQ.")

    def set_socket(self, socket_io: SocketIO) -> None:
        """
        Set the socketIO object.
        """
        self.socket_io = socket_io

    def ensure_task_namespace(self) -> bool:
        """
        Ensure that the namespace for the task exists and jobs can be created in it.
        If it does not exist, try to create it

        Returns
        -------
        bool
            True if the namespace exists or was created and is writeable, False
            otherwise
        """
        # TODO consider using hierarchical namespaces, it may be easier to create
        # those in a large cluster environment
        # https://kubernetes.io/blog/2020/08/14/introducing-hierarchical-namespaces/
        task_namespace_exists = False
        try:
            self.core_api.read_namespace(self.task_namespace)
            task_namespace_exists = True
        except ApiException as exc:
            # return False if the namespace exists but we cannot read it
            if exc.status != 404:
                return False

        if not task_namespace_exists:
            self.log.warning(
                "Task namespace '%s' does not exist, creating it now.",
                self.task_namespace,
            )
            namespace = k8s_client.V1Namespace(
                metadata=k8s_client.V1ObjectMeta(name=self.task_namespace)
            )
            try:
                self.core_api.create_namespace(namespace)
            except ApiException as exc:
                self.log.error(
                    "Failed to create task namespace '%s': %s", self.task_namespace, exc
                )
                return False

        # try to see if jobs can be created in the cluster - if not, tasks cannot be
        # created so we return False
        test_pod_name = "v6-test-pod-" + str(uuid.uuid4())
        try:
            self.core_api.create_namespaced_pod(
                namespace=self.task_namespace,
                body=k8s_client.V1Pod(
                    metadata=k8s_client.V1ObjectMeta(name=test_pod_name),
                    spec=k8s_client.V1PodSpec(
                        containers=[
                            k8s_client.V1Container(
                                name="test-container",
                                image=DEFAULT_ALPINE_IMAGE,
                                security_context=self._container_security_context(),
                            )
                        ],
                        security_context=self._pod_security_context(),
                        automount_service_account_token=False,
                    ),
                ),
            )
        except ApiException as exc:
            self.log.error(
                "Failed to create test pod in task namespace '%s': %s",
                self.task_namespace,
                exc,
            )
            return False
        # clean up the test pod
        self.core_api.delete_namespaced_pod(test_pod_name, self.task_namespace)

        return True

    def validate_algorithm_isolation(self) -> tuple[bool, str]:
        """
        Verify that algorithm containers cannot reach the public internet.

        Returns
        -------
        tuple[bool, str]
            (is_isolated, message)
        """
        return validate_algorithm_isolation(
            core_api=self.core_api,
            task_namespace=self.task_namespace,
            log=self.log,
            pod_security_context=self._pod_security_context(),
            container_security_context=self._container_security_context(),
        )

    def _setup_policies(self, config: dict) -> dict:
        """
        Set up policies for the node.

        Parameters
        ----------
        config: dict
            Configuration dictionary

        Returns
        -------
        dict
            Dictionary with the policies
        """
        return config.get("policies") or {}

    def _setup_algorithm_security(self, config: dict) -> None:
        """
        Read the ``algorithm_security`` and ``algorithm_resources`` settings.

        Raises
        ------
        ValueError
            If the settings are invalid
        """
        security = config.get("algorithm_security") or {}
        # TODO v7: remove the run_as_non_root and read_only_root_filesystem options
        # (always enforce them); they only exist for backwards compatibility with
        # algorithm images that assume root.
        self.run_as_non_root = security.get("run_as_non_root", True)
        self.read_only_root_filesystem = security.get("read_only_root_filesystem", True)
        self.algorithm_uid = security.get("uid", DEFAULT_ALGORITHM_UID)
        self.algorithm_gid = security.get("gid", DEFAULT_ALGORITHM_GID)
        for name, value in [
            ("uid", self.algorithm_uid),
            ("gid", self.algorithm_gid),
        ]:
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(
                    f"algorithm_security.{name} must be a positive integer, got "
                    f"'{value}'."
                )

        resources = config.get("algorithm_resources") or {}
        if not isinstance(resources, dict) or any(
            key not in ("requests", "limits") or not isinstance(value, dict)
            for key, value in resources.items()
        ):
            raise ValueError(
                "algorithm_resources may only contain 'requests' and 'limits' mappings."
            )
        self.algorithm_resources = resources

        if not self.run_as_non_root:
            self.log.warning(
                "Algorithm containers run as the user defined in their image, which "
                "is often root."
            )

    def _pod_security_context(self) -> k8s_client.V1PodSecurityContext:
        """Pod security context for algorithm and other task namespace pods."""
        non_root = {}
        if self.run_as_non_root:
            non_root = {
                "run_as_non_root": True,
                "run_as_user": self.algorithm_uid,
                "run_as_group": self.algorithm_gid,
            }
        return k8s_client.V1PodSecurityContext(
            seccomp_profile=k8s_client.V1SeccompProfile(type="RuntimeDefault"),
            **non_root,
        )

    def _container_security_context(self) -> k8s_client.V1SecurityContext:
        """Container security context for algorithm and other task namespace pods."""
        return k8s_client.V1SecurityContext(
            allow_privilege_escalation=False,
            capabilities=k8s_client.V1Capabilities(drop=["ALL"]),
            read_only_root_filesystem=self.read_only_root_filesystem,
        )

    def _grant_algorithm_access(self, path: Path | str) -> None:
        """
        Make a file or folder created by the node writable for the algorithm user.
        """
        if not self.run_as_non_root:
            return
        try:
            os.chown(path, self.algorithm_uid, self.algorithm_gid)
        except OSError as exc:
            self.log.warning(
                "Could not make '%s' writable for algorithm user %s: %s",
                path,
                self.algorithm_uid,
                exc,
            )

    def _get_image_pull_policy(self) -> str:
        """
        Determine the Kubernetes image pull policy from the node's policies.

        Returns
        -------
        str
            "Always" if the algorithm image must always be pulled (the
            default), otherwise "IfNotPresent" so a locally built image can
            be used without a registry.
        """
        require_algorithm_pull = self._policies.get(
            NodePolicy.REQUIRE_ALGORITHM_PULL.value, True
        )
        return "Always" if require_algorithm_pull else "IfNotPresent"

    def _get_database_metadata(self) -> dict:
        """
        Collect information about the databases.

        This function will return a dictionary with contains a key for every data
        source. Each key will have a dictionary with the following keys:
        - uri: the URI of the database
        - local_uri: the local URI of the database
        - is_file: whether the database is a file
        - is_dir: whether the database is a directory
        - type: the type of the database
        - env: the environment variables to be passed to the algorithm container
        - mount_mode: how a file/folder database is mounted in algorithm containers.
          Ignored for service-based databases.

        It reads these from the environment variables that are passed to the node.

        File databases in 'copy' mount mode are copied to the task directory, so that
        algorithms never get write access to the original file.

        Returns
        -------
        dict
            Dictionary with the information about the databases

        Examples
        --------
        When the environment variables are set as follows:
        ```bash
        DATABASE_LABELS="db1"
        DATABASE_DB1_URI="postgresql://user:password@host:port/db"
        DATABASE_DB1_TYPE="sql"
        DATABASE_DB1_SOME_OTHER_KEY="some_other_value"
        ```

        The function will return the following dictionary:
        ```python
        >>> self._get_database_metadata()
        {
            "db1": {
                "uri": "postgresql://user:password@host:port/db",
                "local_uri": "/data/db1",
                "is_file": false,
                "is_dir": false,
                "type": "sql",
                "env": {
                    "some_other_key": "some_other_value",
                },
                "mount_mode": "ro",
            }
        }
        ```
        """
        db_labels = [
            label.strip()
            for label in os.environ.get("DATABASE_LABELS", "").split(",")
            if label.strip()
        ]
        if not db_labels:
            self.log.warning("No databases found in the environment variables")
            return {}

        databases = {}
        for label in db_labels:
            env_label = database_env_label(label)
            # The URI on the host system. This can either be a path to a file or folder
            # or an address to a service.
            uri_env_var = f"DATABASE_{env_label}_URI"
            uri = os.environ.get(uri_env_var, "")

            db_type_env_var = f"DATABASE_{env_label}_TYPE"
            db_type = os.environ.get(db_type_env_var, "")

            mount_mode_env_var = f"DATABASE_{env_label}_MOUNT_MODE"
            mount_mode = os.environ.get(mount_mode_env_var, DEFAULT_DB_MOUNT_MODE)
            mount_mode = mount_mode.lower()
            if mount_mode not in DatabaseMountMode.list():
                raise ValueError(
                    f"Invalid mount_mode '{mount_mode}' for database '{label}'. "
                    f"Supported values are: {', '.join(DatabaseMountMode.list())}."
                )
            mount_mode = DatabaseMountMode(mount_mode)
            # In case we are dealing with a file or directory and when running the node
            # instance in a POD, our internal path to that file or folder is different.
            # At this point we are not sure what the type of database is so we just
            # see wether it exists or not. In case it does, we create a `local_uri` that
            # points to the file or folder in the POD. We keep the original URI as we
            # need it when we are creating new volume mounts for the algorithm
            # containers
            local_uri = uri
            # Note that this path is specified in the helm chart so that we should be
            # able to find the database here.
            tmp_uri = Path(DATABASE_BASE_PATH) / f"{label}.{db_type}"

            db_is_file = tmp_uri.exists() and tmp_uri.is_file()
            db_is_dir = tmp_uri.exists() and tmp_uri.is_dir()

            if db_is_file or db_is_dir:
                local_uri = str(tmp_uri)

            if db_is_file and mount_mode == DatabaseMountMode.COPY:
                # Algorithms get the copy mounted instead of the original file
                uri = self._copy_database_file(label, tmp_uri)

            # Get additional environment variables and remove the DATABASE_[LABEL]_
            # prefix
            env = {}
            for key in os.environ:
                if key.startswith(f"DATABASE_{env_label}_") and key not in [
                    uri_env_var,
                    db_type_env_var,
                    mount_mode_env_var,
                ]:
                    env[key.replace(f"DATABASE_{env_label}_", "")] = os.environ[key]

            databases[label] = TaskDB(
                label=label,
                uri=uri,
                local_uri=local_uri,
                is_file=db_is_file,
                is_dir=db_is_dir,
                type=db_type,
                env=env,
                mount_mode=mount_mode,
            )

        self.log.debug("Databases: %s", databases)
        return databases

    def _copy_database_file(self, label: str, db_path: Path) -> str:
        """
        Copy a file database to the task directory.

        Parameters
        ----------
        label: str
            Label of the database
        db_path: Path
            Path to the database file inside the node pod

        Returns
        -------
        str
            Path to the copy on the host system
        """
        relative_path = Path("databases") / db_path.name
        copy_path = Path(TASK_FILES_ROOT) / relative_path
        copy_path.parent.mkdir(parents=True, exist_ok=True)
        self.log.info("Copying database '%s' to %s", label, copy_path)
        shutil.copy(db_path, copy_path)
        self._grant_algorithm_access(copy_path)
        return str(Path(self.host_data_dir) / relative_path)

    def run(
        self,
        run_id: int,
        task_info: dict,
        image: str,
        function_arguments: bytes,
        session_id: int,
        token: str,
        databases_to_use: list[dict],
        action: AlgorithmStepType,
        on_status_change: Callable[[RunStatus], None],
    ) -> RunStatus:
        """
        Run a vantage6 algorithm on the Kubernetes cluster.

        Parameters
        ----------
        run_id: int
            Algorithm run ID
        task_info: dict
            Dictionary with task information *** Includes parent-algorithm id
        image: str
            Docker image name
        function_arguments: bytes
            Base64-encoded arguments that can be read by the function
        session_id: int
            ID of the session
        token: str
            Bearer token that the container can use
        databases_to_use: list[dict]
            Metadata of the databases to use.
        action: AlgorithmStepType
            The action to perform
        on_status_change: Callable[[RunStatus], None]
            Called whenever the run changes status while the algorithm is being
            started. Not called with the final status that is returned here.

        Returns
        -------
        RunStatus
            Returns the status of the run
        """
        init_org_id = task_info["init_org"]["id"]
        self.log.debug(
            "[Algorithm run %s - requested by org %s] Setting up algorithm run",
            run_id,
            init_org_id,
        )
        # In case we are dealing with a data-extraction or prediction task, we need to
        # know the dataframe that is being created or modified by the algorithm.
        df_details = task_info.get("dataframe", {})

        run_io = RunIO(
            run_id,
            session_id,
            action,
            self.client,
            df_details,
            task_dir_extension=self.ctx.config.get("dev", {}).get("task_dir_extension"),
        )

        # Verify that an allowed image is used
        if not self.is_image_allowed(image, task_info):
            self.log.critical(
                "[Algorithm run %s requested by org %s] Docker image %s is not allowed "
                "on this Node!",
                run_id,
                init_org_id,
                image,
            )
            return RunStatus.NOT_ALLOWED

        # Check that this task is not already running
        if self.is_running(run_io.container_name):
            self.log.warning(
                "[Algorithm run %s requested by org %s] Task is already being "
                "executed, discarding task",
                run_id,
                init_org_id,
            )
            return RunStatus.ACTIVE

        task_id = task_info["id"]
        parent_task_id = get_parent_id(task_info)

        try:
            _volumes, _volume_mounts, env_vars, secrets = self._create_volume_mounts(
                run_io=run_io,
                function_arguments=function_arguments,
                databases_to_use=databases_to_use,
            )
        except PermanentAlgorithmStartFail as e:
            self.log.warning(e)
            return RunStatus.FAILED
        except DataFrameNotFound as e:
            self.log.info(e)
            return RunStatus.DATAFRAME_NOT_FOUND
        except Exception:
            self.log.exception("Unknown error in creating volume mounts")
            return RunStatus.UNKNOWN_ERROR

        # Set environment variables for the algorithm client. This client is used
        # to communicate from the algorithm to HQ through the proxy.
        # The V6_PROXY_HOST env. variable is assumed to be set at this
        # point (no need to check here again), as its presence is validated when the
        # node is initialized (node/__init__.py)
        env_vars[ContainerEnvNames.HOST.value] = os.environ.get("V6_PROXY_HOST")
        env_vars[ContainerEnvNames.PORT.value] = os.environ.get(
            "V6_PROXY_PORT", str(DEFAULT_PROXY_PORT)
        )

        if action == AlgorithmStepType.CENTRAL_COMPUTE:
            secrets[ContainerEnvNames.CONTAINER_TOKEN.value] = token

        self.log.debug(
            "[Algorithm run %s] Setting V6_PROXY_HOST=%s and V6_PROXY_PORT=%s env "
            "variables on the algorithm job pod",
            run_id,
            env_vars[ContainerEnvNames.HOST.value],
            env_vars[ContainerEnvNames.PORT.value],
        )

        env_vars[ContainerEnvNames.API_PATH.value] = ""

        env_vars[ContainerEnvNames.ALGORITHM_METHOD.value] = task_info["method"]
        env_vars[ContainerEnvNames.FUNCTION_ACTION.value] = action.value
        env_vars[ContainerEnvNames.TASK_ID.value] = str(task_id)
        env_vars[ContainerEnvNames.NODE_ID.value] = str(self.client.whoami.id_)
        env_vars[ContainerEnvNames.ORGANIZATION_ID.value] = str(
            self.client.whoami.organization_id
        )
        env_vars[ContainerEnvNames.COLLABORATION_ID.value] = str(
            self.client.collaboration_id
        )

        # Libraries write caches/config to $HOME, which is not writable for a non-root
        # user or with a read-only root filesystem, so point it to the writable /tmp.
        # Not encoded, as these are read by the OS/libraries rather than vantage6.
        unencoded_env_vars = {}
        if self.run_as_non_root or self.read_only_root_filesystem:
            unencoded_env_vars["HOME"] = TASK_JOB_TMP_PATH

        for key, value in self.ctx.config.get("algorithm_env", {}).items():
            if (
                key in env_vars
                or key.upper() in env_vars
                or key.upper() in unencoded_env_vars
            ):
                self.log.warning(
                    "[Algorithm run %s requested by org %s] Environment variable %s"
                    " is requested to be set as algorithm environment variable, but it "
                    "vantage6 infrastructure is already setting it.",
                    run_id,
                    init_org_id,
                    key,
                )
                self.log.warning(
                    "This will result in the algorithm not receiving the correct value,"
                    " which may result in unexpected behavior.",
                )
                continue
            env_vars[key] = value

        # Encode the environment variables to avoid issues with special characters and
        # for security reasons. The environment variables are encoded in base64.
        io_env_vars = []
        env_vars = self._encode_environment_variables(env_vars)
        for key, value in env_vars.items():
            io_env_vars.append(k8s_client.V1EnvVar(name=key, value=value))
        for key, value in unencoded_env_vars.items():
            io_env_vars.append(k8s_client.V1EnvVar(name=key, value=value))
        try:
            self._validate_environment_variables(env_vars)
            self._validate_environment_variables(secrets)
        except PermanentAlgorithmStartFail as e:
            self.log.warning(
                "[Algorithm run %s requested by org %s] Validation of environment "
                "variables failed: %s",
                run_id,
                init_org_id,
                e,
            )
            return RunStatus.FAILED

        if secrets:
            secret = k8s_client.V1Secret(
                metadata=k8s_client.V1ObjectMeta(name=run_io.container_name),
                string_data=secrets,
            )
            self.core_api.create_namespaced_secret(
                namespace=self.task_namespace, body=secret
            )

        # Create a Docker login secret for private Docker registries if any are defined.
        docker_login_secret = None
        if priv_regs := self.ctx.config.get("private_docker_registries"):
            docker_login_secret = self._create_docker_login_secret(
                priv_regs, image, run_io.run_id
            )

        if self.read_only_root_filesystem:
            _volumes.append(
                k8s_client.V1Volume(
                    name="tmp", empty_dir=k8s_client.V1EmptyDirVolumeSource()
                )
            )
            _volume_mounts.append(
                k8s_client.V1VolumeMount(name="tmp", mount_path=TASK_JOB_TMP_PATH)
            )

        container = k8s_client.V1Container(
            name=run_io.container_name,
            image=image,
            image_pull_policy=self._get_image_pull_policy(),
            tty=True,
            volume_mounts=_volume_mounts,
            security_context=self._container_security_context(),
            resources=(
                k8s_client.V1ResourceRequirements(**self.algorithm_resources)
                if self.algorithm_resources
                else None
            ),
            env=io_env_vars,
            env_from=(
                [
                    k8s_client.V1EnvFromSource(
                        secret_ref=k8s_client.V1SecretReference(
                            name=run_io.container_name
                        )
                    )
                ]
                if secrets
                else []
            ),
        )

        task_job_metadata = k8s_client.V1ObjectMeta(
            name=run_io.container_name,
            annotations={
                "run_id": str(run_io.run_id),
                "task_id": str(task_id),
                "task_parent_id": str(parent_task_id) if parent_task_id else "",
                "init_org_id": str(init_org_id),
                "action": action.value,
                "session_id": str(session_id),
                "df_name": df_details.get("name") if df_details else "",
                "df_id": str(df_details.get("id")) if df_details else "",
                "df_label": df_details.get("label") if df_details else "",
            },
            labels=self.task_job_labels,
        )

        image_pull_secrets = None
        if docker_login_secret:
            image_pull_secrets = [
                k8s_client.V1LocalObjectReference(
                    name=docker_login_secret.metadata.name
                )
            ]

        # Define the job
        task_job = k8s_client.V1Job(
            api_version="batch/v1",
            kind="Job",
            metadata=task_job_metadata,
            spec=k8s_client.V1JobSpec(
                template=k8s_client.V1PodTemplateSpec(
                    metadata=k8s_client.V1ObjectMeta(
                        labels={"app": run_io.container_name, "role": action}
                    ),
                    spec=k8s_client.V1PodSpec(
                        containers=[container],
                        volumes=_volumes,
                        restart_policy="Never",
                        image_pull_secrets=image_pull_secrets,
                        security_context=self._pod_security_context(),
                        automount_service_account_token=False,
                    ),
                ),
                backoff_limit=TASK_START_RETRIES,
            ),
        )

        self.log.info(
            "[Algorithm run %s requested by org %s] Creating namespaced K8S job for"
            " task_id=%s.",
            run_id,
            init_org_id,
            task_id,
        )
        self.batch_api.create_namespaced_job(
            namespace=self.task_namespace, body=task_job
        )

        # Kubernetes will automatically retry the job ``backoff_limit`` times. According
        # to the Pod's backoff failure policy, it will have a failed status only after
        # the last failed retry.

        # Wait until the POD is running. The following method is blocking until the POD
        # is running or
        # TODO we could make this non-blocking by keeping track of the started jobs
        #     and checking their status in a separate thread
        # TODO in the previous `DockerTaskManager` a few checks where performed to
        #      tackle any issues with the prerequisites. For example it checked wether
        #      the dataframe requested by the user was available. We should re-implement
        #      these checks here.

        # stackoverflow.com/questions/57563359/how-to-properly-update-the-status-of-a-job
        # kubernetes.io/docs/concepts/workloads/controllers/job/#pod-backoff-failure-
        # policy

        status = self.__wait_until_pod_running(
            run_io=run_io,
            label=f"app={run_io.container_name}",
            on_status_change=on_status_change,
        )

        # start streaming logs to HQ
        self._stream_logs(run_io=run_io)

        self.num_active_tasks += 1

        return status

    def _create_docker_login_secret(
        self, priv_regs: list[dict], image: str, run_id: int
    ) -> k8s_client.V1Secret | None:
        """
        Create a Docker login secret.
        """

        dockerconfig = {
            "auths": {
                reg["registry"]: {
                    "username": reg["username"],
                    "password": reg["password"],
                    "auth": base64.b64encode(
                        f"{reg['username']}:{reg['password']}".encode()
                    ).decode(),
                }
                for reg in priv_regs
            }
        }

        secret = k8s_client.V1Secret(
            metadata=k8s_client.V1ObjectMeta(
                name=f"docker-login-secret-run-id-{run_id}",
                namespace=self.task_namespace,
            ),
            type="kubernetes.io/dockerconfigjson",
            string_data={".dockerconfigjson": json.dumps(dockerconfig)},
        )

        try:
            self.core_api.create_namespaced_secret(
                namespace=self.task_namespace, body=secret
            )
        except Exception as exc:  # noqa: BLE001
            self.log.error(
                f"Error creating Docker login secret for image {image}: {exc}"
            )
            return None
        return secret

    def _stream_logs(self, run_io: RunIO) -> None:
        """
        Stream logs to HQ.

        Parameters
        ----------
        run_io: RunIO
            RunIO object that contains information about the run
        """
        self.log.info(f"Starting thread to stream logs for run {run_io.run_id}")
        thread = threading.Thread(target=self.__log_stream, args=(run_io,))
        thread.start()

    def __log_stream(self, run_io: RunIO) -> None:
        """
        Stream logs to HQ.

        Parameters
        ----------
        run_io: RunIO
            RunIO object that contains information about the run
        """
        if not self.share_algorithm_logs:
            self.log.info(
                "Algorithm logs will not be shared with HQ for run %s because "
                "share_algorithm_logs is disabled.",
                run_io.run_id,
            )
            return

        response = None
        try:
            pod_list = self.core_api.list_namespaced_pod(
                namespace=self.task_namespace,
                label_selector=f"app={run_io.container_name}",
            ).items
            if not len(pod_list):
                self.log.error(f"No POD found for run {run_io.run_id}")
                return

            pod = pod_list[0]
            # Follow the log directly instead of with watch.Watch().stream(). Watch
            # detects from the docstring whether a method takes `follow`, which fails
            # for this method in recent kubernetes clients (e.g. 36.0.2): it then
            # passes `watch=True`, which read_namespaced_pod_log rejects.
            response = self.core_api.read_namespaced_pod_log(
                name=pod.metadata.name,
                namespace=self.task_namespace,
                follow=True,
                _preload_content=False,
            )
            for log_line in iter_resp_lines(response):
                self.socket_io.emit(
                    "algorithm_log",
                    {"run_id": run_io.run_id, "log": log_line},
                    namespace="/tasks",
                )
        except Exception as e:  # noqa: BLE001
            self.log.error(f"Error while streaming logs for run {run_io.run_id}: {e}")
        finally:
            if response is not None:
                response.release_conn()

    def __wait_until_pod_running(
        self,
        run_io: RunIO,
        label: str,
        on_status_change: Callable[[RunStatus], None],
    ) -> RunStatus:
        """"
        This method monitors the status of a Kubernetes POD created by a task job and
        waits until it transitions to a 'Running' state or another terminal state
        (e.g., 'Failed', 'Succeeded') for up to K8S_EVENT_STREAM_LOOP_TIMEOUT seconds.
        After the timeout, this method will have additional status-event waiting windows
        only if the reason for such timeout is an (large) image that is already being
        pulled.

                               - Succeeded
                              /
        Pending - Running ------ Failed
                              \
                               - Unknown

        Parameters
        ----------
        run_io: RunIO
            RunIO object that contains information about the run
        label : str
            Label selector to identify the POD associated with the task job.
        on_status_change: Callable[[RunStatus], None]
            Called whenever the pod changes to a status that is not final yet, such as
            RunStatus.PULLING_IMAGE.

        Returns
        -------
        RunStatus
            The status of the run:
            - RunStatus.ACTIVE: If the pod is already with a Running status
            - RunStatus.FAILED: If the pod reported a Failed status
            - RunStatus.NO_DOCKER_IMAGE: If the pod is pending due to a missing or
              problematic Docker image.
            - RunStatus.CRASHED: If the pod is still in pending status but has reported
              a runtime crash.
            - RunStatus.UNKNOWN_ERROR: If the pod is in an unexpected or unknown state.
            - RunStatus.COMPLETED: Not expected to happen but still possible: the task
              pod is reported as Succeded shortly after being created.
        """

        # Wait until the POD is created
        w = watch.Watch()

        last_reported_status: RunStatus | None = None

        def report_intermediate_status(status: RunStatus) -> None:
            """Report a non-final status, skipping repeats: the pod event stream
            fires on every pod update, and each report is a request to HQ."""
            nonlocal last_reported_status
            if status == last_reported_status:
                return
            last_reported_status = status
            on_status_change(status)

        try:
            while True:
                # Non-busy waiting for status changes on the task pod through K8S' event
                # stream watch. This inner for loop will process events until a terminal
                # status is identifed (Running, Failed, Succeded) or timeout_seconds is
                # reached.
                #
                # Given that after the timeout the status would be uncertain, the task
                # pod status is checked (directly) again to decide whether a new
                # stream-watch iteration is performed (e.g, an image may be too large),
                # or an error is reported.
                for event in w.stream(
                    func=self.core_api.list_namespaced_pod,
                    namespace=self.task_namespace,
                    label_selector=label,
                    timeout_seconds=K8S_EVENT_STREAM_LOOP_TIMEOUT,
                ):
                    pod = event["object"]

                    pod_phase: RunStatus = compute_run_pod_status(
                        pod=pod,
                        label=label,
                        log=self.log,
                        task_namespace=self.task_namespace,
                    )

                    if pod_phase == RunStatus.ACTIVE or RunStatus.has_finished(
                        pod_phase
                    ):
                        return pod_phase

                    report_intermediate_status(pod_phase)

                # POD event-watch TIMEOUT (timeout_seconds) was reached.
                self.log.debug(
                    "Task run (label %s, namespace %s) event stream timeout reached. "
                    "Checking the cause...",
                    label,
                    self.task_namespace,
                )

                # Getting the POD again to check its post-timeout status
                pod_list = self.core_api.list_namespaced_pod(
                    namespace=self.task_namespace, label_selector=label
                ).items
                if not pod_list or len(pod_list) == 0:
                    self.log.error(f"No POD found for run {run_io.run_id}")
                    return RunStatus.UNKNOWN_ERROR
                pod = pod_list[0]

                pod_phase: RunStatus = compute_run_pod_status(
                    pod=pod,
                    label=label,
                    log=self.log,
                    task_namespace=self.task_namespace,
                )

                # Keep watching if the pod has not started yet, e.g. because a
                # large image is still being pulled.
                if pod_phase == RunStatus.ACTIVE or RunStatus.has_finished(pod_phase):
                    return pod_phase

                report_intermediate_status(pod_phase)

                self.log.debug(
                    "Task run (label %s, namespace %s) still pulling the algorithm "
                    "image. Waiting again for a new status update...",
                    label,
                    self.task_namespace,
                )

        finally:
            w.stop()

    def _create_run_mount(
        self,
        volume_name: str,
        host_path: str | Path,
        mount_path: str,
        type_: str | None = None,
        read_only: bool = False,
    ) -> tuple[k8s_client.V1Volume, k8s_client.V1VolumeMount]:
        """
        Create a volume and its corresponding volume mount

        Parameters
        ----------
        volume_name: str
            Name of the volume
        host_path: str | Path
            Path to the host, could be a file or a folder
        mount_path: str
            Path where the ``host_path`` is going to be mounted
        type_: str, optional
            Type of the volume
        read_only: bool
            Whether the volume is read-only or not in the mount

        Returns
        -------
        V1Volume, V1VolumeMount
            Tuple with the volume and volume mount
        """
        host_path = str(host_path)

        volume = k8s_client.V1Volume(
            name=volume_name,
            host_path=k8s_client.V1HostPathVolumeSource(path=host_path, type=type_),
        )

        vol_mount = k8s_client.V1VolumeMount(
            name=volume_name,
            mount_path=mount_path,
            read_only=read_only,
        )

        return (volume, vol_mount)

    def _create_volume_mounts(
        self,
        run_io: RunIO,
        function_arguments: bytes,
        databases_to_use: list[dict],
    ) -> tuple[
        list[k8s_client.V1Volume],
        list[k8s_client.V1VolumeMount],
        dict[str, str],
        dict[str, str],
    ]:
        """
        Create all volumes and volume mounts required by the algorithm run.

        Parameters
        ----------
        run_io: RunIO
            RunIO object that contains information about the run
        function_arguments: bytes
            Base64-encoded arguments that can be read by the function
        databases_to_use: list[dict]
            Metadata of the databases to use.

        Returns
        -------
        Tuple[
            list[client.V1Volume],
            list[client.V1VolumeMount],
            dict[str, str],
            dict[str, str],
        ]
            a tuple with (1) the created volume names and (2) their corresponding volume
            mounts and (3) the list of the environment variables required by the
            algorithms to use such mounts and (4) the secrets to be passed to the
            container.

        Notes
        -----
        In this method volume-claims could be used instead of 'host_path' volumes to
        decouple vantage6 file management from the storage provider (NFS, GCP, etc).
        However, persistent-volumes (from which volume-claims are be created), present
        a risk when used on local file systems. In particular, if two VC are created
        from the same PV, both would end sharing the same files. e.g. define the volume
        for temporal data:

        ```python
        tmp_volume = client.V1Volume(
            name=f'task-{str_run_id}-tmp',
            persistent_volume_claim=client.V1PersistentVolumeClaimVolumeSource(
                claim_name=tmp_vol_name
            )
        )
        ```
        """
        volumes: list[k8s_client.V1Volume] = []
        vol_mounts: list[k8s_client.V1VolumeMount] = []

        # Create algorithm's input and output files before creating volume mounts with
        # them (relative to the node's file system: task pod or host)
        input_file_path, output_file_path = run_io.create_files(function_arguments, b"")
        self._grant_algorithm_access(run_io.output_file)
        self._grant_algorithm_access(
            run_io.session_file_manager.local_session_shared_folder
        )

        # Create the volumes and corresponding volume mounts for the input and output
        # files.
        output_volume, output_mount = self._create_run_mount(
            volume_name=run_io.output_volume_name,
            host_path=Path(self.host_data_dir) / output_file_path,
            mount_path=TASK_JOB_OUTPUT_PATH,
            type_="File",
            read_only=False,
        )

        input_volume, input_mount = self._create_run_mount(
            volume_name=run_io.input_volume_name,
            host_path=Path(self.host_data_dir) / input_file_path,
            type_="File",
            mount_path=TASK_JOB_INPUT_PATH,
            read_only=True,
        )

        # The session folder is only written by the node, algorithms only read it
        session_volume, session_mount = self._create_run_mount(
            volume_name=run_io.session_name,
            host_path=Path(self.host_data_dir)
            / run_io.session_file_manager.session_folder,
            type_="Directory",
            mount_path=TASK_JOB_SESSION_FOLDER_PATH,
            read_only=True,
        )

        # Algorithms can share files with other tasks in the session via this folder
        shared_volume, shared_mount = self._create_run_mount(
            volume_name=f"{run_io.session_name}-shared",
            host_path=Path(self.host_data_dir)
            / run_io.session_file_manager.session_shared_folder,
            type_="Directory",
            mount_path=TASK_JOB_SESSION_SHARED_FOLDER_PATH,
            read_only=False,
        )

        volumes.extend([output_volume, input_volume, session_volume, shared_volume])
        vol_mounts.extend([output_mount, input_mount, session_mount, shared_mount])

        # The environment variables are expected by the algorithm containers in order
        # to access the input and output files.
        environment_variables = {
            ContainerEnvNames.OUTPUT_FILE.value: TASK_JOB_OUTPUT_PATH,
            ContainerEnvNames.INPUT_FILE.value: TASK_JOB_INPUT_PATH,
            # TODO we only do not need to pass this when the action is `data extraction`
            ContainerEnvNames.SESSION_FOLDER.value: TASK_JOB_SESSION_FOLDER_PATH,
            ContainerEnvNames.SESSION_FILE.value: os.path.join(
                TASK_JOB_SESSION_FOLDER_PATH,
                run_io.session_file_manager.session_state_file_name,
            ),
            ContainerEnvNames.SESSION_SHARED_FOLDER.value: (
                TASK_JOB_SESSION_SHARED_FOLDER_PATH
            ),
        }

        # Some environment variables should be passed as secrets because they are
        # sensitive.
        secrets = {}

        # Bind-mounting all the CSV files (read only) defined on the configuration file
        # TODO bind other input data types
        # TODO include only the ones given in the 'databases_to_use parameter
        # TODO distinguish between the different actions
        if run_io.action == AlgorithmStepType.DATA_EXTRACTION:
            # In case we are dealing with a file based database, we need to create an
            # additional volume mount for the database file. In case it is an URI the
            # URI should be reachable from the container.
            self._validate_source_database(databases_to_use)
            # A always has 1 source database to use in the extraction step. This
            # is validated in the previous method.
            source_database = databases_to_use[0]
            db: TaskDB = self.databases[source_database["label"]]
            if db.is_file or db.is_dir:
                if db.mount_mode == DatabaseMountMode.READ_ONLY:
                    self.log.info(
                        f"Binding database {source_database['label']} as read-only"
                    )
                elif db.is_file:
                    self.log.info(
                        f"Binding copy of database {source_database['label']} as "
                        "read-write"
                    )
                else:
                    self.log.info(
                        f"Binding database {source_database['label']} as read-write"
                    )
                db_volume, db_mount = self._create_run_mount(
                    volume_name=f"task-{run_io.run_id}-db-{source_database['label']}",
                    host_path=db.uri,
                    mount_path=db.local_uri,
                    type_="File" if db.is_file else "Directory",
                    read_only=db.mount_mode == DatabaseMountMode.READ_ONLY,
                )
                volumes.append(db_volume)
                vol_mounts.append(db_mount)

            environment_variables[ContainerEnvNames.DATABASE_URI.value] = db.local_uri
            environment_variables[ContainerEnvNames.DATABASE_TYPE.value] = db.type

            # additional environment variables for the database. These will be stored
            # as {PREFIX}{KEY}=value in the container. These are read by the
            # `@source_database` decorator in the (data extraction) algorithm.
            if db.env:
                for key in db.env:
                    env_key = f"{ContainerEnvNames.DB_PARAM_PREFIX.value}{key.upper()}"
                    secrets[env_key] = db.env[key]

        else:
            # In the other cases (preprocessing, compute, ...) we are dealing with a
            # dataframe in a session. So we only need to validate that the dataframe is
            # available in the session.
            self._validate_dataframes(databases_to_use, run_io)

            # group and sort on the position of the database in the argument list
            databases_to_use_sorted = sorted(
                databases_to_use, key=lambda x: x["position"]
            )
            grouped_databases = groupby(
                databases_to_use_sorted, key=lambda x: x["position"]
            )

            # # Groups are separated by ';' and the dataframes are separated by ','
            # # so we need to join the dataframes and the groups
            environment_variables[ContainerEnvNames.USER_REQUESTED_DATAFRAMES.value] = (
                DATAFRAME_BETWEEN_GROUPS_SEPARATOR.join(
                    [
                        DATAFRAME_WITHIN_GROUP_SEPARATOR.join(
                            [db["dataframe_name"] for db in db_group]
                        )
                        for _, db_group in grouped_databases
                    ]
                )
            )

        return volumes, vol_mounts, environment_variables, secrets

    def _validate_environment_variables(self, environment_variables: dict) -> None:
        """
        Check whether environment variables don't contain any illegal
        characters

        Parameters
        ----------
        environment_variables: dict
            Environment variables required to run algorithm

        Raises
        ------
        PermanentAlgorithmStartFail
            If environment variables contain illegal characters
        """
        msg = None
        for key in environment_variables:
            if not key.isidentifier():
                msg = (
                    f"Environment variable '{key}' is invalid: environment "
                    " variable names should only contain number, letters and "
                    " underscores, and start with a letter."
                )
            elif key in ENV_VARS_NOT_SETTABLE_BY_NODE:
                msg = (
                    f"Environment variable '{key}' cannot be set: this "
                    "variable is set in the algorithm Dockerfile and cannot "
                    "be overwritten."
                )
            if msg:
                raise PermanentAlgorithmStartFail(msg)

    def _validate_dataframes(self, databases_to_use: list[dict], run_io: RunIO) -> None:
        """
        Validates that all provided databases are of type 'dataframe' and that the
        requested names exist in the session folder.

        Parameters
        ----------
        databases_to_use: list[dict]
            A list of dictionaries where each dictionary represents a database
            with a 'type' and 'label'.
        run_io: RunIO
            RunIO object that contains information about the run

        Raises
        ------
        PermanentAlgorithmStartFail:
            If any database is not of type 'dataframe'.
        DataFrameNotFound:
            If any requested df name is not found in the session folder.
        """

        if not all(df["type"] == TaskDatabaseType.DATAFRAME for df in databases_to_use):
            self.log.error(
                "All databases used in the algorithm must be of type '%s'.",
                TaskDatabaseType.DATAFRAME,
            )
            raise PermanentAlgorithmStartFail()

        # Validate that the requested dataframes exist. At this point they need to as
        # we are about to start the task.
        requested_dataframes = {db["dataframe_name"] for db in databases_to_use}
        available_dataframes = {
            file_.stem
            for file_ in Path(run_io.session_file_manager.local_session_folder).glob(
                "*.parquet"
            )
            if file_.stem != SESSION_STATE_FILENAME
        }
        # check that requested dataframes are a subset of available dataframes
        if requested_dataframes and not requested_dataframes.issubset(
            available_dataframes
        ):
            self.log.error("Requested dataframe(s) not found in session folder.")
            self.log.debug("Requested dataframes: %s", requested_dataframes)
            self.log.debug("Available dataframes: %s", available_dataframes)
            problematic_dfs = requested_dataframes - available_dataframes
            raise DataFrameNotFound(
                f"User requested dataframes '{problematic_dfs}' which are not available"
                " in the session folder. Available dataframes are: "
                f"{available_dataframes}."
            )

    def _validate_source_database(self, databases_to_use: list[dict]) -> None:
        """
        Validates the source database configuration for the data extraction step.
        This method checks if the provided list of databases contains exactly one
        database, and if that database is of type 'source' and exists in the
        available databases.

        Parameters
        ----------
        databases_to_use : list[dict]
            A list of dictionaries where each dictionary represents a database
            configuration.

        Raises
        ------
        PermanentAlgorithmStartFail
            If the validation fails due to any of the conditions not being met.
        """

        ok = True
        if len(databases_to_use) > 1:
            self.log.error("Only one database can be used in the data extraction step.")
            ok = False

        if len(databases_to_use) == 0:
            self.log.error("No database is provided for the data extraction step.")
            ok = False

        source_database = databases_to_use[0]

        if source_database["type"] != TaskDatabaseType.SOURCE:
            self.log.error(
                "The database used in the data extraction step must be of type '%s'.",
                TaskDatabaseType.SOURCE,
            )
            ok = False

        if source_database["label"] not in self.databases:
            self.log.error(
                "The database used in the data extraction step does not exist."
            )
            ok = False

        if not ok:
            raise PermanentAlgorithmStartFail()

    def is_image_allowed(self, evaluated_img: str, task_info: dict) -> bool:
        """
        Checks that the (container) image name is allowed.

        Against a list of regular expressions as defined in the configuration file. If
        no expressions are defined, all container images are accepted.

        Parameters
        ----------
        evaluated_img: str
            URI of the image of which we are checking if it is allowed
        task_info: dict
            Dictionary with information about the task

        Returns
        -------
        bool
            Whether the image is allowed or not
        """
        # check if algorithm matches any of the regex cases
        allowed_algorithms = self._policies.get(NodePolicy.ALLOWED_ALGORITHMS.value)
        allowed_stores = self._policies.get(NodePolicy.ALLOWED_ALGORITHM_STORES.value)
        allow_either_whitelist_or_store = self._policies.get(
            "allow_either_whitelist_or_store", False
        )

        # check if user or their organization is allowed
        allowed_users = self._policies.get(NodePolicy.ALLOWED_USERS.value, [])
        allowed_orgs = self._policies.get(NodePolicy.ALLOWED_ORGANIZATIONS.value, [])
        if allowed_users or allowed_orgs:
            is_allowed = self.client.check_user_allowed_to_send_task(
                allowed_users,
                allowed_orgs,
                task_info["init_org"]["id"],
                task_info["init_user"]["id"],
            )
            if not is_allowed:
                self.log.warning(
                    "A task was sent by a user or organization that this node does not "
                    "allow to start tasks."
                )
                return False

        algorithm_whitelisted = False
        if allowed_algorithms:
            if isinstance(allowed_algorithms, str):
                allowed_algorithms = [allowed_algorithms]
            try:
                evaluated_img_wo_tag = get_image_name_wo_tag(evaluated_img)
            except Exception as exc:  # noqa: BLE001
                self.log.warning(
                    "Could not parse image with name %s: %s",
                    evaluated_img,
                    exc,
                )
                evaluated_img_wo_tag = None
            for allowed_algo in allowed_algorithms:
                if not self._is_regex_pattern(allowed_algo):
                    try:
                        allowed_wo_tag = get_image_name_wo_tag(allowed_algo)
                    except Exception as exc:  # noqa: BLE001
                        self.log.warning(
                            "Could not parse allowed_algorithm policy with name %s: %s",
                            allowed_algo,
                            exc,
                        )
                        self.log.warning("Skipping policy as it cannot be parsed")
                        continue  # skip policy as it cannot be parsed
                    if allowed_algo == evaluated_img:
                        # OK if allowed algorithm and provided algorithm match exactly
                        algorithm_whitelisted = True
                        break
                    elif allowed_algo == evaluated_img_wo_tag:
                        # OK if allowed algorithm is an image name without a tag, and
                        # the provided image is the same but includes extra tag
                        algorithm_whitelisted = True
                        break
                    elif allowed_wo_tag == evaluated_img_wo_tag:
                        # The allowed image and the evaluated image are indeed the same
                        # image but the allowed image only allows certain tags or sha's.
                        # Gather the digests of the images and compare them - if they
                        # are the same, the image is allowed.
                        # Note that by comparing the digests, we also take into account
                        # the situation where e.g. the allowed image has a tag, but the
                        # evaluated image has a sha256.
                        digest_evaluated_image = get_digest(evaluated_img)
                        if not digest_evaluated_image:
                            self.log.warning(
                                "Could not obtain digest for image %s",
                                evaluated_img,
                            )
                        digest_policy_image = get_digest(allowed_algo)
                        if not digest_policy_image:
                            self.log.warning(
                                "Could not obtain digest for image %s", allowed_algo
                            )
                        if (
                            digest_evaluated_image
                            and digest_policy_image
                            and (digest_evaluated_image == digest_policy_image)
                        ):
                            algorithm_whitelisted = True
                            break
                else:
                    expr_ = re.compile(allowed_algo)
                    if expr_.match(evaluated_img):
                        algorithm_whitelisted = True

        store_whitelisted = False
        if allowed_stores:
            # get the store from the task_info
            try:
                store_id = task_info["algorithm_store"]["id"]
            except Exception:  # noqa: BLE001
                store_id = None
            if store_id:
                store_info = self.client.algorithm_store.get(store_id)
                store_from_task = store_info["url"]
                # check if the store matches any of the regex cases
                if isinstance(allowed_stores, str):
                    allowed_stores = [allowed_stores]
                store_url_whitelisted = False
                for allowed_store in allowed_stores:
                    if not self._is_regex_pattern(allowed_store):
                        # check if string matches exactly
                        if allowed_store == store_from_task:
                            store_url_whitelisted = True
                    else:
                        expr_ = re.compile(allowed_store)
                        if expr_.match(store_from_task):
                            store_url_whitelisted = True

                if store_url_whitelisted:
                    # The store's URL is whitelisted, but that alone does not prove
                    # that the evaluated image is actually a registered, approved
                    # algorithm in that store - HQ is the one asserting that
                    # association, and HQ is not fully trusted here. Re-verify
                    # directly with the store itself instead of trusting HQ's claim.
                    #
                    # If the store is registered under a `localhost` URL (dev env)
                    # translate it to an address reachable from inside this pod
                    reachable_store_url = replace_localhost_for_k8s(
                        store_info["url"], os.environ.get("V6_K8S_NODE_NAME") or None
                    )
                    self.client.algorithm_store.url = (
                        f"{reachable_store_url}{store_info['api_path']}"
                    )
                    self.client.algorithm_store.store_id = store_id
                    self.client.algorithm_store.uses_hq_keycloak = bool(
                        store_info.get("uses_hq_keycloak")
                    )
                    algorithm = self.client.algorithm_store.get_algorithm(evaluated_img)
                    if algorithm:
                        store_whitelisted = True
                    else:
                        self.log.warning(
                            "Algorithm store %s did not confirm that image %s is a "
                            "registered, approved algorithm there. Denying the "
                            "allowed_algorithm_stores policy for this image. This "
                            "can also happen if the algorithm store does not yet "
                            "support node verification requests.",
                            store_from_task,
                            evaluated_img,
                        )

        allowed_from_whitelist = not allowed_algorithms or algorithm_whitelisted
        allowed_from_store = not allowed_stores or store_whitelisted
        if allow_either_whitelist_or_store:
            # if we allow an algorithm if it is defined in the whitelist or the store,
            # we return True if either the algorithm or the store is whitelisted
            allowed = allowed_from_whitelist or allowed_from_store
        else:
            # only allow algorithm if it is allowed for both the allowed_algorithms and
            # the allowed_algorithm_stores
            allowed = allowed_from_whitelist and allowed_from_store

        if not allowed:
            self.log.warning(
                "This node does not allow the algorithm %s to run!", evaluated_img
            )

        return allowed

    @staticmethod
    def _is_regex_pattern(pattern: str) -> bool:
        """
        Check if a string just a string or if it is a regex pattern. Note that there is
        no failsafe way to do this so we make a best effort.

        Note, for instance, that if a user provides the allowed algorithm "some.name",
        we will interpret this as a regular string. This prevents that "someXname" is
        allowed as well. The user is thus not able to define a regex pattern with only
        a dot as special character. However we expect that this use case is extremely
        rare - not doing so is likely to lead to regex's that lead to unintended
        algorithms passing the filter criteria.

        Parameters
        ----------
        pattern: str
            String to be checked

        Returns
        -------
        bool
            Returns False if the pattern is a normal string, True if it is a regex.
        """
        # Inspired by
        # https://github.com/corydolphin/flask-cors/blob/a5003f391e56f74f11a3e509cd180787c75eb6b0/flask_cors/core.py#L266
        common_regex_chars = [
            "*",
            "\\",
            "?",
            "$",
            "^",
            "[",
            "]",
            "(",
            ")",
            "{",
            "}",
            "|",
            "+",
        ]
        # Use common characters used in regular expressions as a proxy
        # for if this string is in fact a regex.
        return any(c in pattern for c in common_regex_chars)

    def is_running(self, label: str) -> bool:
        """
        Check if a container is already running for a certain run.

        Parameters
        ----------
        label: str
            Label of the container constructed from the `run_id`

        Returns
        -------
        bool
            Whether or not algorithm container is currently running
        """
        pods = self.core_api.list_namespaced_pod(
            namespace=self.task_namespace,
            label_selector=f"app={label}",
        )
        return bool(pods.items)

    def process_next_completed_run(self) -> Result:
        """
        Wait until a task run is completed and process it.

        This method is blocking until a task run is completed. It checks the status of
        the Kubernetes jobs and returns the results of the first completed task run.
        The results are then sent back to HQ.

        Returns
        -------
        Result
            Result of the completed run
        """
        self.log.info("Waiting for a completed run to process")
        # wait until there is at least one completed job available (successful or
        # failed) other statuses (pending/running/unknown) are ignored
        completed_job = False
        while not completed_job:
            # Get all jobs from the task namespace for this node
            jobs = self.batch_api.list_namespaced_job(
                self.task_namespace, label_selector=self.task_job_label_selector
            )
            if not jobs.items:
                time.sleep(1)
                continue

            # Create a list of failed or succeeded jobs
            finished_jobs = [
                job for job in jobs.items if job.status.succeeded or job.status.failed
            ]

            if not finished_jobs:
                time.sleep(1)
                continue

            # Check if any of the jobs is completed
            for job in finished_jobs:
                annotations = job.metadata.annotations
                # Create helper object to process the output of the job
                run_io = RunIO.from_dict(
                    annotations,
                    self.client,
                    task_dir_extension=self.ctx.config.get("dev", {}).get(
                        "task_dir_extension"
                    ),
                )
                results, status = (
                    run_io.process_output()
                    if job.status.succeeded
                    else (b"", RunStatus.CRASHED)
                )

                logs = self._get_logs(run_io)

                self.log.info(
                    "Sending results of run_id=%s and task_id=%s back to HQ",
                    run_io.run_id,
                    annotations["task_id"],
                )

                parent_id = annotations["task_parent_id"]
                result = Result(
                    run_id=run_io.run_id,
                    task_id=int(annotations["task_id"]),
                    logs=logs,
                    data=results,
                    status=status,
                    parent_id=int(parent_id) if parent_id else None,
                    init_org_id=int(annotations["init_org_id"]),
                )

                self.num_active_tasks -= 1

                delete_run_related_pods(
                    run_id=run_io.run_id,
                    container_name=run_io.container_name,
                    namespace=self.task_namespace,
                    core_api=self.core_api,
                    batch_api=self.batch_api,
                )
                completed_job = True

        return result

    def _get_logs(self, run_io: RunIO) -> str:
        """
        Get the logs generated by the PODs created by a job.
        """
        try:
            logs = self.__get_job_pod_logs(run_io=run_io)
        except Exception as e:  # noqa: BLE001
            self.log.warning(
                f"Error while getting logs of job {run_io.container_name}: {e}"
            )
            logs = ["error while getting logs"]

        # logs are saved as string instead of list[str]
        return "\n".join(logs)

    def __get_job_pod_logs(self, run_io: str) -> list[str]:
        """
        Get the logs generated by the PODs created by a job.

        If there are multiple PODs created by the job (e.g., due to multiple failed
        execution attempts -see backofflimit setting-) all the POD logs are merged as
        one.
        """

        pods_tty_logs = []

        job_selector = f"job-name={run_io.container_name}"
        job_pods_list = self.core_api.list_namespaced_pod(
            self.task_namespace, label_selector=job_selector
        )

        for job_pod in job_pods_list.items:
            self.log.info(
                f"Getting logs from POD {job_pod.metadata.name}, created by job "
                f"{run_io.run_id}"
            )

            pod_log = self.core_api.read_namespaced_pod_log(
                name=job_pod.metadata.name,
                namespace=self.task_namespace,
                _preload_content=True,
            )

            pods_tty_logs.append(
                f"LOGS of POD {job_pod.metadata.name} (created by job "
                f"{run_io.container_name}) \n\n {pod_log} \n\n\n"
            )

        return pods_tty_logs

    def _encode_environment_variables(self, environment_variables: dict) -> dict:
        """
        Encode environment variable values to ensure that special characters
        are not interpretable as code while transferring them to the algorithm
        container.

        Parameters
        ----------
        environment_variables: dict
            Environment variables required to run algorithm

        Returns
        -------
        dict:
            Environment variables with encoded values
        """

        def _encode(string: str) -> str:
            """Encode env var value

            We first encode to bytes, then to b32 and then decode to a string.
            Finally, '=' is replaced by less sensitive characters to prevent
            issues with interpreting the encoded string in the env var value.

            Parameters
            ----------
            string: str
                String to be encoded

            Returns
            -------
            str:
                Encoded string

            Examples
            --------
            >>> _encode("abc")
            'MFRGG!!!'
            """
            return (
                base64.b32encode(string.encode(STRING_ENCODING))
                .decode(STRING_ENCODING)
                .replace("=", ENV_VAR_EQUALS_REPLACEMENT)
            )

        self.log.debug("Encoding environment variables")

        encoded_environment_variables = {}
        for key, val in environment_variables.items():
            encoded_environment_variables[key] = _encode(str(val))
        return encoded_environment_variables

    def cleanup(self) -> None:
        """
        Cleanup kubernetes resources created by the node
        """
        # kill all running algorithm runs
        self._kill_algorithm_runs()

    def kill_algorithm_runs(
        self, kill_list: list[ToBeKilled] | None = None
    ) -> list[KilledRun]:
        """
        Kill algorithm runs currently running on this node.

        Parameters
        ----------
        kill_list: list[ToBeKilled] (optional)
            A list of info on tasks that should be killed. If the list
            is not specified, all running algorithm containers will be killed.

        Returns
        -------
        list[KilledRun]
            List of dictionaries with information on killed tasks
        """
        if not kill_list:
            self.log.warning(
                "Received instruction to kill all algorithms running on this "
                "node. Executing that now..."
            )

        killed_runs = self._kill_algorithm_runs(kill_list=kill_list)

        if len(killed_runs) > 0:
            self.log.warning(
                "Killed the following run ids as instructed via socket: %s",
                ", ".join([str(r.run_id) for r in killed_runs]),
            )
        else:
            self.log.warning("Instructed to kill tasks but none were running")

        return killed_runs

    def _kill_algorithm_runs(
        self,
        kill_list: list[ToBeKilled] | None = None,
        initiator: KillInitiator = KillInitiator.USER,
    ) -> list[KilledRun]:
        """
        Kill tasks specified by a kill list, if they are currently running on
        this node

        Parameters
        ----------
        kill_list: list[ToBeKilled]
            A list of info about tasks that should be killed. If not provided, all
            running algorithms will be killed.

        Returns
        -------
        list[KilledRun]
            List with information on killed tasks
        """

        # filter the kill list to only include tasks running on this node
        if kill_list:
            kill_list = [
                to_kill
                for to_kill in kill_list
                if to_kill.organization_id == self.client.whoami.organization_id
            ]

        # get all jobs running on this node
        current_jobs = self.batch_api.list_namespaced_job(
            self.task_namespace, label_selector=self.task_job_label_selector
        )
        if not current_jobs.items:
            self.log.warning(
                "Received instructions to kill algorithms, but no jobs found running"
                " on this node",
            )
            return []

        # kill the jobs that should be killed
        killed_list: list[KilledRun] = []
        for job in current_jobs.items:
            if self._task_job_should_be_killed(job, kill_list):
                killed_run = self._kill_task_job(job, initiator)
                killed_list.append(killed_run)

        # log warnings if jobs should be killed but are not found
        if kill_list:
            run_ids_killed = [r.run_id for r in killed_list]
            run_ids_to_kill = [r.run_id for r in kill_list]
            for run_id in run_ids_to_kill:
                if run_id not in run_ids_killed:
                    self.log.warning(
                        "Received instruction to kill run_id=%s, but it was not found "
                        "running on this node.",
                        run_id,
                    )

        return killed_list

    def _task_job_should_be_killed(
        self, job: k8s_client.V1Job, kill_list: list[ToBeKilled]
    ) -> bool:
        """
        Check if a task job should be killed

        Parameters
        ----------
        job: k8s_client.V1Job
            Job to check
        kill_list: list[ToBeKilled]
            List of tasks to kill

        Returns
        -------
        bool:
            True if the job should be killed, False otherwise
        """
        if not kill_list:
            return True
        # if kill list is provided, jobs should only be killed if their run_id is in
        # the list and they are running on this node (i.e. organization_id matches)
        return any(
            job.metadata.annotations["run_id"] == str(container_to_kill.run_id)
            and container_to_kill.organization_id == self.client.whoami.organization_id
            for container_to_kill in kill_list
        )

    def _kill_task_job(
        self, job_to_kill: k8s_client.V1Job, initiator: KillInitiator
    ) -> KilledRun:
        """
        Kill a job

        Parameters
        ----------
        job_to_kill: k8s_client.V1Job
            Job to kill
        initiator: KillInitiator
            Initiator of the kill request

        Returns
        -------
        KilledRun:
            Information on the killed run
        """
        self.log.info(
            "Killing for run_id=%s", job_to_kill.metadata.annotations["run_id"]
        )
        run_io = RunIO.from_dict(
            job_to_kill.metadata.annotations,
            self.client,
            task_dir_extension=self.ctx.config.get("dev", {}).get("task_dir_extension"),
        )
        logs = self._get_logs(run_io)
        if initiator == KillInitiator.USER:
            logs += "\n\nAlgorithm was killed by user request."
        elif initiator == KillInitiator.NODE_SHUTDOWN:
            logs += "\n\nAlgorithm was killed because the node was shut down."
        self.num_active_tasks -= 1
        delete_run_related_pods(
            run_id=run_io.run_id,
            container_name=run_io.container_name,
            namespace=self.task_namespace,
            core_api=self.core_api,
            batch_api=self.batch_api,
        )
        annotations = job_to_kill.metadata.annotations
        parent_id = annotations["task_parent_id"]
        return KilledRun(
            run_id=int(annotations["run_id"]),
            task_id=int(annotations["task_id"]),
            parent_id=int(parent_id) if parent_id else None,
            logs=logs,
        )


# TODO we need this code when we move to k8s clusters
# def create_volume(self, volume_name: str) -> None:
#     """
#     This method creates a persistent volume through volume claims. However, this method is not being
#     used yet, as using only host_path volume binds seems to be enough and more convenient
#     (see details on _create_volume_mounts) - this is to be discussed
#     """

#     """
#     @precondition: at least one persistent volume has been provisioned in the (single) kubernetes node

#     """

#     is_valid_vol_name = re.search(
#         "[a-z0-9]([-a-z0-9]*[a-z0-9])?(\\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*",
#         volume_name,
#     )

#     if not is_valid_vol_name:
#         # TODO custom exceptions to decouple codebase from kubernetes
#         raise Exception(f"Invalid volume name; {volume_name}")

#     # create a persistent volume claim with the given name
#     pvc = client.V1PersistentVolumeClaim(
#         api_version="v1",
#         kind="PersistentVolumeClaim",
#         metadata=client.V1ObjectMeta(name=volume_name),
#         spec=client.V1PersistentVolumeClaimSpec(
#             storage_class_name="manual",
#             access_modes=["ReadWriteOnce"],
#             resources=client.V1ResourceRequirements(
#                 # TODO Storage quota to be defined in system properties
#                 requests={"storage": "1Gi"}
#             ),
#         ),
#     )

#     """
#     If the volume was not claimed with the given name yet, there won't be exception.
#     If the volume was already claimed with the same name, (which should not make the function to fail),
#         the API is expected to return an 409 error code.
#     """
#     try:
#         self.core_api.create_namespaced_persistent_volume_claim(self.task_namespace), body=pvc)
#     except client.rest.ApiException as e:
#         if e.status != 409:
#             # TODO custom exceptions to decouple codebase from kubernetes
#             raise Exception(
#                 f"Unexpected kubernetes API error code {e.status}"
#             ) from e
