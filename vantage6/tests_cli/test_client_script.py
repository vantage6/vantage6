import unittest
from unittest.mock import MagicMock, patch

from click.testing import CliRunner

from vantage6.cli.test.algo_test_scripts.algo_test_script import (
    PASSWORD_ENV_VAR,
    USERNAME_ENV_VAR,
)
from vantage6.cli.test.client_script import TEST_FILE_PATH, cli_test_client_script

MODULE = "vantage6.cli.test.client_script"


class TestClientScript(unittest.TestCase):
    def setUp(self):
        self.runner = CliRunner()

    def test_script_and_task_arguments_cannot_be_combined(self):
        result = self.runner.invoke(
            cli_test_client_script,
            [
                "--script",
                str(TEST_FILE_PATH),
                "--task-arguments",
                "{'my_arg': 1}",
                "--name",
                "test",
            ],
        )
        self.assertEqual(result.exit_code, 2)
        self.assertIn("cannot be set together", result.output)

    def test_task_arguments_must_be_json(self):
        result = self.runner.invoke(
            cli_test_client_script,
            ["--task-arguments", "not_a_json", "--name", "test"],
        )
        self.assertEqual(result.exit_code, 2)
        self.assertIn("valid JSON", result.output)

    @patch(f"{MODULE}.get_sandbox_admin_credentials", return_value=("admin", "pw"))
    @patch(f"{MODULE}.subprocess.run")
    def test_runs_default_script_and_exits_with_its_code(
        self, mock_run: MagicMock, _mock_credentials: MagicMock
    ):
        mock_run.return_value = MagicMock(returncode=3)

        result = self.runner.invoke(cli_test_client_script, ["--name", "test"])

        # the exit code of the script is passed on, so that CI fails when it fails
        self.assertEqual(result.exit_code, 3)
        args, kwargs = mock_run.call_args
        self.assertEqual(args[0][1:], [str(TEST_FILE_PATH)])
        # the script gets the credentials of the sandbox admin
        self.assertEqual(kwargs["env"][USERNAME_ENV_VAR], "admin")
        self.assertEqual(kwargs["env"][PASSWORD_ENV_VAR], "pw")

    @patch(f"{MODULE}.get_sandbox_admin_credentials", return_value=None)
    @patch(f"{MODULE}.subprocess.run")
    def test_passes_task_arguments_to_default_script(
        self, mock_run: MagicMock, _mock_credentials: MagicMock
    ):
        mock_run.return_value = MagicMock(returncode=0)
        task_arguments = "{'collaboration': 1}"

        result = self.runner.invoke(
            cli_test_client_script,
            ["--task-arguments", task_arguments, "--name", "test"],
        )

        self.assertEqual(result.exit_code, 0)
        args, _ = mock_run.call_args
        self.assertEqual(args[0][1:], [str(TEST_FILE_PATH), task_arguments])
