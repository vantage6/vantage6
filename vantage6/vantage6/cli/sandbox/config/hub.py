from pathlib import Path

from vantage6.common.globals import (
    DEFAULT_HQ_IMAGE,
    DEFAULT_STORE_IMAGE,
    DEFAULT_UI_IMAGE,
    HTTP_LOCALHOST,
    InstanceType,
    Ports,
)

from vantage6.cli.auth.new import parse_database_uri_to_config
from vantage6.cli.common.new import new
from vantage6.cli.k8s_config import KubernetesConfig
from vantage6.cli.sandbox.config.base import BaseSandboxConfigManager
from vantage6.cli.utils_kubernetes import replace_localhost_for_k8s


class SandboxHubConfigManager(BaseSandboxConfigManager):
    """
    Class to store the sandbox configurations.

    Parameters
    ----------
    hub_name : str
        Name of the HQ.
    hq_image : str | None
        Image of the HQ.
    store_image : str | None
        Image of the algorithm store.
    ui_image : str | None
        Image of the UI.
    extra_hq_config : Path | None
        Path to the extra HQ configuration file.
    extra_store_config : Path | None
        Path to the extra algorithm store configuration file.
    k8s_config : KubernetesConfig
        Kubernetes configuration.
    custom_data_dir : Path | None
        Path to the custom data directory. Useful on WSL because of mount issues for
        default directories.
    """

    def __init__(
        self,
        hub_name: str,
        hq_image: str | None,
        store_image: str | None,
        ui_image: str | None,
        extra_hq_config: Path | None,
        extra_store_config: Path | None,
        extra_auth_config: Path | None,
        k8s_config: KubernetesConfig,
        with_prometheus: bool = False,
        custom_data_dir: Path | None = None,
        external_db_uris: dict[str, str] | None = None,
    ) -> None:
        super().__init__(hub_name, custom_data_dir)
        self.hq_image = hq_image
        self.store_image = store_image
        self.ui_image = ui_image
        self.extra_hq_config = extra_hq_config
        self.extra_store_config = extra_store_config
        self.extra_auth_config = extra_auth_config
        self.k8s_config = k8s_config
        self.with_prometheus = with_prometheus
        self.external_db_uris = external_db_uris

        self.auth_config = None
        self.hq_config = None
        self.store_config = None

    def generate_hub_configs(self) -> None:
        """Generates the local sandbox network."""

        self._create_auth_config()

        self._create_hq_config()

        self._create_algo_store_config()

        # Additionally create a single hub configuration that combines the
        # individual auth, HQ and store configurations. This hub values file
        # is used with the parent "hub" Helm chart to deploy all components.
        self._create_hub_config()

    def _create_hub_config(self) -> None:
        """
        Create a hub configuration file (YAML) that aggregates the auth, HQ
        and algorithm store configurations, so the sandbox can be deployed
        via the single hub Helm chart.
        """
        # External URLs as seen from the host
        urls = {
            "external": {
                "auth": f"{HTTP_LOCALHOST}:{Ports.SANDBOX_AUTH.value}",
                "store": f"{HTTP_LOCALHOST}:{Ports.SANDBOX_ALGO_STORE.value}",
                "ui": f"{HTTP_LOCALHOST}:{Ports.SANDBOX_UI.value}",
                "hq": f"{HTTP_LOCALHOST}:{Ports.SANDBOX_HQ.value}",
            },
            # Internal URLs as seen inside the cluster. These match the service
            # names and ports created by the hub Helm chart.
            "internal": {
                "auth": (
                    f"http://vantage6-{self.hub_name}-user-hub-kc-service."
                    f"{self.k8s_config.namespace}.svc.cluster.local:"
                    f"{Ports.DEV_AUTH.value}"
                ),
                "store": (
                    f"http://vantage6-{self.hub_name}-user-hub-store."
                    f"{self.k8s_config.namespace}.svc.cluster.local:"
                    f"{Ports.SANDBOX_ALGO_STORE.value}"
                ),
                "ui": (
                    f"http://vantage6-{self.hub_name}-user-hub-ui."
                    f"{self.k8s_config.namespace}.svc.cluster.local:"
                    f"{Ports.SANDBOX_UI.value}"
                ),
                "hq": (
                    f"http://vantage6-{self.hub_name}-user-hub-hq."
                    f"{self.k8s_config.namespace}.svc.cluster.local:"
                    f"{Ports.SANDBOX_HQ.value}"
                ),
            },
        }

        # Shared Keycloak defaults used by the hub chart. Subcharts can still
        # override these where needed.
        keycloak = {
            "url": urls["external"]["auth"],
        }

        hub_config = {
            "urls": urls,
            "keycloak": keycloak,
            # Pass through the component-specific values so the hub chart's
            # subcharts receive the same configuration as the standalone charts.
            "hq": self.hq_config,
            "auth": self.auth_config,
            "store": self.store_config,
        }

        hub_config = new(
            config_producing_func=lambda: hub_config,
            config_producing_func_args=(),
            name=self.hub_name,
            system_folders=False,
            type_=InstanceType.HUB,
            is_sandbox=True,
            extra_configs_to_render={
                "hq_config": self.hq_config,
                "auth_config": self.auth_config,
                "store_config": self.store_config,
            },
        )

    def __hq_config_return_func(
        self,
        extra_config: dict,
    ) -> dict:
        """
        Return a dict with HQ configuration values to be used in creating the
        config file.

        Parameters
        ----------
        extra_config : dict
            Extra configuration (parsed from YAML) to be added to the HQ
            configuration.

        Returns
        -------
        dict
            Dictionary with HQ configuration values.
        """
        data_dir = self._create_and_get_data_dir(instance_type=InstanceType.HQ)

        log_dir = self._create_and_get_data_dir(InstanceType.HQ, is_log_dir=True)

        prometheus_config = {
            "enabled": self.with_prometheus,
        }
        if self.with_prometheus:
            prometheus_dir = self._create_and_get_data_dir(
                InstanceType.HQ, custom_folder="prometheus"
            )
            prometheus_config.update(
                {
                    "exporter_port": Ports.SANDBOX_PROMETHEUS.value,
                    "storageSize": "2Gi",
                    "storageClass": "local-storage",
                    "volumeHostPath": prometheus_dir,
                }
            )

        store_service = f"vantage6-{self.hub_name}-user-hub-store"
        store_address = (
            f"http://{store_service}.{self.k8s_config.namespace}.svc.cluster.local"
            f":{Ports.SANDBOX_ALGO_STORE.value}"
        )
        config = {
            "hq": {
                "baseUrl": f"{HTTP_LOCALHOST}:{Ports.SANDBOX_HQ.value}",
                "port": Ports.SANDBOX_HQ.value,
                "internal": {
                    "port": Ports.SANDBOX_HQ.value,
                },
                **self._image_config(self.hq_image, DEFAULT_HQ_IMAGE),
                "algorithm_stores": [
                    {
                        "name": "Local store",
                        "url": store_address,
                        "api_path": "/store",
                        "uses_hq_keycloak": True,
                    }
                ],
                "logging": {
                    "level": "DEBUG",
                    "volumeHostPath": log_dir,
                },
                "jwt": {
                    "secret": "development-constant-secret!",
                },
                "dev": {
                    "host_uri": (
                        "host.docker.internal"
                        if self.k8s_config.k8s_node == "docker-desktop"
                        else "172.17.0.1"
                    ),
                    "store_address": store_address,
                    "forward_ports": True,
                    "local_hub_port_to_expose": Ports.SANDBOX_HQ.value,
                    "local_ui_port_to_expose": Ports.SANDBOX_UI.value,
                },
            },
            "rabbitmq": {},
            "database": (
                {
                    "external": True,
                    "uri": replace_localhost_for_k8s(
                        self.external_db_uris["hq"], self.k8s_config.k8s_node
                    ),
                    "k8sNodeName": self.k8s_config.k8s_node,
                }
                if self.external_db_uris
                else {
                    "volumePath": data_dir,
                    "k8sNodeName": self.k8s_config.k8s_node,
                }
            ),
            "ui": {
                "port": Ports.SANDBOX_UI.value,
                **self._image_config(self.ui_image, DEFAULT_UI_IMAGE),
            },
            "prometheus": prometheus_config,
        }

        if self.with_prometheus:
            config["hq"]["dev"]["local_prometheus_port_to_expose"] = (
                Ports.SANDBOX_PROMETHEUS.value
            )

        # merge the extra config with the HQ config
        if extra_config is not None:
            config.update(extra_config)

        return config

    def _create_hq_config(self) -> None:
        """Creates HQ configuration file (YAML)."""

        extra_config = self._read_extra_config_file(self.extra_hq_config)
        # the extra UI config replaces the UI config, so add the custom image to it
        if "ui" in extra_config:
            extra_config["ui"].update(self._image_config(self.ui_image, None))

        # Create the HQ config file
        self.hq_config = new(
            config_producing_func=self.__hq_config_return_func,
            config_producing_func_args=(extra_config,),
            name=self.hub_name,
            system_folders=False,
            type_=InstanceType.HQ,
            is_sandbox=True,
            save_config_file=False,
        )

    def _create_algo_store_config(self) -> None:
        """Create algorithm store configuration file (YAML)."""

        extra_config = self._read_extra_config_file(self.extra_store_config)

        data_dir = self._create_and_get_data_dir(InstanceType.ALGORITHM_STORE)
        log_dir = self._create_and_get_data_dir(
            InstanceType.ALGORITHM_STORE, is_log_dir=True
        )

        self.store_config = new(
            config_producing_func=self.__algo_store_config_return_func,
            config_producing_func_args=(extra_config, data_dir, log_dir),
            name=f"{self.hub_name}-store",
            system_folders=False,
            type_=InstanceType.ALGORITHM_STORE,
            is_sandbox=True,
            save_config_file=False,
        )

    def __algo_store_config_return_func(
        self, extra_config: dict, data_dir: str, log_dir: str
    ) -> dict:
        """
        Return a dict with algorithm store configuration values to be used in creating
        the config file.

        Returns
        -------
        dict
            Dictionary with algorithm store configuration values.
        """
        config = {
            "store": {
                "internal": {
                    "port": Ports.SANDBOX_ALGO_STORE.value,
                },
                "port": Ports.SANDBOX_ALGO_STORE.value,
                "logging": {
                    "level": "DEBUG",
                    "volumeHostPath": log_dir,
                },
                **self._image_config(self.store_image, DEFAULT_STORE_IMAGE),
                "policies": {
                    "allowLocalhost": True,
                    "assignReviewOwnAlgorithm": True,
                },
                "dev": {
                    "host_uri": (
                        "host.docker.internal"
                        if self.k8s_config.k8s_node == "docker-desktop"
                        else "172.17.0.1"
                    ),
                    "disable_review": True,
                    "review_own_algorithm": True,
                    "forward_ports": True,
                    "local_port_to_expose": Ports.SANDBOX_ALGO_STORE.value,
                },
                "link_algorithms": {
                    "list": [],
                    "community": True,
                    "basics": True,
                    "demo": True,
                },
            },
            "database": (
                {
                    "external": True,
                    "uri": replace_localhost_for_k8s(
                        self.external_db_uris["store"], self.k8s_config.k8s_node
                    ),
                    "k8sNodeName": self.k8s_config.k8s_node,
                }
                if self.external_db_uris
                else {
                    "volumePath": data_dir,
                    "k8sNodeName": self.k8s_config.k8s_node,
                }
            ),
        }

        # merge the extra config with the algorithm store config
        if extra_config is not None:
            config.update(extra_config)

        return config

    def _create_auth_config(self) -> None:
        """Create auth configuration file (YAML)."""
        extra_config = self._read_extra_config_file(self.extra_auth_config)
        self.auth_config = new(
            config_producing_func=self.__auth_config_return_func,
            config_producing_func_args=(extra_config,),
            name=f"{self.hub_name}-auth",
            system_folders=False,
            type_=InstanceType.AUTH,
            is_sandbox=True,
            save_config_file=False,
        )

    def __auth_config_return_func(self, extra_config: dict) -> dict:
        """
        Return a dict with auth configuration values to be used in creating the
        config file.
        """

        data_dir = self._create_and_get_data_dir(InstanceType.AUTH)

        # Parse auth database URI to extract host, database name, username, password
        if self.external_db_uris:
            auth_uri = self.external_db_uris["auth"]
            database_config = parse_database_uri_to_config(
                auth_uri, k8s_node=self.k8s_config.k8s_node
            )
            database_config["k8sNodeName"] = self.k8s_config.k8s_node
        else:
            database_config = {
                "volumePath": data_dir,
                "k8sNodeName": self.k8s_config.k8s_node,
            }

        config = {
            "keycloak": {
                "production": False,
                "passwordUpdateRequired": False,
                "publicClient": {
                    "redirectUris": [
                        f"{HTTP_LOCALHOST}:{Ports.SANDBOX_UI.value}",
                    ],
                    # Let scripts log in with username and password, so that the
                    # sandbox can be populated and tested without a browser (e.g. in
                    # CI). The sandbox users have well-known passwords anyway.
                    "directAccessGrantsEnabled": True,
                },
                "dev": {
                    "forward_ports": True,
                    "local_auth_port_to_expose": Ports.SANDBOX_AUTH.value,
                },
            },
            "database": database_config,
        }

        # merge the extra config with the auth config
        if extra_config is not None:
            config.update(extra_config)

        return config
