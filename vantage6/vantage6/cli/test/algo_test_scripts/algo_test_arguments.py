"""
Default tasks that the default test script of ``v6 test client-script`` runs.

Databases are given by label, as in the node configuration. The test script creates a
dataframe for each of them before it creates the task.
"""

average = {
    "collaboration": 1,
    "organizations": [1],
    "name": "test_average_task",
    "image": "ghcr.io/vantage6/algorithm/demo/average:latest",
    "description": "",
    "method": "central_average",
    "arguments": {
        "column_name": "Age",
    },
    "databases": [{"label": "olympic-athletes"}],
    "action": "central_compute",
}

args = {"average": average}
