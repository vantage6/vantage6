import unittest
from http import HTTPStatus
from unittest.mock import patch

from vantage6.common.globals import Ports
from vantage6.algorithm.store import __version__

from ..base.unittest_base import MockResponse, TestResources

SERVER_URL = f"http://localhost:{Ports.DEV_SERVER.value}"
HEADERS = {"server_url": SERVER_URL, "Authorization": "Mock"}
USERNAME = "test_user"


class TestVersionResources(TestResources):
    @patch("vantage6.algorithm.store.resource.request_validate_server_token")
    def test_version(self, mock_validate):
        # no authentication at all
        rv = self.app.get("/api/version")
        self.assertNotEqual(rv.status_code, HTTPStatus.OK)
        self.assertNotIn("version", rv.json or {})

        # whitelisted server, but token is not valid
        server = self.register_server(SERVER_URL)
        mock_validate.return_value = (
            MockResponse({"username": USERNAME}),
            HTTPStatus.UNAUTHORIZED,
        )
        rv = self.app.get("/api/version", headers=HEADERS)
        self.assertEqual(rv.status_code, HTTPStatus.UNAUTHORIZED)

        # authenticated store user
        mock_validate.return_value = (
            MockResponse({"username": USERNAME}),
            HTTPStatus.OK,
        )
        self.register_user(server.id, username=USERNAME)
        rv = self.app.get("/api/version", headers=HEADERS)
        self.assertEqual(rv.status_code, HTTPStatus.OK)
        self.assertEqual(rv.json["version"], __version__)

    def test_status(self):
        rv = self.app.get("/api/status")
        self.assertEqual(rv.status_code, HTTPStatus.OK)
        self.assertEqual(rv.json, {"status": "ok"})

        with patch(
            "vantage6.algorithm.store.resource.status.text",
            side_effect=Exception("db down"),
        ):
            rv = self.app.get("/api/status")
        self.assertEqual(rv.status_code, HTTPStatus.SERVICE_UNAVAILABLE)
        self.assertEqual(rv.json, {"status": "unavailable"})


if __name__ == "__main__":
    unittest.main()
