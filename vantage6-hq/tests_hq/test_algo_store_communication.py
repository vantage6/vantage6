import unittest
from http import HTTPStatus
from unittest.mock import patch

import requests

from vantage6.hq.algo_store_communication import _check_algorithm_store_online

STORE_URL = "http://store.example/api"
REQUEST_PATH = "vantage6.hq.algo_store_communication.request_algo_store"


class TestCheckAlgorithmStoreOnline(unittest.TestCase):
    @patch(REQUEST_PATH)
    def test_status_ok(self, request_mock):
        request_mock.return_value = ({}, HTTPStatus.OK)
        self.assertTrue(_check_algorithm_store_online(STORE_URL))
        request_mock.assert_called_once_with(
            algo_store_url=STORE_URL, endpoint="/status", method="get"
        )

    @patch(REQUEST_PATH)
    def test_offline(self, request_mock):
        request_mock.return_value = ({}, HTTPStatus.NOT_FOUND)
        self.assertFalse(_check_algorithm_store_online(STORE_URL))

        request_mock.side_effect = requests.exceptions.ConnectionError()
        self.assertFalse(_check_algorithm_store_online(STORE_URL))
