"""
Resources below '/<api_base>/status'
"""

import logging

from flask.globals import g
from flask_restful import Api
from http import HTTPStatus
from sqlalchemy import text
from vantage6.common import logger_name
from vantage6.server.resource import ServicesResources

module_name = logger_name(__name__)
log = logging.getLogger(module_name)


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
    path = "/".join([api_base, module_name])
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
        """Check if the server is online
        ---
        description: >-
          Returns 200 if the server is online and can reach its database. Does not
          require authentication and does not return any further information.

        responses:
          200:
            description: Ok
          503:
            description: The server or its database is unavailable

        tags: ["Other"]
        """
        try:
            g.session.execute(text("SELECT 1"))
        except Exception:
            log.exception("Status check: database not responding")
            return {"status": "unavailable"}, HTTPStatus.SERVICE_UNAVAILABLE
        return {"status": "ok"}, HTTPStatus.OK
