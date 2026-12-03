import base64
import json
from unittest import TestCase
from unittest.mock import MagicMock, patch

from keycloak import KeycloakError

from vantage6.common.globals import STRING_ENCODING

from vantage6.client import UserClient

# Mock HQ
HOST = "mock_hq"
PORT = 1234
AUTH_URL = "mock_auth_url"

# Mock credentials
FAKE_USERNAME = "vantage6_test"
FAKE_PASSWORD = "secretpassword"
FAKE_ID = 1

TASK_NAME = "test-task"
TASK_IMAGE = "mock-image"
COLLABORATION_ID = 1
ORGANIZATION_IDS = [1]
TEST_METHOD = "test-task"
FAKE_NAME = "john doe"


class TestClient(TestCase):
    def test_authenticate_sandbox_user(self):
        client = UserClient(hq_url=HOST, auth_url=AUTH_URL)
        client.kc_openid = MagicMock()
        client.kc_openid.token.return_value = {"refresh_token": "refresh"}  # nosec B105

        with (
            patch.object(
                client, "_obtain_tokens_per_audience", return_value=True
            ) as mock_tokens,
            patch.object(client, "_finalize_successful_authentication") as mock_final,
        ):
            client.authenticate_sandbox_user(FAKE_USERNAME, FAKE_PASSWORD)

        _, kwargs = client.kc_openid.token.call_args
        self.assertEqual(kwargs["grant_type"], "password")
        self.assertEqual(kwargs["username"], FAKE_USERNAME)
        self.assertEqual(client._refresh_token, "refresh")
        mock_tokens.assert_called_once()
        mock_final.assert_called_once()

    def test_authenticate_sandbox_user_refused(self):
        client = UserClient(hq_url=HOST, auth_url=AUTH_URL)
        client.kc_openid = MagicMock()
        # e.g. the Keycloak client does not allow the password grant
        client.kc_openid.token.side_effect = KeycloakError("unauthorized_client")

        with (
            patch.object(client, "_finalize_successful_authentication") as mock_final,
            self.assertRaises(KeycloakError),
        ):
            client.authenticate_sandbox_user(FAKE_USERNAME, FAKE_PASSWORD)
        mock_final.assert_not_called()

    def test_authenticate_sandbox_user_no_tokens(self):
        client = UserClient(hq_url=HOST, auth_url=AUTH_URL)
        client.kc_openid = MagicMock()
        client.kc_openid.token.return_value = {"refresh_token": "refresh"}  # nosec B105

        with (
            patch.object(client, "_obtain_tokens_per_audience", return_value=False),
            self.assertRaises(RuntimeError),
        ):
            client.authenticate_sandbox_user(FAKE_USERNAME, FAKE_PASSWORD)

    # def test_post_task(self):
    #     post_input = TestClient.post_task_on_mock_client(SAMPLE_INPUT)
    #     decoded_input = base64.b64decode(post_input)
    #     assert b'{"method": "test-task"}' == decoded_input

    def test_get_results(self):
        mock_result = json.dumps({"some_key": "some_value"}).encode()

        results = TestClient._receive_results_on_mock_client(mock_result)

        assert results == [{"result": {"some_key": "some_value"}}]

    def test_parse_arg_databases(self):
        dbs_in = [{"label": "dblabel"}]
        dbs_out = UserClient.Task._parse_arg_databases(dbs_in)
        self.assertEqual(dbs_in, dbs_out)

        dbs_in = [{"label": "dblabel"}, {"label": "dblabel2"}, {"label": "dblabel3"}]
        dbs_out = UserClient.Task._parse_arg_databases(dbs_in)
        self.assertEqual(dbs_in, dbs_out)

        dbs_in = "labelstr"
        dbs_out = UserClient.Task._parse_arg_databases(dbs_in)
        self.assertEqual(dbs_out, [{"label": "labelstr"}])

        dbs_in = [{"label": "dblabel"}, {"label": "dblabel2"}, "single_label"]
        with self.assertRaisesRegex(ValueError, "list of dict"):
            dbs_out = UserClient.Task._parse_arg_databases(dbs_in)

        dbs_in = [{"nolabel": "dblabel"}]
        with self.assertRaisesRegex(ValueError, "label"):
            dbs_out = UserClient.Task._parse_arg_databases(dbs_in)

        dbs_in = [{"label": "bad-label"}]
        with self.assertRaisesRegex(ValueError, "(?i)Invalid label"):
            dbs_out = UserClient.Task._parse_arg_databases(dbs_in)

        dbs_in = "1badlabel"
        with self.assertRaisesRegex(ValueError, "(?i)Invalid label"):
            dbs_out = UserClient.Task._parse_arg_databases(dbs_in)

    @staticmethod
    def post_task_on_mock_client(method: str, arguments: dict) -> dict[str, any]:
        mock_requests = MagicMock()
        mock_requests.get.return_value.status_code = 200
        mock_requests.post.return_value.status_code = 200

        mock_jwt = TestClient._create_mock_jwt()
        with patch.multiple("vantage6.client", requests=mock_requests, jwt=mock_jwt):
            client = TestClient.setup_client()

            client.task.create(
                name=TASK_NAME,
                image=TASK_IMAGE,
                collaboration_id=COLLABORATION_ID,
                organization_ids=ORGANIZATION_IDS,
                method=method,
                arguments=arguments,
            )

            # In a request.post call, json is provided with the keyword
            # argument 'json'. call_args provides a tuple with positional
            # arguments followed by a dict with positional arguments
            post_content = mock_requests.post.call_args[1]["json"]

            post_arguments = post_content["organizations"][0]["arguments"]

        return post_arguments

    @staticmethod
    def _receive_results_on_mock_client(mock_result):
        mock_result = base64.b64encode(mock_result).decode(STRING_ENCODING)
        mock_result_response = [{"result": mock_result}]
        mock_jwt = TestClient._create_mock_jwt()

        mock_requests = MagicMock()
        mock_requests.get.return_value.status_code = 200
        mock_requests.post.return_value.status_code = 200

        user = {"id": FAKE_ID, "organization": {"id": FAKE_ID}}
        organization = {"id": FAKE_ID, "name": FAKE_NAME}

        # The client will first send a post request for authentication, then
        # for retrieving results.
        mock_requests.get.return_value.json.side_effect = [
            user,
            organization,
            mock_result_response,
        ]

        with patch.multiple("vantage6.client", requests=mock_requests, jwt=mock_jwt):
            client = TestClient.setup_client()

            results = client.result.from_task(task_id=FAKE_ID)

            return results

    @staticmethod
    def setup_client() -> UserClient:
        client = UserClient(
            hq_url=f"{HOST}:{PORT}/api",
            auth_url=AUTH_URL,
        )
        client.authenticate()
        client.setup_encryption(None)
        return client

    @staticmethod
    def _create_mock_jwt() -> MagicMock:
        mock_jwt = MagicMock()
        mock_jwt.decode.return_value = {"sub": FAKE_ID}
        return mock_jwt
