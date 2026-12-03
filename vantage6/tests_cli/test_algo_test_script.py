import unittest
from unittest.mock import MagicMock, patch

from keycloak import KeycloakError

from vantage6.common.enum import TaskStatus

from vantage6.cli.sandbox.populate import _initalize_client
from vantage6.cli.test.algo_test_scripts import algo_test_script


class TestAlgoTestScript(unittest.TestCase):
    def test_create_dataframes_replaces_labels(self):
        client = MagicMock()
        client.dataframe.create.return_value = {
            "id": 7,
            "last_session_task": {"id": 3},
        }
        client.task.get.return_value = {"status": TaskStatus.COMPLETED}
        task_args = {
            "collaboration": 1,
            "databases": [{"label": "olympic-athletes"}, {"dataframe_id": 2}],
        }

        result = algo_test_script.create_dataframes(client, task_args, store_id=5)

        self.assertEqual(
            result["databases"], [{"dataframe_id": 7}, {"dataframe_id": 2}]
        )
        self.assertEqual(result["session"], 1)
        _, kwargs = client.dataframe.create.call_args
        self.assertEqual(kwargs["label"], "olympic-athletes")
        self.assertEqual(kwargs["store"], 5)
        # the arguments that were passed in are not changed
        self.assertEqual(task_args["databases"][0], {"label": "olympic-athletes"})

    def test_create_dataframes_fails_if_extraction_fails(self):
        client = MagicMock()
        client.dataframe.create.return_value = {
            "id": 7,
            "last_session_task": {"id": 3},
        }
        client.task.get.return_value = {"status": TaskStatus.FAILED}

        with self.assertRaises(SystemExit):
            algo_test_script.create_dataframes(
                client, {"databases": [{"label": "x"}]}, store_id=None
            )

    @patch.object(algo_test_script.pd, "read_csv")
    def test_check_average(self, mock_read_csv: MagicMock):
        mock_read_csv.return_value = {"Age": MagicMock(mean=lambda: 25.0)}

        algo_test_script.check_average({"data": [{"result": '{"average": 25.0}'}]})

        with self.assertRaises(SystemExit):
            algo_test_script.check_average({"data": [{"result": '{"average": 26.0}'}]})
        with self.assertRaises(SystemExit):
            algo_test_script.check_average({"data": []})

    @patch.dict(
        "os.environ",
        {
            algo_test_script.USERNAME_ENV_VAR: "admin",
            algo_test_script.PASSWORD_ENV_VAR: "pw",
        },
    )
    def test_authenticate_uses_credentials_from_env(self):
        client = MagicMock()

        algo_test_script.authenticate(client)

        client.authenticate_sandbox_user.assert_called_once_with("admin", "pw")
        client.authenticate.assert_not_called()


POPULATE = "vantage6.cli.sandbox.populate"


@patch(f"{POPULATE}.time.sleep")
@patch(f"{POPULATE}._wait_for_hq")
@patch(f"{POPULATE}._wait_for_keycloak_realm")
@patch(f"{POPULATE}.Client")
class TestPopulateLogin(unittest.TestCase):
    def test_logs_in_with_credentials(self, mock_client_cls: MagicMock, *_):
        client = mock_client_cls.return_value

        self.assertIs(_initalize_client("hq", "auth", ("admin", "pw")), client)

        client.authenticate_sandbox_user.assert_called_once_with("admin", "pw")
        client.authenticate.assert_not_called()

    def test_retries_login_with_credentials(self, mock_client_cls: MagicMock, *_):
        # e.g. Keycloak is briefly unavailable: retry instead of waiting for a
        # browser login that never comes in CI
        client = mock_client_cls.return_value
        client.whoami = None
        attempts = iter([KeycloakError("unavailable", response_code=503), None])

        def login(*_args):
            outcome = next(attempts)
            if outcome is not None:
                raise outcome
            client.whoami = MagicMock()

        client.authenticate_sandbox_user.side_effect = login

        self.assertIs(_initalize_client("hq", "auth", ("admin", "pw")), client)

        self.assertEqual(client.authenticate_sandbox_user.call_count, 2)
        client.authenticate.assert_not_called()

    def test_falls_back_to_browser_login(self, mock_client_cls: MagicMock, *_):
        # e.g. a sandbox created before logging in with a password was enabled
        client = mock_client_cls.return_value
        client.authenticate_sandbox_user.side_effect = KeycloakError(
            "refused",
            response_code=400,
            response_body=b'{"error":"unauthorized_client"}',
        )

        self.assertIs(_initalize_client("hq", "auth", ("admin", "pw")), client)

        client.authenticate_sandbox_user.assert_called_once()
        client.authenticate.assert_called_once()
