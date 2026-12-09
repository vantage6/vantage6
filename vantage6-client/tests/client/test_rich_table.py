import subprocess
import sys
from unittest import TestCase

from vantage6.client.rich.table import rich_dataframe_schema_table


class TestRichDataframeSchemaTable(TestCase):
    def test_client_imports_without_pandas(self):
        code = "import sys; sys.modules['pandas'] = None; import vantage6.client"
        result = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, check=False
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_groups_nodes_per_column(self):
        metadata = {
            "columns": [
                {"name": "age", "dtype": "int", "node_id": 2},
                {"name": "age", "dtype": "int", "node_id": 1},
                {"name": "sex", "dtype": "str", "node_id": 1},
                {"name": "age", "dtype": "float", "node_id": 3},
            ]
        }
        table = rich_dataframe_schema_table(metadata, print_table=False)
        rows = list(zip(*(column._cells for column in table.columns)))
        self.assertEqual(
            rows,
            [("age", "float", "3"), ("age", "int", "2, 1"), ("sex", "str", "1")],
        )
