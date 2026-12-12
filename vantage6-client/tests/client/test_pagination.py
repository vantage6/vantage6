from unittest import TestCase
from unittest.mock import Mock, call, patch

from vantage6.client import UserClient
from vantage6.client.subclients.dataframe import DataFrameSubClient
from vantage6.client.subclients.session import SessionSubClient


def pages():
    return [
        {"data": [{"id": 1, "public_key": "a"}], "links": {"next": "page2"}},
        {"data": [{"id": 2, "public_key": "b"}], "links": {"next": None}},
    ]


class TestPagination(TestCase):
    def test_task_resources(self):
        for resource in ("result", "run"):
            with self.subTest(resource=resource):
                client = object.__new__(UserClient)
                client.log = Mock()
                client.request = Mock(side_effect=pages())
                if resource == "run":
                    response = UserClient.Run(client).from_task(7, include_task=True)
                else:
                    response = UserClient.Result(client).from_task(7)
                self.assertEqual([item["id"] for item in response["data"]], [1, 2])
                for page, request in enumerate(client.request.call_args_list, start=1):
                    params = request.kwargs["params"]
                    self.assertEqual(params["task_id"], 7)
                    self.assertEqual(params["page"], page)
                    if resource == "run":
                        self.assertEqual(params["include"], "task")

    def test_dataframe_organizations(self):
        for create in (True, False):
            with self.subTest(create=create):
                client = Mock(spec=["request", "organization", "cryptor"])
                client.request.side_effect = [
                    {"study": None, "collaboration": {"id": 3}},
                    {"id": 7},
                ]
                client.organization.list.side_effect = pages()
                dataframe = DataFrameSubClient(client)
                if create:
                    dataframe.create("label", "image", "method", {}, session=5)
                else:
                    dataframe.preprocess(5, "image", "method", {})
                task = client.request.call_args.kwargs["json"]["task"]
                self.assertEqual([org["id"] for org in task["organizations"]], [1, 2])
                self.assertEqual(
                    client.organization.list.call_args_list,
                    [call(collaboration=3, page=1), call(collaboration=3, page=2)],
                )

    def test_session_dependency_on_later_page(self):
        client = Mock(spec=["task"])
        batches = pages()
        for batch in batches:
            task = batch["data"][0]
            task.update(name="task", status="completed", dataframe=None, depends_on=[])
        batches[0]["data"][0]["depends_on"] = [2]
        client.task.list.side_effect = batches
        client.task.get.side_effect = [batch["data"][0] for batch in batches]
        with patch("vantage6.client.subclients.session.Console"):
            SessionSubClient(client).task_tree(session=5)
        self.assertEqual(client.task.get.call_args_list, [call(1), call(2)])
