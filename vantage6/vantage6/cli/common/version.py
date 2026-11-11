import sys

from kubernetes.client import CoreV1Api
from kubernetes.stream import stream

from vantage6.common import error
from vantage6.common.globals import InstanceType

from vantage6.cli.common.utils import (
    find_running_service_names,
    select_running_service,
)
from vantage6.cli.context import get_context
from vantage6.cli.k8s_config import KubernetesConfig, select_k8s_config
from vantage6.cli.utils_kubernetes import get_core_api_with_ssl_handling


def select_running_helm_release(
    instance_type: InstanceType,
    name: str,
    system_folders: bool,
    context: str,
    namespace: str,
    is_sandbox: bool,
) -> str:
    """
    Select the running Helm release of the given instance type.

    Parameters
    ----------
    instance_type : InstanceType
        The type of instance to select
    name : str
        The name of the instance. If not given, the user selects one of the running
        releases.
    system_folders : bool
        Whether to use system folders or not
    context : str
        The Kubernetes context to use
    namespace : str
        The Kubernetes namespace to use
    is_sandbox : bool
        Whether the configuration is a sandbox configuration

    Returns
    -------
    str
        Name of the running Helm release. For HQ and algorithm stores this may be the
        release of the hub they are part of.
    """
    k8s_config = select_k8s_config(
        context=context,
        namespace=namespace,
    )
    running_services = find_running_service_names(
        instance_type=instance_type,
        only_system_folders=False,
        only_user_folders=False,
        k8s_config=k8s_config,
    )

    if not running_services:
        error(f"No running {instance_type.value}s found.")
        sys.exit(1)

    if not name:
        return select_running_service(running_services, instance_type)

    ctx = get_context(instance_type, name, system_folders, is_sandbox=is_sandbox)
    if ctx.helm_release_name not in running_services:
        error(f"The {instance_type.value} {ctx.name} is not running.")
        sys.exit(1)
    return ctx.helm_release_name


def get_version_from_pod(
    helm_release: str,
    k8s_config: KubernetesConfig,
    label_selector: str,
    command: list[str],
) -> str:
    """
    Run a command that prints the version in a pod of a Helm release.

    Parameters
    ----------
    helm_release : str
        Name of the Helm release
    k8s_config : KubernetesConfig
        Kubernetes configuration
    label_selector : str
        Label selector to find the pod
    command : list[str]
        Command that prints the version

    Returns
    -------
    str
        The version printed by the command
    """
    core = get_core_api_with_ssl_handling(context=k8s_config.context)
    pod = _get_pod_name(core, helm_release, k8s_config, label_selector)
    output = _exec_pod_command(
        core,
        pod_name=pod,
        namespace=k8s_config.namespace,
        command=command,
    )
    return output.strip()


def _get_pod_name(
    core: CoreV1Api,
    helm_release: str,
    k8s_config: KubernetesConfig,
    label_selector: str,
) -> str:
    """
    Returns the name of a pod matching the label selector, preferring a Ready pod.
    """
    pods = core.list_namespaced_pod(
        namespace=k8s_config.namespace, label_selector=label_selector
    ).items
    if not pods:
        error(
            f"No pods found for Helm release '{helm_release}' in ns "
            f"'{k8s_config.namespace}'"
        )
        sys.exit(1)
    # Prefer a Ready pod
    for p in pods:
        for cond in p.status.conditions or []:
            if cond.type == "Ready" and cond.status == "True":
                return p.metadata.name
    # Fallback to first pod
    return pods[0].metadata.name


def _exec_pod_command(
    core: CoreV1Api,
    pod_name: str,
    namespace: str,
    command: list[str],
) -> str:
    """
    Executes a command inside the specified pod and returns stdout.
    """
    return stream(
        core.connect_get_namespaced_pod_exec,
        pod_name,
        namespace,
        command=command,
        stderr=True,
        stdin=False,
        stdout=True,
        tty=False,
    )
