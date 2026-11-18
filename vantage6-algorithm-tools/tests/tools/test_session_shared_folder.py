import unittest
from pathlib import Path
from unittest.mock import patch

from vantage6.common.globals import ContainerEnvNames

from vantage6.algorithm.tools.util import get_session_shared_folder

from vantage6.algorithm.decorator.ohdsi import _get_ohdsi_metadata

SESSION_FOLDER = "/app/vantage6/task/session"
SHARED_FOLDER = "/app/vantage6/task/session-shared"
ENV = {
    ContainerEnvNames.SESSION_FOLDER.value: SESSION_FOLDER,
    ContainerEnvNames.SESSION_SHARED_FOLDER.value: SHARED_FOLDER,
}


class TestSessionSharedFolder(unittest.TestCase):
    """Algorithms should write to the shared folder, not the (read-only) session one"""

    @patch.dict("os.environ", ENV)
    def test_uses_shared_folder(self):
        self.assertEqual(get_session_shared_folder(), Path(SHARED_FOLDER))

    @patch.dict("os.environ", {ContainerEnvNames.SESSION_FOLDER.value: SESSION_FOLDER})
    def test_falls_back_to_session_folder(self):
        """Older nodes do not provide a shared folder"""
        self.assertEqual(get_session_shared_folder(), Path(SESSION_FOLDER))

    @patch.dict("os.environ", ENV)
    def test_ohdsi_metadata_uses_shared_folder(self):
        metadata = _get_ohdsi_metadata(
            {
                "cdm_database": "db",
                "cdm_schema": "cdm",
                "results_schema": "results",
                "dbms": "postgresql",
            }
        )
        self.assertEqual(
            metadata.incremental_folder, Path(SHARED_FOLDER, "incremental")
        )
        self.assertEqual(
            metadata.cohort_statistics_folder, Path(SHARED_FOLDER, "cohort_statistics")
        )
        self.assertEqual(metadata.export_folder, Path(SHARED_FOLDER, "export"))

    def test_ohdsi_metadata_missing_details_exits(self):
        with self.assertRaises(SystemExit):
            _get_ohdsi_metadata({"cdm_database": "db"})
