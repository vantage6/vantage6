import subprocess
import sys
from unittest import TestCase


class TestImportWithoutKeycloak(TestCase):
    def test_algorithm_modules_import_without_keycloak(self):
        # python-keycloak is not installed in algorithm containers
        code = (
            "import sys; sys.modules['keycloak'] = None; "
            "import vantage6.algorithm.client, vantage6.algorithm.decorator"
        )
        result = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, check=False
        )
        self.assertEqual(result.returncode, 0, result.stderr)
