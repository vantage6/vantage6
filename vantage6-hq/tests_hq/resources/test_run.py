import datetime
import logging
import uuid
from http import HTTPStatus

from vantage6.common import logger_name
from vantage6.common.enum import AlgorithmStepType, RunStatus

from vantage6.hq.model import (
    Collaboration,
    Organization,
    Run,
    Task,
)

from .test_resource_base import TestResourceBase

logger = logger_name(__name__)
log = logging.getLogger(logger)


class TestResources(TestResourceBase):
    def test_run_without_id(self):
        org = Organization()
        col = Collaboration(organizations=[org])
        task = Task(collaboration=col, init_org=org)
        task.save()

        headers = self.login_as_root()
        result1 = self.app.get("/api/run", headers=headers)
        self.assertEqual(result1.status_code, 200)

        result2 = self.app.get("/api/run?state=open", headers=headers)
        self.assertEqual(result2.status_code, 200)

        result3 = self.app.get(f"/api/run?task_id={task.id}", headers=headers)
        self.assertEqual(result3.status_code, 200)

    def test_view_task_run_permissions_as_container(self):
        # test if container can
        org = Organization()
        col = Collaboration(organizations=[org])
        task = Task(
            collaboration=col,
            image="some-image",
            init_org=org,
            job_id=Task.next_job_id(),
        )
        task.save()
        res = Run(
            task=task,
            organization=org,
            status=RunStatus.PENDING.value,
            action=AlgorithmStepType.CENTRAL_COMPUTE.value,
        )
        res.save()

        headers = self.login_container(collaboration=col, organization=org, task=task)
        results = self.app.get(f"/api/run?task_id={task.id}", headers=headers)
        self.assertEqual(results.status_code, HTTPStatus.OK)

    def test_container_can_only_view_own_job(self):
        org = Organization(name=str(uuid.uuid1()))
        col = Collaboration(name=str(uuid.uuid1()), organizations=[org])
        col.save()

        def make_task(job_id, parent=None):
            task = Task(
                collaboration=col,
                image="some-image",
                init_org=org,
                job_id=job_id,
                parent=parent,
            )
            task.save()
            run = Run(
                task=task,
                organization=org,
                status=RunStatus.PENDING.value,
                action=AlgorithmStepType.CENTRAL_COMPUTE.value,
            )
            run.save()
            return task, run

        own_task, _ = make_task(Task.next_job_id())
        sub_task, sub_run = make_task(own_task.job_id, parent=own_task)
        other_task, other_run = make_task(Task.next_job_id())

        headers = self.login_container(
            collaboration=col, organization=org, task=own_task
        )

        for endpoint in ["run", "result"]:
            res = self.app.get(f"/api/{endpoint}/{sub_run.id}", headers=headers)
            self.assertEqual(res.status_code, HTTPStatus.OK)
            res = self.app.get(f"/api/{endpoint}/{other_run.id}", headers=headers)
            self.assertEqual(res.status_code, HTTPStatus.UNAUTHORIZED)

            res, runs = self.paginated_list(
                f"/api/{endpoint}?collaboration_id={col.id}", headers=headers
            )
            self.assertEqual(res.status_code, HTTPStatus.OK)
            self.assertNotIn(other_run.id, [r["id"] for r in runs])
            self.assertIn(sub_run.id, [r["id"] for r in runs])

            res, runs = self.paginated_list(
                f"/api/{endpoint}?task_id={other_task.id}", headers=headers
            )
            self.assertEqual(runs, [])

        for task, status in [
            (sub_task, HTTPStatus.OK),
            (other_task, HTTPStatus.UNAUTHORIZED),
        ]:
            res = self.app.get(f"/api/task/{task.id}", headers=headers)
            self.assertEqual(res.status_code, status)
            res = self.app.get(f"/api/task/{task.id}/status", headers=headers)
            self.assertEqual(res.status_code, status)

        res, tasks = self.paginated_list(
            f"/api/task?collaboration_id={col.id}", headers=headers
        )
        self.assertEqual(res.status_code, HTTPStatus.OK)
        self.assertEqual(
            sorted(t["id"] for t in tasks), sorted([own_task.id, sub_task.id])
        )

        other_run.result = str(uuid.uuid4())
        other_run.save()
        res = self.app.get(f"/api/blobstream/{other_run.result}", headers=headers)
        self.assertEqual(res.status_code, HTTPStatus.UNAUTHORIZED)

        # users are unaffected
        res = self.app.get(f"/api/run/{other_run.id}", headers=self.login_as_root())
        self.assertEqual(res.status_code, HTTPStatus.OK)

    def test_run_patch_fails_pending_siblings(self):
        org1 = Organization(name=str(uuid.uuid1()))
        org2 = Organization(name=str(uuid.uuid1()))
        col = Collaboration(name=str(uuid.uuid1()), organizations=[org1, org2])
        col.save()

        node1 = self.create_node(organization=org1, collaboration=col)
        node2 = self.create_node(organization=org2, collaboration=col)

        task = Task(
            image="localhost/algorithms/test:local",
            collaboration=col,
            init_org=org1,
        )
        task.save()

        failing_run = Run(
            task=task,
            organization=org1,
            status=RunStatus.PENDING.value,
        )
        pending_sibling = Run(
            task=task,
            organization=org2,
            status=RunStatus.PENDING.value,
        )
        started_sibling = Run(
            task=task,
            organization=org2,
            status=RunStatus.PENDING.value,
            started_at=datetime.datetime.now(datetime.UTC),
        )
        finished_sibling = Run(
            task=task,
            organization=org2,
            status=RunStatus.COMPLETED.value,
            finished_at=datetime.datetime.now(datetime.UTC),
        )
        failing_run.save()
        pending_sibling.save()
        started_sibling.save()
        finished_sibling.save()

        try:
            headers = self.login_node(node1)
            response = self.app.patch(
                f"/api/run/{failing_run.id}",
                headers=headers,
                json={"status": RunStatus.FAILED.value},
            )
            self.assertEqual(response.status_code, HTTPStatus.OK)

            pending_sibling = Run.get(pending_sibling.id)
            started_sibling = Run.get(started_sibling.id)
            finished_sibling = Run.get(finished_sibling.id)

            # Sibling runs not yet started shouldn't be in a state that would
            # make it be picked up later (i.e. we want finished_at set)
            self.assertEqual(pending_sibling.status, RunStatus.FAILED.value)
            self.assertIsNone(pending_sibling.started_at)
            self.assertIsNotNone(pending_sibling.finished_at)
            self.assertIn(
                f"sibling run id={failing_run.id} failed",
                pending_sibling.log,
            )

            # Started/finished siblings should not be touched by fail-fast update.
            self.assertEqual(started_sibling.status, RunStatus.PENDING.value)
            self.assertIsNotNone(started_sibling.started_at)
            self.assertIsNone(started_sibling.finished_at)

            self.assertEqual(finished_sibling.status, RunStatus.COMPLETED.value)
            self.assertIsNotNone(finished_sibling.finished_at)
        finally:
            failing_run.delete()
            pending_sibling.delete()
            started_sibling.delete()
            finished_sibling.delete()
            task.delete()
            node1.delete()
            node2.delete()
            col.delete()
            org1.delete()
            org2.delete()

    def test_run_node_other_collaboration_of_same_organization(self):
        org = Organization(name=str(uuid.uuid1()))
        col = Collaboration(name=str(uuid.uuid1()), organizations=[org])
        other_col = Collaboration(name=str(uuid.uuid1()), organizations=[org])
        node = self.create_node(organization=org, collaboration=col)
        self.create_node(organization=org, collaboration=other_col)

        task = Task(collaboration=col, init_org=org, image="some-image")
        other_task = Task(collaboration=other_col, init_org=org, image="some-image")
        run = Run(task=task, organization=org, status=RunStatus.PENDING.value)
        other_run = Run(
            task=other_task, organization=org, status=RunStatus.PENDING.value
        )
        run.save()
        other_run.save()

        headers = self.login_node(node)

        # node cannot patch the run of its sibling node in another collaboration
        response = self.app.patch(
            f"/api/run/{other_run.id}",
            headers=headers,
            json={"status": RunStatus.FAILED.value, "result": "injected"},
        )
        self.assertEqual(response.status_code, HTTPStatus.UNAUTHORIZED)
        other_run = Run.get(other_run.id)
        self.assertEqual(other_run.status, RunStatus.PENDING.value)
        self.assertIsNone(other_run.result)

        # node can patch the run of its own collaboration
        response = self.app.patch(
            f"/api/run/{run.id}",
            headers=headers,
            json={"status": RunStatus.ACTIVE.value},
        )
        self.assertEqual(response.status_code, HTTPStatus.OK)

        # node cannot view the run of the other collaboration
        response = self.app.get(f"/api/run/{other_run.id}", headers=headers)
        self.assertEqual(response.status_code, HTTPStatus.UNAUTHORIZED)
        response = self.app.get(f"/api/result/{other_run.id}", headers=headers)
        self.assertEqual(response.status_code, HTTPStatus.UNAUTHORIZED)
        response = self.app.get("/api/run", headers=headers)
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertEqual([r["id"] for r in response.json["data"]], [run.id])
        response = self.app.get(
            f"/api/run?collaboration_id={other_col.id}", headers=headers
        )
        self.assertEqual(response.status_code, HTTPStatus.UNAUTHORIZED)
