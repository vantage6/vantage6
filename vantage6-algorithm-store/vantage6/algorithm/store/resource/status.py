"""
Resources below '/<api_base>/status'
"""

import logging

from flask.globals import g
from flask_restful import Api
from http import HTTPStatus
from sqlalchemy import text
from vantage6.common import logger_name

from vantage6.algorithm.store.resource import AlgorithmStoreResources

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
    log.info('Setting up "%s" and subdirectories', path)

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
class Status(AlgorithmStoreResources):
    """Status resource"""

    def get(self):
        """Check if the algorithm store is online
        ---
        description: >-
          Returns 200 if the algorithm store is online and can reach its
          database. Does not require authentication and does not return any
          further information.

        responses:
          200:
            description: Ok
          503:
            description: The algorithm store or its database is unavailable

        tags: ["Other"]
        """
        try:
            g.session.execute(text("SELECT 1"))
        except Exception:
            log.exception("Status check: database not responding")
            return {"status": "unavailable"}, HTTPStatus.SERVICE_UNAVAILABLE
        return {"status": "ok"}, HTTPStatus.OK
