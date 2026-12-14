import re
import sys
from typing import Any
from urllib.parse import urlparse

import click
import questionary as q
import yaml
from colorama import Fore, Style

from vantage6.common import error, info
from vantage6.common.globals import (
    InstanceType,
    Ports,
)

from vantage6.cli.algostore.new import algo_store_configuration_questionaire
from vantage6.cli.auth.new import (
    auth_configuration_questionaire,
    global_auth_settings_questionaire,
)
from vantage6.cli.common.new import new
from vantage6.cli.common.utils import store_credentials_in_kubernetes_secrets
from vantage6.cli.context.hub import HubContext
from vantage6.cli.globals import DEFAULT_API_SERVICE_SYSTEM_FOLDERS
from vantage6.cli.hq.new import hq_configuration_questionaire
from vantage6.cli.hub.utils.credentials import (
    HubCredentials,
    HubSecretNames,
    build_hub_secrets,
    extract_auth_credentials,
    extract_hq_credentials,
    extract_store_credentials,
    hub_release_name,
)
from vantage6.cli.hub.utils.enum import AuthCredentials
from vantage6.cli.k8s_config import (
    KubernetesConfig,
    get_k8s_node_names,
    select_k8s_config,
)
from vantage6.cli.utils import prompt_config_name

# One or more DNS labels separated by dots, e.g. 'mydomain.com' or 'localhost'
DOMAIN_PATTERN = re.compile(
    r"([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?",
    re.IGNORECASE,
)


@click.command()
@click.option(
    "-n", "--name", default=None, help="name of the configuration you want to create."
)
@click.option(
    "--system",
    "system_folders",
    flag_value=True,
    help="Use system folders instead of user folders. This is the default",
)
@click.option(
    "--user",
    "system_folders",
    flag_value=False,
    default=DEFAULT_API_SERVICE_SYSTEM_FOLDERS,
    help="Use user folders instead of system folders",
)
@click.option("--context", default=None, help="Kubernetes context to use")
@click.option("--namespace", default=None, help="Kubernetes namespace to use")
def cli_hub_new(
    name: str,
    system_folders: bool,
    context: str | None,
    namespace: str | None,
) -> None:
    """
    Create production-ready configuration for a complete vantage6 hub.

    This will create production-ready configurations for the vantage6 hub's components,
    i.e. HQ, auth, algorithm store, ui, as well as related services such as RabbitMQ
    and Prometheus. Credentials are stored in Kubernetes secrets, which the
    configuration refers to.
    """
    name = prompt_config_name(name)

    if HubContext.config_exists(name, system_folders):
        error(f"Configuration {Fore.RED}{name}{Style.RESET_ALL} already exists!")
        sys.exit(1)

    k8s_cfg = select_k8s_config(context=context, namespace=namespace)

    # get basic general configuration (e.g. URLs for the services)
    info("Starting with the basic configuration...")
    base_config = _get_base_config()

    global_hub_config = _create_hub_config(name, base_config, k8s_cfg)

    # credentials are stored in Kubernetes secrets instead of in the configuration
    secret_names = HubSecretNames.for_hub(name, system_folders)
    keycloak_config = global_hub_config["keycloak"]
    credentials = HubCredentials(
        admin_password=keycloak_config.pop("adminPassword"),
        hq_admin_client_secret=keycloak_config.pop("hqAdminClientSecret"),
        store_admin_client_secret=keycloak_config.pop("storeAdminClientSecret"),
    )
    keycloak_config["credentialsInSecrets"] = True

    # create authentication service configuration
    info("Now, let's setup the authentication service...")
    auth_name = f"{name}-auth"
    auth_credentials = {}
    extra_config = {
        "keycloak": {
            # Keycloak is exposed via a Gateway (TLS terminated at the Gateway)
            "behindGateway": {
                "enabled": True,
                "proxyHeaders": "xforwarded",
                "httpPort": 7680,
            },
            "hostname": base_config["auth_url"],
            "publicClient": {
                "redirectUris": [
                    f"{base_config['ui_url']}",
                ],
            },
        }
    }
    auth_config = new(
        config_producing_func=lambda *args: extract_auth_credentials(
            auth_configuration_questionaire(*args), credentials, secret_names
        ),
        config_producing_func_args=(auth_name, k8s_cfg, auth_credentials, False),
        name=auth_name,
        system_folders=system_folders,
        type_=InstanceType.AUTH,
        extra_config=extra_config,
        save_config_file=False,
    )

    # create hq service configuration
    info("Now, let's setup the vantage6 HQ...")
    hq_name = name
    extra_config = {
        "hq": {
            "logging": {
                "level": base_config["log_level"],
            },
            "cors_allowed_origins": [base_config["ui_url"]],
        },
    }
    if base_config["has_store"]:
        extra_config["hq"]["algorithm_stores"] = [
            {
                "name": base_config["store_name"],
                "url": base_config["store_url"],
                "api_path": "/store",
                "uses_hq_keycloak": True,
            }
        ]
        extra_config["ui"] = {
            "communityStoreApiPath": "/store",
        }
    hq_config = new(
        config_producing_func=lambda *args: extract_hq_credentials(
            hq_configuration_questionaire(*args), credentials, secret_names
        ),
        config_producing_func_args=(hq_name, system_folders),
        name=hq_name,
        system_folders=system_folders,
        type_=InstanceType.HQ,
        extra_config=extra_config,
        save_config_file=False,
    )

    # create algorithm store service configuration
    store_config = None
    auth_config_dict = yaml.safe_load(auth_config)
    if base_config["has_store"]:
        info("Finally, let's setup the algorithm store...")
        store_name = f"{name}-store"
        extra_config = {
            "store": {
                "logging": {
                    "level": base_config["log_level"],
                },
                "api_path": "/store",
                "cors_allowed_origins": [base_config["ui_url"]],
            }
        }
        # the auth configuration renders the SMTP settings in the realm import
        auth_smtp = (
            auth_config_dict.get("keycloak", {})
            .get("realmImport", {})
            .get("smtpServer")
        )
        if auth_smtp is not None:
            extra_config["store"]["smtpServer"] = {
                key: auth_smtp[key]
                for key in (
                    "host",
                    "port",
                    "from",
                    "user",
                    "replyTo",
                    "starttls",
                    "ssl",
                )
                if auth_smtp.get(key) is not None
            }
        store_config = new(
            config_producing_func=lambda *args: extract_store_credentials(
                algo_store_configuration_questionaire(*args), credentials, secret_names
            ),
            config_producing_func_args=(store_name, system_folders),
            name=store_name,
            system_folders=system_folders,
            type_=InstanceType.ALGORITHM_STORE,
            extra_config=extra_config,
            save_config_file=False,
        )

    # create the final hub configuration file
    extra_configs_to_render = {
        "auth_config": auth_config,
        "hq_config": hq_config,
    }
    if store_config is not None:
        extra_configs_to_render["store_config"] = store_config

    store_credentials_in_kubernetes_secrets(
        k8s_cfg,
        build_hub_secrets(
            credentials,
            secret_names,
            hub_release_name(name, system_folders),
            has_store=store_config is not None,
        ),
    )

    new(
        config_producing_func=lambda: global_hub_config,
        config_producing_func_args=(),
        name=name,
        system_folders=system_folders,
        type_=InstanceType.HUB,
        save_config_file=True,
        extra_configs_to_render=extra_configs_to_render,
    )

    _print_credentials_one_time(auth_credentials, credentials)


def _get_base_config() -> dict[str, Any]:
    """
    Get the base configuration for a vantage6 hub's components.
    """
    base_config = {}
    info(
        "Logs and prometheus data can currently only be stored on a specific k8s node."
    )
    k8s_node_names = get_k8s_node_names()
    no_local_storage = "Don't store logs and prometheus data"
    k8s_node_name = q.select(
        "In which k8s node do you want to store logs and prometheus data?",
        choices=[no_local_storage] + k8s_node_names,
        default=k8s_node_names[0],
    ).unsafe_ask()
    if k8s_node_name != no_local_storage:
        base_config["k8sNodeName"] = k8s_node_name
    info("We need you to provide a domain where you will deploy the hub services.")
    info("For instance, the domain 'mydomain.com' will lead to the following URLs:")
    info("Authentication:  https://auth.mydomain.com")
    info("HQ:              https://hq.mydomain.com")
    info("UI:              https://portal.mydomain.com")
    info("Algorithm store: https://store.mydomain.com")
    url_domain = (
        q.text(
            "On what domain will the services be reachable?",
            default="vantage6.ai",
            validate=validate_domain,
        )
        .unsafe_ask()
        .strip()
    )
    base_config["hq_url"] = f"https://hq.{url_domain}"
    base_config["auth_url"] = f"https://auth.{url_domain}"
    base_config["ui_url"] = f"https://portal.{url_domain}"
    base_config["has_store"] = q.confirm(
        "Do you want to use an algorithm store?",
        default=True,
    ).unsafe_ask()
    if base_config["has_store"]:
        base_config["store_url"] = f"https://store.{url_domain}"
        base_config["store_name"] = q.text(
            "What is the name of the algorithm store?",
            default="",
            validate=lambda x: x != "",
        ).unsafe_ask()
    base_config["log_level"] = q.select(
        "What is the log level for the algorithm store?",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        default="INFO",
    ).unsafe_ask()
    return base_config


def validate_domain(domain: str) -> bool | str:
    """
    Check that a domain is a bare domain name, without scheme, port or path.

    Parameters
    ----------
    domain: str
        The domain entered by the user.

    Returns
    -------
    bool | str
        True if the domain is valid, otherwise a message explaining the problem.
    """
    domain = domain.strip()
    if "://" in domain:
        return (
            "Enter only the domain, without 'http://' or 'https://', e.g. "
            "'mydomain.com'"
        )
    if len(domain) > 253 or not DOMAIN_PATTERN.fullmatch(domain):
        return (
            f"'{domain}' is not a valid domain. Enter a domain name without port or "
            "path, e.g. 'mydomain.com'"
        )
    return True


def _create_hub_config(
    name: str, base_config: dict[str, Any], k8s_cfg: KubernetesConfig
) -> dict[str, Any]:
    """
    Create a hub configuration file (YAML) that aggregates the auth, HQ
    and algorithm store configurations, so the sandbox can be deployed
    via the single hub Helm chart.

    Parameters
    ----------
    name: str
        The name of the hub.
    base_config: dict[str, Any]
        The base configuration for the hub.
    k8s_cfg: KubernetesConfig
        The Kubernetes configuration to use.

    Returns
    -------
    dict[str, Any]
        The hub configuration.
    """

    def _hostname_from_url(url: str) -> str:
        parsed = urlparse(url)
        return parsed.hostname or ""

    urls = {
        "external": {
            "auth": base_config["auth_url"],
            "store": base_config.get("store_url", ""),
            # The UI is typically exposed on portal.<domain>
            "ui": base_config["ui_url"],
            "hq": base_config["hq_url"],
        },
        "internal": {
            "auth": (
                f"http://vantage6-{name}-user-hub-kc-service.{k8s_cfg.namespace}.svc"
                f".cluster.local:{Ports.DEV_AUTH.value}"
            ),
            "store": (
                f"http://vantage6-{name}-user-hub-store.{k8s_cfg.namespace}.svc"
                f".cluster.local:{Ports.DEV_ALGO_STORE.value}"
            ),
            "ui": (
                f"http://vantage6-{name}-user-hub-ui.{k8s_cfg.namespace}.svc"
                f".cluster.local:{Ports.DEV_UI.value}"
            ),
            "hq": (
                f"http://vantage6-{name}-user-hub-hq.{k8s_cfg.namespace}.svc"
                f".cluster.local:{Ports.DEV_HQ.value}"
            ),
        },
    }

    hub_gateway = {
        "enabled": True,
        "hosts": {
            "auth": _hostname_from_url(urls["external"]["auth"]),
            "hq": _hostname_from_url(urls["external"]["hq"]),
            "portal": _hostname_from_url(urls["external"]["ui"]),
            "store": _hostname_from_url(urls["external"]["store"]),
        },
        "tls": {
            "mode": "cert-manager",
            "existingSecrets": {
                "auth": "",
                "hq": "",
                "portal": "",
                "store": "",
            },
        },
        "certManager": {
            "enabled": True,
            "clusterIssuer": "letsencrypt-prod",
        },
    }

    keycloak = {
        "url": urls["external"]["auth"],
    } | global_auth_settings_questionaire()

    global_config = {
        "hubGateway": hub_gateway,
        "urls": urls,
        "keycloak": keycloak,
    }
    if base_config.get("k8sNodeName") is not None:
        global_config["k8sNodeName"] = base_config["k8sNodeName"]
    return global_config


def _print_credentials_one_time(
    credentials: dict[AuthCredentials, Any] | None, hub_credentials: HubCredentials
) -> None:
    """
    Print the used credentials one time.

    Parameters
    ----------
    credentials: dict[AuthCredentials, Any] | None
        Dictionary with the credentials for the authentication service.
    hub_credentials: HubCredentials
        Credentials of the hub, including those of the vantage6 admin user
    """
    if not credentials:
        return
    info("--------------------------------")
    info(
        "In setting up the service, you generated credentials that have been stored"
        " in Kubernetes secrets."
    )
    info(
        "Do NOT delete the Kubernetes secrets as long as you use this authentication "
        "service."
    )
    info("This is a one-time print of the credentials. They will not be printed again.")
    info("--------------------------------")
    for credential, value in credentials.items():
        info(f"{credential.description}: {value}")
    info("--------------------------------")
    info("You can login to vantage6 with the following credentials:")
    info(f"Username: {hub_credentials.admin_username}")
    info(f"Password: {hub_credentials.admin_password}")
    info("--------------------------------")
