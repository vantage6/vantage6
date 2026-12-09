"""
Resources below '/<api_base>/version'
"""

import logging
from http import HTTPStatus

from flask_restful import Api

from vantage6.common import logger_name

from vantage6.hq import __version__
from vantage6.hq.resource import ServicesResources, only_for

module_name = logger_name(__name__)
log = logging.getLogger(module_name)


def setup(api: Api, api_base: str, services: dict) -> None:
    """
    Setup the version resource.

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
        Version,
        path,
        endpoint="version",
        methods=("GET",),
        resource_class_kwargs=services,
    )


# ------------------------------------------------------------------------------
# Resources / API's
# ------------------------------------------------------------------------------
class Version(ServicesResources):
    @only_for(("user", "node", "container"))
    def get(self):
        """Get version
        ---
        description: Return the version of the HQ instance

        responses:
          200:
            description: Ok
          401:
            description: Unauthorized

        security:
        - bearerAuth: []

        tags: ["Other"]
        """
        return {"version": __version__}, HTTPStatus.OK
