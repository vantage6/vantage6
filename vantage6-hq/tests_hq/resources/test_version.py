import logging
from http import HTTPStatus

from vantage6.common import logger_name

from vantage6.hq import __version__

from .test_resource_base import TestResourceBase

logger = logger_name(__name__)
log = logging.getLogger(logger)


class TestResourcesVersion(TestResourceBase):
    def test_version(self):
        # unauthenticated
        rv = self.app.get("/api/version")
        self.assertEqual(rv.status_code, HTTPStatus.UNAUTHORIZED)

        # user
        rv = self.app.get("/api/version", headers=self.create_user_and_login())
        self.assertEqual(rv.status_code, HTTPStatus.OK)
        self.assertEqual(rv.json["version"], __version__)

        # node
        rv = self.app.get("/api/version", headers=self.create_node_and_login())
        self.assertEqual(rv.status_code, HTTPStatus.OK)
        self.assertEqual(rv.json["version"], __version__)

    def test_health(self):
        rv = self.app.get("/api/health")
        self.assertEqual(rv.status_code, HTTPStatus.UNAUTHORIZED)

        rv = self.app.get("/api/health", headers=self.create_user_and_login())
        self.assertEqual(rv.status_code, HTTPStatus.OK)
        self.assertEqual(rv.json, {"api": True, "database": True})

    def test_status(self):
        rv = self.app.get("/api/status")
        self.assertEqual(rv.status_code, HTTPStatus.OK)
        self.assertEqual(rv.json, {"status": "ok"})
