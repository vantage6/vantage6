import os
import sys
import tempfile
from pathlib import Path
from unittest import TestCase, skipUnless
from unittest.mock import patch

from vantage6.common import ensure_config_dir_writable
from vantage6.common.globals import APPNAME


@skipUnless(sys.platform == "linux", "XDG_CONFIG_HOME is only used on Linux")
class TestEnsureConfigDirWritable(TestCase):
    def test_creates_app_config_dir(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}),
        ):
            self.assertTrue(ensure_config_dir_writable())
            self.assertTrue((Path(tmp) / APPNAME).is_dir())
