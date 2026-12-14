"""
HQ has a central role in the vantage6 architecture. It stores which organizations,
collaborations, users, etc. exist. It allows the users and nodes to authenticate and
subsequently interact through the API it hosts. Finally, it also communicates with
authenticated nodes and users via the socketIO server that is run here.
"""

import os

from gevent import monkey

# This is a workaround for readthedocs
if not os.environ.get("READTHEDOCS"):
    monkey.patch_all()

# pylint: disable=wrong-import-position, wrong-import-order
import datetime as dt
import importlib
import importlib.metadata
import logging
import time
import uuid
from http import HTTPStatus
from pathlib import Path
from threading import Thread

from engineio.payload import Payload
from flask import current_app
from flask_principal import Identity, identity_changed
from flask_socketio import SocketIO
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm.exc import NoResultFound

from vantage6.common import (
    logger_name,
    split_rabbitmq_uri,
    validate_required_env_vars,
)
from vantage6.common.exceptions import (
    AuthenticationException,
    SuperUserAlreadyExistsError,
)
from vantage6.common.globals import (
    DEFAULT_CONTAINER_TOKEN_EXPIRES_HOURS,
    DEFAULT_KEYCLOAK_PUBLIC_CLIENT,
    DEFAULT_PROMETHEUS_EXPORTER_PORT,
    HQ_TOKEN_AUDIENCE,
    PING_INTERVAL_SECONDS,
    SOCKETIO_MAX_DECODE_PACKETS,
    AuthStatus,
)

from vantage6.cli.context.hq import HQContext

from vantage6.backend.common import Vantage6App, url_password
from vantage6.backend.common.auth import ensure_keycloak_audiences
from vantage6.backend.common.globals import DEFAULT_HQ_STORE_READER_KEYCLOAK_CLIENT
from vantage6.backend.common.metrics import Metrics, start_prometheus_exporter
from vantage6.backend.common.permission import RuleNeed

from vantage6.hq import db
from vantage6.hq.algo_store_communication import add_algorithm_store_to_database
from vantage6.hq.controller import cleanup
from vantage6.hq.default_roles import DefaultRole, get_default_roles
from vantage6.hq.globals import (
    HQ_MODULE_NAME,
    HQ_STORE_READER_CLIENT_ENV_VAR,
    RESOURCES,
    RESOURCES_PATH,
    RequiredHQEnvVars,
)
from vantage6.hq.model.base import Database, DatabaseSessionManager
from vantage6.hq.permission import PermissionManager
from vantage6.hq.resource.common.output_schema import HATEOASModelSchema
from vantage6.hq.service.azure_storage_service import AzureStorageService
from vantage6.hq.websockets import DefaultSocketNamespace

__version__ = importlib.metadata.version(__package__)


module_name = logger_name(__name__)
log = logging.getLogger(module_name)


class HQApp(Vantage6App):
    """
    Vantage6 HQ instance.

    Attributes
    ----------
    ctx : HQContext
        Context object that contains the HQ configuration.
    """

    def __init__(self, ctx: HQContext) -> None:
        """Create a vantage6 HQ application."""

        super().__init__(
            ctx,
            HQ_MODULE_NAME,
            template_folder=Path(__file__).parent / "templates",
            static_folder=Path(__file__).parent / "static",
        )

        self.metrics = Metrics(labels=["node_id", "platform", "os"])
        # Setup websocket channel
        self.socketio = self.setup_socket_connection()

        self.setup_large_result_store()

        with DatabaseSessionManager.session_scope():
            # setup the permission manager for the API endpoints
            self.permissions = PermissionManager(RESOURCES_PATH, RESOURCES, DefaultRole)

            # Load API resources
            self.load_resources()

        if self.ctx.config.get("runs_data_cleanup_days"):
            log.info(
                "Results older than %s days will be removed",
                self.ctx.config.get("runs_data_cleanup_days"),
            )
            t_cleanup = Thread(target=self.__runs_data_cleanup_worker, daemon=True)
            t_cleanup.start()

        # set up socket ping/pong
        log.debug("Starting thread to set node status")
        t = Thread(target=self.__node_status_worker, daemon=True)
        t.start()

        prometheus_config = self.ctx.config.get("prometheus", {})
        if prometheus_config.get("enabled", False):
            start_prometheus_exporter(
                port=prometheus_config.get(
                    "exporter_port", DEFAULT_PROMETHEUS_EXPORTER_PORT
                )
            )

        log.info("Initialization done")

    def setup_large_result_store(self):
        """
        Setup the large result store for storing large results.
        If configured, inputs and results will be stored in blob Storage.
        """

        self.storage_adapter = None
        large_result_config = self.ctx.config.get("large_result_store", {})
        if not large_result_config:
            log.info(
                "No large result store configured, using relational database for input and result storage"
            )
            return

        log.info("Using Azure Blob Storage as large result store")
        self.storage_adapter = AzureStorageService(config=large_result_config)

    def setup_socket_connection(self) -> SocketIO:
        """
        Setup a socket connection. If a message queue is defined, connect the
        socket to the message queue. Otherwise, use the default socketio
        settings.

        Returns
        -------
        SocketIO
            SocketIO object
        """
        msg_queue = self.ctx.config.get("rabbitmq", {}).get("uri")
        if msg_queue:
            try:
                splitted_rabbit_uri = split_rabbitmq_uri(msg_queue)
                log.debug(
                    "Connecting to msg queue: amqp://<user>:<pass>@%s:%s/%s",
                    splitted_rabbit_uri["host"],
                    splitted_rabbit_uri["port"],
                    splitted_rabbit_uri["vhost"],
                )
            except Exception:  # noqa: BLE001
                log.warning(
                    "Failed to parse RabbitMQ URI. Will try to use the provided"
                    "URI to connect, but it may likely fail."
                )

        debug_mode = self.debug.get("socketio", False)
        if debug_mode:
            log.debug("SocketIO debug mode enabled")

        # Only relevant for HTTP long-polling payload, clients may batch more
        # messages than the engine.io default allows
        Payload.max_decode_packets = SOCKETIO_MAX_DECODE_PACKETS

        cors_settings = self.ctx.config.get("cors_allowed_origins", "*")
        try:
            socketio = SocketIO(
                self.app,
                async_mode="gevent_uwsgi",
                message_queue=msg_queue,
                ping_timeout=60,
                cors_allowed_origins=cors_settings,
                logger=debug_mode,
                engineio_logger=debug_mode,
                always_connect=True,
            )
        except Exception as e:  # noqa: BLE001
            log.warning(
                "Default socketio settings failed, attempt to run "
                "without gevent_uwsgi packages! This leads to "
                "performance issues and possible issues concerning "
                "the websocket channels!"
            )
            log.debug(e)
            socketio = SocketIO(
                self.app,
                message_queue=msg_queue,
                ping_timeout=60,
                cors_allowed_origins=cors_settings,
                logger=debug_mode,
                engineio_logger=debug_mode,
                always_connect=True,
            )

        namespace = DefaultSocketNamespace("/tasks", socketio, self.metrics)
        socketio.on_namespace(namespace)

        return socketio

    def validate_required_env_vars(self) -> None:
        """Validate that the required environment variables are set."""
        super().validate_required_env_vars()
        validate_required_env_vars(RequiredHQEnvVars)

    def secrets_to_check(self) -> dict[str, str | None]:
        """Secrets that may not have a well-known default value in production."""
        return super().secrets_to_check() | {
            "Keycloak admin password": os.environ.get(
                RequiredHQEnvVars.KEYCLOAK_ADMIN_PASSWORD.value
            ),
            "RabbitMQ password": url_password(
                self.ctx.config.get("rabbitmq", {}).get("uri")
            ),
        }

    def configure_flask(self) -> None:
        """
        Configure the Flask settings of the vantage6 HQ.

        Parameters
        ----------
        api_path: str
            The base path of the API
        """

        self._configure_flask_base(DatabaseSessionManager)

        # only accept Keycloak tokens issued for HQ, so that tokens for algorithm
        # stores cannot be replayed here
        self.app.config["JWT_DECODE_AUDIENCE"] = HQ_TOKEN_AUDIENCE

        # set JWT secret key to generate container tokens
        # ensure that jwt_secret_key is set in the config if it didn't exist yet - that
        # allows it to be used in the container token generation
        if not self.ctx.config.get("jwt_secret_key"):
            log.warning(
                "No JWT secret key configured: generating one for this process. "
                "Container tokens will not be valid on other HQ replicas or after a "
                "restart."
            )
        self.app.config["jwt_secret_key"] = self.ctx.config.setdefault(
            "jwt_secret_key", str(uuid.uuid4())
        )

        # How long a container token is valid for (hours) before it expires,
        # independent of task status.
        self.ctx.config.setdefault(
            "jwt_container_token_expires_hours", DEFAULT_CONTAINER_TOKEN_EXPIRES_HOURS
        )

        @self.app.errorhandler(AuthenticationException)
        def authentication_error(error: AuthenticationException):
            log.warning("Authentication failed: %s", error)
            return {"msg": str(error)}, HTTPStatus.UNAUTHORIZED

        # PyJWT 2.10+ enforces that `sub` is a string. Vantage6 historically
        # used non-string subjects (e.g. ints and container dicts), which
        # breaks protected endpoints after the PyJWT bump.
        # Disabling this validation keeps compatibility
        self.app.config["JWT_VERIFY_SUB"] = False

    def configure_api(self) -> None:
        """Define global API output and its structure."""
        self._configure_api_base(HATEOASModelSchema, db.Base)

    def configure_jwt(self):
        """Configure JWT authentication."""

        @self.jwt.user_lookup_loader
        # pylint: disable=unused-argument
        def user_lookup_loader(
            jwt_payload: dict, jwt_headers: dict
        ) -> db.Authenticatable | dict:
            """
            Load the user, node or container instance from the JWT payload.

            Parameters
            ----------
            jwt_payload: dict
                The JWT payload
            jwt_headers: dict
                The JWT headers

            Returns
            -------
            db.Authenticatable | dict:
                The user, node or container identity. If the identity is a
                container, a dict is returned.
            """
            identity = jwt_headers["sub"]
            auth_identity = Identity(identity)
            try:
                auth = db.Authenticatable.get_by_keycloak_id(identity)
            except SQLAlchemyError as exc:
                raise AuthenticationException(
                    f"No user or node found for keycloak id {identity}"
                ) from exc

            # in case of a user or node, we find an authenticated entity
            if isinstance(auth, db.Node):
                for rule in db.Role.get_by_name(DefaultRole.NODE.value).rules:
                    auth_identity.provides.add(
                        RuleNeed(
                            name=rule.name,
                            scope=rule.scope,
                            operation=rule.operation,
                        )
                    )

            elif isinstance(auth, db.User):
                # add role permissions
                for role in auth.roles:
                    for rule in role.rules:
                        auth_identity.provides.add(
                            RuleNeed(
                                name=rule.name,
                                scope=rule.scope,
                                operation=rule.operation,
                            )
                        )

                # add 'extra' permissions
                for rule in auth.rules:
                    auth_identity.provides.add(
                        RuleNeed(
                            name=rule.name,
                            scope=rule.scope,
                            operation=rule.operation,
                        )
                    )

            identity_changed.send(
                current_app._get_current_object(), identity=auth_identity
            )

            return auth

    def load_resources(self) -> None:
        """Import the modules containing API resources."""

        # make services available to the endpoints, this way each endpoint can
        # make use of 'em.
        services = {
            "socketio": self.socketio,
            "storage_adapter": self.storage_adapter,
            "mail": self.mail,
            "api": self.api,
            "permissions": self.permissions,
            "config": self.ctx.config,
        }

        for res in RESOURCES:
            module = importlib.import_module("vantage6.hq.resource." + res)
            module.setup(self.api, self.ctx.config["api_path"], services)

    def ensure_db_initialized(self) -> None:
        """
        Ensure the database contains default roles and the root organization/user.
        """
        # Always ensure default roles exist and are up to date
        self._add_default_roles(get_default_roles(db), db)

        # Ensure root user and organization exist
        try:
            admin_user = db.User.get_by_username(
                os.environ.get(RequiredHQEnvVars.KEYCLOAK_ADMIN_USERNAME.value)
            )
        except NoResultFound:
            log.warning("No root user found! Is this the first run?")
            admin_user = self._create_super_user()

        if not admin_user.keycloak_id:
            self._add_keycloak_id_to_super_user(admin_user)

        # couple any algoritm stores to HQ if defined in config. This should be
        # done after the resources are loaded to ensure that rules are set up
        self._couple_algorithm_stores()

    def ensure_keycloak_token_setup(self) -> None:
        """
        Ensure Keycloak issues separate tokens for HQ and for algorithm stores, so that
        a store cannot use a token it receives at HQ.
        """
        keycloak_config = self.ctx.config.get("keycloak", {})
        ensure_keycloak_audiences(
            public_client=keycloak_config.get(
                "public_client", DEFAULT_KEYCLOAK_PUBLIC_CLIENT
            ),
            hq_store_reader_client=os.environ.get(
                HQ_STORE_READER_CLIENT_ENV_VAR, DEFAULT_HQ_STORE_READER_KEYCLOAK_CLIENT
            ),
        )

    def _create_super_user(self) -> None:
        """
        Create the super user.

        This method is used when HQ is started for the first time.
        """
        root_username = os.environ.get(RequiredHQEnvVars.KEYCLOAK_ADMIN_USERNAME.value)
        if not root_username:
            raise OSError("Required env var KEYCLOAK_ADMIN_USERNAME is not set")

        # sanity check, this function should never be called in any other
        # context than the first run of HQ
        try:
            db.User.get_by_username(root_username)
        except NoResultFound:
            pass
        else:
            raise SuperUserAlreadyExistsError(
                "Attempted to create super user when it already existed!"
            )

        log.debug("Creating organization for root user")
        org = db.Organization.get_by_name("root")
        if not org:
            org = db.Organization(name="root")
            org.save()

        root = db.Role.get_by_name(DefaultRole.ROOT.value)

        user = db.User(
            username=root_username,
            roles=[root],
            organization=org,
        )
        user.save()
        return user

    def __node_status_worker(self) -> None:
        """
        Set node status to offline if they haven't sent a ping message in a
        while.
        """
        # start periodic check if nodes are responsive
        while True:
            # Send ping event
            try:
                before_wait = dt.datetime.now(dt.UTC)

                # Wait a while to give nodes opportunity to pong. This interval
                # is a bit longer than the interval at which the nodes ping,
                # because we want to make sure that the nodes have had time to
                # respond.
                time.sleep(PING_INTERVAL_SECONDS + 5)

                # Check for each node that is online if they have responded.
                # Otherwise set them to offline. This runs outside a Flask
                # request, so wrap it in a session scope to make sure the DB
                # session (and its pooled connection) is always released, even
                # if a query below raises.
                with DatabaseSessionManager.session_scope():
                    online_status_nodes = db.Node.get_online_nodes()
                    for node in online_status_nodes:
                        if node.last_seen.replace(tzinfo=dt.UTC) < before_wait:
                            node.status = AuthStatus.OFFLINE.value
                            node.save()
            except Exception:
                log.exception("Node-status thread encountered an exception")
                time.sleep(PING_INTERVAL_SECONDS)

    def __runs_data_cleanup_worker(self):
        """Start a background thread to clean up data from old Runs."""
        # NOTE/TODO: this is a very simple implementation, horizonal scaling is
        # not being taken into account. We'd probably only need one worker per
        # database, not per HQ instance (for example).
        include_args = self.ctx.config.get("runs_data_cleanup_include_args", False)
        while True:
            try:
                # This runs outside a Flask request, so wrap the cleanup in a
                # session scope to make sure the DB session (and its pooled
                # connection) is always released, even if the cleanup raises.
                with DatabaseSessionManager.session_scope():
                    cleanup.cleanup_runs_data(
                        self.ctx.config,
                        include_args=include_args,
                    )
            except Exception:
                log.exception("Results cleanup failed. Will try again in one hour.")
            # simple for now: check every hour
            time.sleep(3600)

    def _couple_algorithm_stores(self) -> None:
        """Couple algorithm stores to HQ.

        Checks if default algorithm stores are defined in the configuration and if so,
        couples them to HQ.
        """
        algorithm_stores = self.ctx.config.get("algorithm_stores", [])
        if algorithm_stores:
            # couple the stores
            for store in algorithm_stores:
                if not (name := store.get("name")):
                    log.warning("Algorithm store has no name, skipping coupling")
                    continue
                elif not (url := store.get("url")):
                    log.warning(
                        "Algorithm store %s has no url, skipping coupling", name
                    )
                    continue
                elif not (api_path := store.get("api_path")):
                    log.warning(
                        "Algorithm store %s has no api_path, skipping coupling", name
                    )
                    continue
                uses_hq_keycloak = bool(store.get("uses_hq_keycloak", False))
                store = db.AlgorithmStore.get_by_url(url, api_path)
                if not store:
                    response, status = add_algorithm_store_to_database(
                        {
                            "name": name,
                            "algorithm_store_url": url,
                            "api_path": api_path,
                            "uses_hq_keycloak": uses_hq_keycloak,
                        },
                    )
                    if status == HTTPStatus.CREATED:
                        log.info(
                            "Algorithm store '%s' at %s has been coupled to HQ",
                            name,
                            url,
                        )
                    else:
                        log.error(
                            "Failed to couple algorithm store '%s' at %s to HQ: %s",
                            name,
                            url,
                            response["msg"],
                        )
                else:
                    log.info(
                        "Algorithm store '%s' at %s is already coupled to HQ",
                        name,
                        url,
                    )
                    db.AlgorithmStore.set_uses_hq_keycloak(
                        url, api_path, uses_hq_keycloak
                    )


def run_hq(config: str, system_folders: bool = True) -> HQApp:
    """
    Run a vantage6 HQ.

    Parameters
    ----------
    config: str
        Configuration file path
    system_folders: bool
        Whether to use system or user folders. Default is True.

    Returns
    -------
    HQApp
        A running instance of the vantage6 HQ
    """
    ctx = HQContext.from_external_config_file(config, system_folders, in_container=True)
    Database().connect(
        uri=ctx.get_database_uri(),
        allow_drop_all=False,
        pool_size=ctx.config.get("database_pool_size"),
        max_overflow=ctx.config.get("database_max_overflow"),
    )
    return HQApp(ctx)
