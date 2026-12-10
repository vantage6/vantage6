"""
Resources below '/<api_base>/status'
"""

import logging
from http import HTTPStatus

from flask.globals import g
from flask_restful import Api
from kombu import Connection
from sqlalchemy import text

from vantage6.common import logger_name

from vantage6.hq.resource import ServicesResources

module_name = logger_name(__name__)
log = logging.getLogger(module_name)

# seconds to wait for RabbitMQ before reporting it as unavailable
RABBITMQ_TIMEOUT = 3


def setup(api: Api, api_base: str, services: dict) -> None:
    """
    Setup the status resource.

    Parameters
    ----------
    api : Api
        Flask restful api instance
    api_base : str
        Base url of the api
    services : dict
        Dictionary with services required for the resource endpoints
    """
    path = f"{api_base}/{module_name}"
    log.info(f'Setting up "{path}" and subdirectories')

    api.add_resource(
        Status,
        path,
        endpoint="status",
        methods=("GET",),
        resource_class_kwargs=services,
    )


# ------------------------------------------------------------------------------
# Resources / API's
# ------------------------------------------------------------------------------
class Status(ServicesResources):
    def get(self):
        """Check if HQ is online
        ---
        description: >-
          Returns 200 if HQ is online and can reach its database and, if
          configured, RabbitMQ. Does not require authentication and does not
          return any further information.

        responses:
          200:
            description: Ok
          503:
            description: HQ or one of the services it depends on is unavailable

        tags: ["Other"]
        """
        if self._database_ok() and self._rabbitmq_ok():
            return {"status": "ok"}, HTTPStatus.OK
        return {"status": "unavailable"}, HTTPStatus.SERVICE_UNAVAILABLE

    @staticmethod
    def _database_ok() -> bool:
        try:
            g.session.execute(text("SELECT 1"))
        except Exception:
            log.exception("Status check: database not responding")
            return False
        return True

    def _rabbitmq_ok(self) -> bool:
        uri = self.config.get("rabbitmq", {}).get("uri")
        if not uri:
            return True
        try:
            with Connection(uri, connect_timeout=RABBITMQ_TIMEOUT) as conn:
                conn.ensure_connection(max_retries=0, timeout=RABBITMQ_TIMEOUT)
        except Exception:
            log.exception("Status check: RabbitMQ not responding")
            return False
        return True
