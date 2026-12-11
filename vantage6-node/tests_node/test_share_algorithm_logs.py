import unittest
from unittest.mock import Mock, patch

from vantage6.common.enum import RunStatus

from vantage6.node import Node
from vantage6.node.k8s.container_manager import ContainerManager
from vantage6.node.k8s.data_classes import KilledRun, Result


class TestContainerManagerLogSharing(unittest.TestCase):
    def _make_manager(self, share_algorithm_logs: bool) -> ContainerManager:
        manager = ContainerManager.__new__(ContainerManager)
        manager.log = Mock()
        manager.share_algorithm_logs = share_algorithm_logs
        manager.socket_io = Mock()
        manager.client = Mock()
        manager.client.collaboration_id = 7
        manager.task_namespace = "test-namespace"
        manager.core_api = Mock()
        pod = Mock()
        pod.metadata = Mock()
        pod.metadata.name = "pod-1"
        manager.core_api.list_namespaced_pod.return_value.items = [pod]
        return manager

    @staticmethod
    def _set_pod_log(manager: ContainerManager, chunks: list[bytes]) -> Mock:
        """Let the pod log response stream the given chunks"""
        response = Mock()
        response.stream.return_value = iter(chunks)
        manager.core_api.read_namespaced_pod_log.return_value = response
        return response

    def test_log_stream_does_not_emit_when_sharing_disabled(self):
        manager = self._make_manager(False)
        run_io = Mock(run_id=42, container_name="algo-container")
        self._set_pod_log(manager, [b"hello from algorithm\n"])

        manager._ContainerManager__log_stream(run_io=run_io)

        manager.core_api.read_namespaced_pod_log.assert_not_called()
        manager.socket_io.emit.assert_not_called()

    def test_log_stream_emits_when_sharing_enabled(self):
        manager = self._make_manager(True)
        run_io = Mock(run_id=42, container_name="algo-container")
        response = self._set_pod_log(manager, [b"hello from algorithm\n"])

        manager._ContainerManager__log_stream(run_io=run_io)

        manager.socket_io.emit.assert_called_once_with(
            "algorithm_log",
            {"run_id": 42, "log": "hello from algorithm"},
            namespace="/tasks",
        )
        response.release_conn.assert_called_once()

    def test_log_stream_follows_pod_log(self):
        """The log is followed with `follow`; `watch` is rejected by this method"""
        manager = self._make_manager(True)
        run_io = Mock(run_id=42, container_name="algo-container")
        self._set_pod_log(manager, [])

        manager._ContainerManager__log_stream(run_io=run_io)

        manager.core_api.read_namespaced_pod_log.assert_called_once_with(
            name="pod-1",
            namespace="test-namespace",
            follow=True,
            _preload_content=False,
        )
        manager.log.error.assert_not_called()

    def test_log_stream_emits_one_event_per_line(self):
        """Lines split over chunks are joined, and each line is emitted once"""
        manager = self._make_manager(True)
        run_io = Mock(run_id=42, container_name="algo-container")
        self._set_pod_log(manager, [b"first li", b"ne\nsecond line\nthird", b"\n"])

        manager._ContainerManager__log_stream(run_io=run_io)

        emitted = [c.args[1]["log"] for c in manager.socket_io.emit.call_args_list]
        self.assertEqual(emitted, ["first line", "second line", "third"])

    def test_logs_saved_on_node_when_sharing_disabled(self):
        manager = self._make_manager(False)
        manager.ctx = Mock(config={})
        manager.num_active_tasks = 1
        manager.task_job_label_selector = "app=vantage6-run"
        manager.batch_api = Mock()
        job = Mock()
        job.status.succeeded = 1
        job.metadata.annotations = {
            "task_id": "2",
            "task_parent_id": "",
            "init_org_id": "5",
        }
        manager.batch_api.list_namespaced_job.return_value.items = [job]
        manager.core_api.read_namespaced_pod_log.return_value.data = (
            b"hello from algorithm"
        )

        with (
            patch("vantage6.node.k8s.container_manager.RunIO") as run_io_class,
            patch("vantage6.node.k8s.container_manager.delete_run_related_pods"),
        ):
            run_io = run_io_class.from_dict.return_value
            run_io.process_output.return_value = (b"", RunStatus.COMPLETED)
            manager.process_next_completed_run()

        run_io.save_logs.assert_called_once()
        self.assertIn("hello from algorithm", run_io.save_logs.call_args.args[0])


class TestFinishedTaskLogSharing(unittest.TestCase):
    def _make_node(self, share_algorithm_logs: bool) -> Node:
        node = Node.__new__(Node)
        node.log = Mock()
        node.config = {"share_algorithm_logs": share_algorithm_logs}
        node.k8s_container_manager = Mock()
        node.k8s_container_manager.process_next_completed_run.return_value = Result(
            run_id=1,
            task_id=2,
            logs="sensitive algorithm logs",
            data="output-data",
            status=RunStatus.COMPLETED,
            parent_id=None,
            init_org_id=5,
        )
        node.client = Mock()
        node.client.whoami = Mock(id_=1, organization_id=1)
        node.client.collaboration_id = 1
        node.socketIO = Mock()
        return node

    def _run_one_iteration(self, node: Node) -> None:
        # __send_updates_finished_tasks loops forever with a trailing
        # time.sleep(1); make sleep raise so the loop stops after one pass.
        with (
            patch("vantage6.node.time.sleep", side_effect=InterruptedError),
            self.assertRaises(InterruptedError),
        ):
            node._Node__send_updates_finished_tasks()

    def test_logs_redacted_when_sharing_disabled(self):
        node = self._make_node(share_algorithm_logs=False)
        self._run_one_iteration(node)

        patch_call = node.client.run.patch.call_args
        self.assertEqual(
            patch_call.kwargs["data"]["log"],
            "Node does not allow sharing algorithm logs",
        )

    def test_logs_shared_when_sharing_enabled(self):
        node = self._make_node(share_algorithm_logs=True)
        self._run_one_iteration(node)

        patch_call = node.client.run.patch.call_args
        self.assertEqual(patch_call.kwargs["data"]["log"], "sensitive algorithm logs")


class TestKillContainersLogSharing(unittest.TestCase):
    def _make_node(self, share_algorithm_logs: bool) -> Node:
        node = Node.__new__(Node)
        node.log = Mock()
        node.config = {"share_algorithm_logs": share_algorithm_logs}
        node.client = Mock()
        node.client.collaboration_id = 7
        node.client.whoami = Mock(id_=1)
        node.k8s_container_manager = Mock()
        node.k8s_container_manager.kill_algorithm_runs.return_value = [
            KilledRun(run_id=1, task_id=2, parent_id=None, logs="sensitive kill logs")
        ]
        return node

    def test_kill_logs_not_sent_when_sharing_disabled(self):
        node = self._make_node(share_algorithm_logs=False)
        node.kill_containers({"collaboration_id": 7})

        node.client.run.patch.assert_not_called()

    def test_kill_logs_sent_when_sharing_enabled(self):
        node = self._make_node(share_algorithm_logs=True)
        node.kill_containers({"collaboration_id": 7})

        node.client.run.patch.assert_called_once_with(
            id_=1, data={"log": "sensitive kill logs"}
        )


if __name__ == "__main__":
    unittest.main()
