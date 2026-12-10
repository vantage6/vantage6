import logging
from http import HTTPStatus
from unittest.mock import patch

from vantage6.common import logger_name

from vantage6.hq import __version__
from vantage6.hq.resource.status import Status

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

    @patch("vantage6.hq.resource.status.Status._database_ok", return_value=False)
    def test_status_database_unavailable(self, _):
        rv = self.app.get("/api/status")
        self.assertEqual(rv.status_code, HTTPStatus.SERVICE_UNAVAILABLE)
        self.assertEqual(rv.json, {"status": "unavailable"})

    @patch("vantage6.hq.resource.status.Connection")
    def test_status_rabbitmq(self, connection):
        status = Status(
            socketio=None,
            storage_adapter=None,
            mail=None,
            api=None,
            permissions=None,
            config={"rabbitmq": {"uri": "amqp://user:pass@rabbit:5672/vhost"}},
        )
        self.assertTrue(status._rabbitmq_ok())

        connection.return_value.__enter__.return_value.ensure_connection.side_effect = (
            ConnectionError("rabbitmq down")
        )
        self.assertFalse(status._rabbitmq_ok())

        # no RabbitMQ configured, nothing to check
        status.config = {}
        self.assertTrue(status._rabbitmq_ok())
