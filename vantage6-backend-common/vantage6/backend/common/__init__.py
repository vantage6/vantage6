"""Common functionality for vantage6 HQ and the algorithm store."""

import importlib.metadata
import json
import logging
import os
import sys
import time
import traceback
from abc import abstractmethod
from http import HTTPStatus
from pathlib import Path
from types import ModuleType
from urllib.parse import unquote, urlsplit

import requests
from flask import Flask, Request, Response, make_response, request, send_from_directory
from flask_cors import CORS
from flask_cors.core import probably_regex
from flask_jwt_extended import JWTManager
from flask_marshmallow import Marshmallow
from flask_principal import Principal
from flask_restful import Api
from requests import Response as RequestsResponse
from werkzeug.exceptions import HTTPException

from vantage6.common import logger_name, validate_required_env_vars
from vantage6.common.globals import (
    DEFAULT_API_PATH,
    HQ_TOKEN_AUDIENCE,
    LOCALHOST,
    STORE_TOKEN_AUDIENCE,
)

from vantage6.cli.context.base_backend import BaseBackendContext

from vantage6.backend.common.auth import (
    get_keycloak_admin_client,
    get_keycloak_id_for_user,
)
from vantage6.backend.common.base import BaseDatabaseSessionManager, BaseModelBase
from vantage6.backend.common.globals import (
    DEFAULT_SUPPORT_EMAIL_ADDRESS,
    HOST_URI_ENV,
    WELL_KNOWN_DEFAULT_SECRETS,
    RequiredBackendEnvVars,
)
from vantage6.backend.common.jsonable import jsonable
from vantage6.backend.common.mail_service import MailService
from vantage6.backend.common.resource.output_schema import BaseHATEOASModelSchema

__version__ = importlib.metadata.version(__package__)

module_name = logger_name(__name__)
log = logging.getLogger(module_name)


class Vantage6App:
    """Base class for all vantage6 backend applications."""

    def __init__(
        self,
        ctx: BaseBackendContext,
        backend_module_name: str,
        template_folder: Path,
        static_folder: Path,
    ) -> None:
        """
        Initialize the vantage6 app.

        Parameters
        ----------
        ctx: BaseBackendContext
            The context of the backend
        backend_module_name: str
            The name of the backend module
        template_folder: Path
            The path to the template folder
        static_folder: Path
            The path to the static folder
        """
        self.ctx = ctx

        # validate that the required environment variables are set
        self.validate_required_env_vars()
        self.refuse_default_secrets()

        # initialize, configure Flask
        self.app = Flask(
            backend_module_name,
            root_path=Path(__file__),
            template_folder=template_folder,
            static_folder=static_folder,
        )
        self.debug: dict = self.ctx.config.get("debug", {})

        # configure the flask app
        self.configure_flask()

        # Setup SQLAlchemy and Marshmallow for marshalling/serializing
        self.ma = Marshmallow(self.app)

        # Setup the Flask-JWT-Extended extension (JWT: JSON Web Token)
        self.jwt = JWTManager(self.app)
        self._reject_tokens_for_other_audiences()
        self._respond_unauthorized_to_invalid_tokens()
        self.configure_jwt()

        # Setup Principal, granular API access manegement
        self.principal = Principal(self.app, use_sessions=False)

        # Enable cross-origin resource sharing. Note that Flask-CORS interprets
        # the origins as regular expressions.
        cors_allowed_origins = self.ctx.config.get("cors_allowed_origins", "*")
        self._warn_if_cors_regex(cors_allowed_origins)
        self.cors = CORS(
            self.app,
            resources={r"/*": {"origins": cors_allowed_origins}},
        )

        # Setup the Flask-Mail client
        self.mail = MailService(self.app)

        # Api - REST JSON-rpc
        self.api = Api(self.app)
        self.configure_api()

        # set environment variable for dev environment
        host_uri = self.ctx.config.get("dev", {}).get("host_uri")
        if host_uri:
            os.environ[HOST_URI_ENV] = host_uri

        # set the backend's version
        self.__version__ = __version__

    def _reject_tokens_for_other_audiences(self) -> None:
        """
        Refuse Keycloak tokens that are also valid at another vantage6 service. A user
        logs in for several audiences at once, and that token must never be accepted
        directly, so that no service receives a token it could use at another.
        """
        own_audience = self.app.config.get("JWT_DECODE_AUDIENCE")
        other_audiences = {HQ_TOKEN_AUDIENCE, STORE_TOKEN_AUDIENCE} - {own_audience}

        @self.jwt.token_verification_loader
        def only_own_audience(_jwt_header: dict, jwt_data: dict) -> bool:
            audience = jwt_data.get("aud", [])
            if isinstance(audience, str):
                audience = [audience]
            return not other_audiences.intersection(audience)

    def _respond_unauthorized_to_invalid_tokens(self) -> None:
        """
        Respond with 401 Unauthorized to invalid tokens, e.g. tokens for another
        audience, instead of flask-jwt-extended's defaults 422 and 400.
        """

        @self.jwt.invalid_token_loader
        def invalid_token(error: str) -> Response:
            return make_response({"msg": error}, HTTPStatus.UNAUTHORIZED)

        @self.jwt.token_verification_failed_loader
        def token_verification_failed(_jwt_header: dict, _jwt_data: dict) -> Response:
            return make_response(
                {"msg": "Token is not valid for this service"},
                HTTPStatus.UNAUTHORIZED,
            )

    @abstractmethod
    def configure_flask(self) -> None:
        """Configure the flask app."""

    @abstractmethod
    def configure_jwt(self) -> None:
        """Configure the JWT extension."""

    @abstractmethod
    def configure_api(self) -> None:
        """Configure the API."""

    @abstractmethod
    def load_resources(self) -> None:
        """Load the resources."""

    def validate_required_env_vars(self) -> None:
        """Validate that the required environment variables are set."""
        validate_required_env_vars(RequiredBackendEnvVars)

    def secrets_to_check(self) -> dict[str, str | None]:
        """Secrets that may not have a well-known default value in production."""
        return {
            "Keycloak admin client secret": os.environ.get(
                RequiredBackendEnvVars.KEYCLOAK_ADMIN_CLIENT_SECRET.value
            ),
            "database password": url_password(self.ctx.config.get("uri")),
        }

    def refuse_default_secrets(self) -> None:
        """
        Refuse to start in production mode when a secret has a well-known default
        value.

        Raises
        ------
        ValueError
            If one or more secrets have a well-known default value
        """
        if not self.ctx.config.get("production", True):
            return
        weak = [
            name
            for name, value in self.secrets_to_check().items()
            if value in WELL_KNOWN_DEFAULT_SECRETS
        ]
        if weak:
            raise ValueError(
                "Refusing to start in production mode: the following secrets have a "
                f"well-known default value: {', '.join(weak)}. Set a strong value, or "
                "set 'production: false' for development environments."
            )

    def _get_keycloak_public_key(self) -> str:
        """Get the public key from the keycloak service."""
        num_attempts = 10
        retry_delay = 5
        for _ in range(num_attempts):
            try:
                response = requests.get(
                    f"{os.environ.get(RequiredBackendEnvVars.KEYCLOAK_URL.value)}/realms"
                    f"/{os.environ.get(RequiredBackendEnvVars.KEYCLOAK_REALM.value)}",
                    timeout=100,
                )
                key = response.json()["public_key"]
                return f"-----BEGIN PUBLIC KEY-----\n{key}\n-----END PUBLIC KEY-----"
            except KeyError as e:
                log.error(f"Failed to get keycloak public key: {e}")
                time.sleep(retry_delay)
        raise TimeoutError(
            f"Failed to get keycloak public key after {num_attempts} attempts"
        )

    def _configure_flask_base(
        self, database_session_manager: type["BaseDatabaseSessionManager"]
    ) -> None:
        """Configure the flask app."""
        # let us handle exceptions
        self.app.config["PROPAGATE_EXCEPTIONS"] = True

        # JWT algorithms Keycloak may use for realm access tokens (same RSA key
        # can sign RS256/RS384/RS512). Restricting to RS256 alone breaks when the
        # realm is configured for a stronger RSA variant.
        self.app.config["JWT_ALGORITHM"] = "RS256"
        self.app.config["JWT_DECODE_ALGORITHMS"] = self.ctx.config.get(
            "jwt_decode_algorithms", ["RS256", "RS384", "RS512"]
        )
        # Leeway is provided for the token IAT to prevent errors that token is not yet
        # valid, which can happen if server times are drifting slightly.
        self.app.config["JWT_DECODE_LEEWAY"] = self.ctx.config.get(
            "jwt_decode_leeway", 10
        )
        try:
            self.app.config["JWT_PUBLIC_KEY"] = self._get_keycloak_public_key()
        except Exception:
            log.exception(
                "Could not get keycloak public key. This means that you "
                "cannot login as a user. Exiting..."
            )
            sys.exit(1)
        self.app.config.setdefault("JWT_TOKEN_LOCATION", ["headers"])

        # Mail settings
        mail_config = self.ctx.config.get("smtp_server", {})
        self.app.config["MAIL_PORT"] = mail_config.get("port", 1025)
        self.app.config["MAIL_SERVER"] = mail_config.get("host", LOCALHOST)
        self.app.config["MAIL_USERNAME"] = mail_config.get(
            "user", DEFAULT_SUPPORT_EMAIL_ADDRESS
        )
        self.app.config["MAIL_PASSWORD"] = mail_config.get("password", "")
        self.app.config["MAIL_USE_TLS"] = mail_config.get("starttls", True)
        self.app.config["MAIL_USE_SSL"] = mail_config.get("ssl", False)
        debug_mode = self.debug.get("flask", False)
        if debug_mode:
            log.debug("Flask debug mode enabled")
        self.app.debug = debug_mode

        def _get_request_path(request_: Request) -> str:
            """
            Return request extension of request URL, e.g.
            http://localhost:7601/api/task/1 -> api/task/1

            Parameters
            ----------
            request: Request
                Flask request object

            Returns
            -------
            string:
                The endpoint path of the request
            """
            return request_.url.replace(request_.url_root, "")

        # before request
        @self.app.before_request
        def do_before_request():
            """Before every flask request method."""
            # Add log message before each request
            log.debug(
                "Received request: %s %s", request.method, _get_request_path(request)
            )

            # This will obtain a (scoped) db session from the session factory
            # that is linked to the flask request global `g`. In every endpoint
            # we then can access the database by using this session. We ensure
            # that the session is removed (and uncommited changes are rolled
            # back) at the end of every request.
            database_session_manager.new_session()

        @self.app.after_request
        def remove_db_session(response):
            """After every flask request.

            This will close the database session created by the
            `before_request`.
            """
            database_session_manager.clear_session()
            return response

        @self.app.teardown_request
        def remove_db_session_on_teardown(exc):
            """When the request context is torn down.

            Flask's `after_request` does NOT run for Flask-SocketIO events (they
            never go through the full HTTP dispatch), and it is skipped whenever
            a handler raises. `teardown_request` runs on every request-context
            pop - including on exceptions and for socket events - so this is the
            single guarantee that a handler cannot leak a pooled database
            connection. See https://github.com/vantage6/vantage6/issues/2654.
            """
            database_session_manager.clear_session()

        @self.app.errorhandler(HTTPException)
        def error_remove_db_session(error: HTTPException):
            """In case an HTTP-exception occurs during the request.

            It is important to close the db session to avoid having dangling
            sessions.
            """
            if error.code == 404:
                log.debug("404 error for route '%s'", _get_request_path(request))
            else:
                log.warning("HTTP Exception occured during request")
                log.debug("Details exception: %s", traceback.format_exc())
            database_session_manager.clear_session()
            return error.get_response()

        @self.app.errorhandler(Exception)
        def error2_remove_db_session(_: Exception):
            """In case an exception occurs during the request.

            It is important to close the db session to avoid having dangling
            sessions.
            """
            log.exception("Exception occured during request")
            database_session_manager.clear_session()
            return {
                "msg": "An unexpected error occurred!"
            }, HTTPStatus.INTERNAL_SERVER_ERROR

        @self.app.route("/robots.txt")
        def static_from_root():
            return send_from_directory(self.app.static_folder, request.path[1:])

    def _configure_api_base(
        self,
        hateoas_schema: type["BaseHATEOASModelSchema"],
        base_db_model: type["BaseModelBase"],
    ) -> None:
        """Configure the API."""

        hateoas_schema.api = self.api

        # whatever you get try to json it
        @self.api.representation("application/json")
        # pylint: disable=unused-argument
        def output_json(
            data: base_db_model | list[base_db_model],
            code: HTTPStatus,
            headers: dict | None = None,
        ) -> Response:
            """
            Return jsonified data for request responses.

            Parameters
            ----------
            data: db.Base | list[db.Base]
                The data to be jsonified
            code: HTTPStatus
                The HTTP status code of the response
            headers: dict
                Additional headers to be added to the response
            """

            if isinstance(data, base_db_model) or (
                isinstance(data, list)
                and len(data)
                and isinstance(data[0], base_db_model)
            ):
                data = jsonable(data)
            # Don't attempt json conversion if it's already a response.
            # Used for streaming endpoints where responses cannot be jsonified.
            elif isinstance(data, RequestsResponse):
                resp = make_response(data, code)
                return resp

            resp = make_response(json.dumps(data), code)
            resp.headers.extend(headers or {})
            return resp

    @staticmethod
    def _add_default_roles(default_roles: list, db: ModuleType) -> None:
        for role in default_roles:
            if not db.Role.get_by_name(role["name"]):
                log.warning("Creating new default role %s", role["name"])
                new_role = db.Role(
                    name=role["name"],
                    description=role["description"],
                    rules=role["rules"],
                    is_default_role=True,
                )
                new_role.save()
            else:
                current_role = db.Role.get_by_name(role["name"], is_default_role=True)
                if not current_role:
                    log.warning(
                        "'%s' is a default (built-in) role name. "
                        "A role by that name is already present in the database. "
                        "Will skip creating the default role by the same name.",
                        role["name"],
                    )
                    continue
                # Check whether any default role properties changed. Use set()
                # to compare rules without relying on their order.
                has_rule_changes = set(current_role.rules) != set(role["rules"])
                has_description_change = current_role.description != role["description"]

                if has_rule_changes or has_description_change:
                    log.warning("Updating default role %s...", role["name"])
                    current_role.rules = role["rules"]
                    current_role.description = role["description"]
                    current_role.save()

    def _add_keycloak_id_to_super_user(self, super_user: BaseModelBase) -> None:
        try:
            super_user.keycloak_id = get_keycloak_id_for_user(super_user.username)
            super_user.save()
        except Exception:
            log.exception(
                "Could not get keycloak ID for super user %s. This means that you "
                "cannot login as this user",
                super_user.username,
            )

        # Also sync the organization ID of the super user in keycloak. Only do that
        # for HQ (where organization_id is defined), not for the algorithm store.
        if super_user.organization_id:
            self._set_organization_id_in_keycloak(
                super_user.keycloak_id,
                super_user.organization_id,
                super_user.username,
            )

    def _set_organization_id_in_keycloak(
        self, keycloak_id: str, organization_id: int, username: str
    ) -> None:
        """
        Set organization_id as an attribute in Keycloak for a user.

        Parameters
        ----------
        keycloak_id : str
            The Keycloak user ID
        organization_id : int
            The organization ID to set
        username : str
            The username (for logging purposes)
        """
        try:
            # note that we get the full user payload from Keycloak and update the
            # organization ID attribute. If we would only update that attribute,
            # other user profile fields (e.g. email, name) are cleared by Keycloak.
            keycloak_admin = get_keycloak_admin_client()
            payload = keycloak_admin.get_user(keycloak_id)
            payload_attributes = payload.get("attributes", {}) or {}
            payload_attributes["organization_id"] = [str(organization_id)]
            payload["attributes"] = payload_attributes
            keycloak_admin.update_user(
                user_id=keycloak_id,
                payload=payload,
            )
            log.debug(
                "Set organization_id=%s for user %s in Keycloak",
                organization_id,
                username,
            )
        except Exception as exc:  # noqa: BLE001
            log.critical(
                "Could not set organization_id attribute for user %s in Keycloak",
                username,
            )
            log.debug("Exception: %s", exc)

    @staticmethod
    def _warn_if_cors_regex(origins: str | list[str]) -> None:
        """
        Give a warning if CORS origins are regular expressions. This will not work
        properly for socket events (Flask-SocketIO checks for string equality and does
        not use regex).

        Note that we are using the `probably_regex` function from Flask-CORS to check
        if the origins are probably regular expressions - the Flask implementation for
        determining if it is a regex is a bit hacky (see
        https://github.com/corydolphin/flask-cors/blob/3.0.10/flask_cors/core.py#L275-L285)
        and Flask-CORS doesn't currently offer an opt out of regex's altogether.

        Parameters
        ----------
        origins: str | list[str]
            The origins to check
        """
        if isinstance(origins, str):
            origins = [origins]

        for origin in origins:
            if probably_regex(origin) and origin != "*":
                log.warning(
                    "CORS origin '%s' is a regular expression. Socket events sent from "
                    "this origin will not be handled properly.",
                    origin,
                )


def url_password(url: str | None) -> str | None:
    """Return the decoded password of a URL, or None if it has none."""
    if not url:
        return None
    try:
        password = urlsplit(url).password
    except ValueError:
        return None
    return unquote(password) if password is not None else None


def get_backend_service_url(
    config: dict, url_from_request: str | None = None
) -> str | None:
    """ "
    Get the HQ url from the request data, or from the configuration if it is
    not present in the request.

    Parameters
    ----------
    config : dict
        HQ configuration
    hq_url_from_request : str | None
        HQ url from the request data.

    Returns
    -------
    str | None
        The HQ url
    """
    if url_from_request:
        return url_from_request
    hq_url = config.get("base_url")
    # make sure that the HQ url ends with the api path
    api_path = config.get("api_path", DEFAULT_API_PATH)
    if hq_url and not hq_url.endswith(api_path):
        hq_url = hq_url + api_path
    return hq_url
