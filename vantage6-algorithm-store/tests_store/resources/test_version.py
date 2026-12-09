import unittest
from http import HTTPStatus
from unittest.mock import patch

from tests_store.base.unittest_base import TestResources
from vantage6.algorithm.store import __version__


class TestVersionResources(TestResources):
    @patch("vantage6.algorithm.store.resource._authenticate")
    def test_version(self, authenticate_mock):
        # not authenticated
        self.register_user(authenticate_mock=authenticate_mock, auth=False)
        rv = self.app.get("/api/version")
        self.assertEqual(rv.status_code, HTTPStatus.UNAUTHORIZED)
        self.assertNotIn("version", rv.json)

        # authenticated store user
        self.register_user(username="other_user", authenticate_mock=authenticate_mock)
        rv = self.app.get("/api/version")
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
